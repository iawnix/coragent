import { spawn } from 'node:child_process';
import { join } from 'node:path';
import { verifyPlugin, pluginEnvironment } from '../resources/plugins.mjs';
import { capabilityName } from './names.mjs';
import { TRANSPORT_PAYLOAD_BYTES } from './results.mjs';

import { integerPolicy } from '../platform/runtime-policy.mjs';
const FORBIDDEN_PASS_ENV = new Set([
  'PATH', 'HOME', 'USER', 'LOGNAME', 'SHELL', 'SSH_AUTH_SOCK', 'SSH_AGENT_PID',
  'PLUGIN_ROOT', 'PLUGIN_DATA', 'OPENAI_API_KEY', 'ANTHROPIC_API_KEY',
  'GEMINI_API_KEY', 'GOOGLE_API_KEY', 'AZURE_OPENAI_API_KEY', 'AWS_SECRET_ACCESS_KEY',
  'AWS_SESSION_TOKEN', 'GH_TOKEN', 'GITHUB_TOKEN',
]);

function isRestrictedPassEnv(name) {
  return FORBIDDEN_PASS_ENV.has(name)
    || /^(?:CORAGENT_|PI_|LD_|DYLD_|PYTHON|NODE_)/u.test(name)
    || /(?:_SECRET|_TOKEN|_PASSWORD|_API_KEY|_PRIVATE_KEY|_CREDENTIAL)$/u.test(name);
}

function processRequest(command, request, { cwd, signal, timeout, effect, passEnvironment = [], environment = {} }) {
  const limit = integerPolicy(process.env, 'CORAGENT_PLUGIN_TRANSPORT_MAX_BYTES', 64 * 1024 * 1024);
  return new Promise((resolve, reject) => {
    signal?.throwIfAborted();
    for (const name of passEnvironment) {
      if (isRestrictedPassEnv(name)) {
        reject(new Error(`Plugin tool cannot request restricted environment variable: ${name}`));
        return;
      }
    }
    const child = spawn(command[0], command.slice(1), {
      cwd, detached: true, stdio: ['pipe', 'pipe', 'pipe'],
      env: { ...Object.fromEntries(passEnvironment.filter(name => process.env[name] !== undefined).map(name => [name, process.env[name]])), ...environment, PATH: process.env.PATH ?? '/usr/bin:/bin', LANG: 'C.UTF-8', PYTHONDONTWRITEBYTECODE: '1',
        PYTHONNOUSERSITE: '1', ...(process.env.TMPDIR ? { TMPDIR: process.env.TMPDIR } : {}) },
    });
    let chunks = [], size = 0, failure, started = false;
    const kill = () => { if (child.pid) { try { process.kill(-child.pid, 'SIGKILL'); } catch (error) { if (error.code !== 'ESRCH') failure ??= error; } } };
    const fail = message => { failure ??= new Error(message); kill(); };
    const abort = () => fail('Plugin tool was cancelled');
    signal?.addEventListener('abort', abort, { once: true });
    if (signal?.aborted) abort();
    const timer = setTimeout(() => fail('Plugin tool timed out'), timeout * 1000);
    child.once('spawn', () => { started = true; });
    child.once('error', error => { failure ??= error; });
    child.stdin.on('error', error => { if (error.code !== 'EPIPE') failure ??= error; });
    child.stdout.on('data', data => {
      size += data.length;
      if (size > limit) fail('Plugin tool response exceeds the output limit');
      else chunks.push(data);
    });
    // stderr is drained, not copied into model context or unbounded logs.
    child.stderr.on('data', () => {});
    child.once('close', (code, exitSignal) => {
      clearTimeout(timer);
      signal?.removeEventListener('abort', abort);
      kill(); // Reap an owned process group even when the entrypoint exits first.
      if (!failure && (code !== 0 || exitSignal)) {
        failure = new Error(exitSignal ? `Plugin tool killed by signal ${exitSignal}` : `Plugin tool exited with status ${code}`);
      }
      if (failure) {
        failure.action_outcome = started && effect !== 'read' ? 'unknown' : 'not_executed';
        failure.retry_safe = false;
        if (failure.action_outcome === 'unknown') failure.failure_class = 'ambiguous';
        reject(failure);
      } else resolve(Buffer.concat(chunks).toString('utf8'));
    });
    child.stdin.end(JSON.stringify(request) + '\n');
  });
}

/** Plugins use the same trusted invocation context and task gate as core tools. */
export function createPluginTools(plugins, { getTaskBinding = async () => null, configRoot } = {}) {
  return plugins.flatMap(plugin => plugin.tools.map(definition => {
    for (const name of definition.pass_environment ?? []) {
      if (isRestrictedPassEnv(name)) {
        throw new Error(`Plugin ${plugin.id} tool ${definition.name} requests restricted environment variable: ${name}`);
      }
    }
    return {
    pluginId: plugin.id,
    name: capabilityName(plugin.id, 'process', definition.name),
    label: `${plugin.name}: ${definition.name}`,
    description: definition.description,
    parameters: definition.parameters,
    metadata: { authority: 'external_side_effect', effect: definition.effect,
      replay: definition.effect === 'read' ? 'safe' : 'never', phase: definition.effect === 'read' ? 'orient' : 'execute' },
    async execute(params, api, context) {
      const bound = api.coragent;
      if (definition.command.includes('{python}') && !process.env.CORAGENT_PYTHON) {
        throw new Error('CORAGENT_PYTHON is required to run Python plugin tools');
      }
      const command = definition.command.map(arg => (
        arg === '{python}' ? process.env.CORAGENT_PYTHON
          : arg === '{node}' ? (process.env.CORAGENT_NODE || process.execPath)
            : arg.startsWith('{plugin}/') ? join(plugin.root, arg.slice(9)) : arg
      ));
      const configDir = configRoot ? join(configRoot, plugin.id) : undefined;
      // Revision paths stay available after update/remove; refuse altered bytes.
      // When config_environment is active, pluginEnvironment verifies the exact
      // pinned digest in the same resolver call to avoid hashing the tree twice.
      let environment = {};
      try {
        if (definition.config_environment?.length) {
          environment = await pluginEnvironment(plugin, definition, configDir);
        } else {
          const verified = await verifyPlugin(plugin.root);
          if (verified.digest !== plugin.digest) throw new Error('Plugin revision changed');
        }
      } catch (cause) {
        throw new Error(`Plugin ${plugin.id} resource integrity check failed`, { cause });
      }
      const raw = await processRequest(command, {
        schema_version: 'coragent-plugin-tool-request/1', tool: definition.name, arguments: params,
        plugin: { id: plugin.id, version: plugin.version, digest: plugin.digest },
        context: { workspace_root: bound.workspace_root, session_id: bound.session_id,
          operation_id: bound.operation_id, task: await getTaskBinding(context),
          resource_root: plugin.root, ...(configDir ? { config_dir: configDir } : {}) },
      }, { cwd: bound.workspace_root, signal: context?.abortSignal,
        timeout: definition.timeout_seconds ?? 60, effect: definition.effect, passEnvironment: definition.pass_environment, environment });
      const failureMeta = definition.effect === 'read'
        ? { action_outcome: 'not_executed', failure_class: 'execution', retry_safe: false }
        : { action_outcome: 'unknown', failure_class: 'ambiguous', retry_safe: false };
      let response;
      try { response = JSON.parse(raw); } catch { throw Object.assign(new Error('Invalid plugin tool response'), failureMeta); }
      if (response?.schema_version !== 'coragent-plugin-tool-response/1' || typeof response.ok !== 'boolean') {
        throw Object.assign(new Error('Invalid plugin tool response contract'), failureMeta);
      }
      if (!response.ok) throw Object.assign(new Error(typeof response.error === 'string' ? response.error : 'Plugin tool failed'),
        { ...failureMeta, details: { response } });
      return {
        [TRANSPORT_PAYLOAD_BYTES]: Buffer.byteLength(raw),
        content: [{ type: 'text', text: JSON.stringify(response.result ?? null) }],
        details: { result: response.result, plugin: { id: plugin.id, version: plugin.version, digest: plugin.digest } },
      };
    },
    };
  }));
}
