import { spawn } from 'node:child_process';
import { join } from 'node:path';
import { verifyPlugin, pluginEnvironment } from '../resources/plugins.mjs';
import { capabilityName } from './names.mjs';

const LIMIT = 1024 * 1024;

function processRequest(command, request, { cwd, signal, timeout, effect, passEnvironment = [], environment = {} }) {
  return new Promise((resolve, reject) => {
    signal?.throwIfAborted();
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
      if (size > LIMIT) fail('Plugin tool response exceeds the output limit');
      else chunks.push(data);
    });
    // stderr is drained, not copied into model context or unbounded logs.
    child.stderr.on('data', () => {});
    child.once('close', code => {
      clearTimeout(timer);
      signal?.removeEventListener('abort', abort);
      kill(); // Reap an owned process group even when the entrypoint exits first.
      if (!failure && code !== 0) failure = new Error(`Plugin tool exited with status ${code}`);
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
  return plugins.flatMap(plugin => plugin.tools.map(definition => ({
    pluginId: plugin.id,
    name: capabilityName(plugin.id, 'process', definition.name),
    label: `${plugin.name}: ${definition.name}`,
    description: definition.description,
    parameters: definition.parameters,
    metadata: { authority: 'external_side_effect', effect: definition.effect,
      replay: definition.effect === 'read' ? 'safe' : 'never', phase: definition.effect === 'read' ? 'orient' : 'execute' },
    async execute(params, api, context) {
      const bound = api.coragent;
      const command = definition.command.map(arg => arg === '{python}' ? process.env.CORAGENT_PYTHON : arg.startsWith('{plugin}/') ? join(plugin.root, arg.slice(9)) : arg);
      const configDir = configRoot ? join(configRoot, plugin.id) : undefined;
      // Revision paths stay available after update/remove; refuse altered bytes.
      try {
        const verified = await verifyPlugin(plugin.root);
        if (verified.digest !== plugin.digest) throw new Error('Plugin revision changed');
      } catch {
        throw new Error(`Plugin ${plugin.id} resource integrity check failed`);
      }
      const environment = await pluginEnvironment(plugin, definition, configDir);
      const raw = await processRequest(command, {
        schema_version: 'coragent-plugin-tool-request/1', tool: definition.name, arguments: params,
        plugin: { id: plugin.id, version: plugin.version, digest: plugin.digest },
        context: { workspace_root: bound.workspace_root, session_id: bound.session_id,
          operation_id: bound.operation_id, task: await getTaskBinding(context),
          resource_root: plugin.root, ...(configDir ? { config_dir: configDir } : {}) },
      }, { cwd: bound.workspace_root, signal: context?.abortSignal,
        timeout: definition.timeout_seconds ?? 60, effect: definition.effect, passEnvironment: definition.pass_environment, environment });
      let response;
      try { response = JSON.parse(raw); } catch { throw Object.assign(new Error('Invalid plugin tool response'), { action_outcome: 'unknown', failure_class: 'ambiguous', retry_safe: false }); }
      if (response?.schema_version !== 'coragent-plugin-tool-response/1' || typeof response.ok !== 'boolean') {
        throw Object.assign(new Error('Invalid plugin tool response contract'), { action_outcome: 'unknown', failure_class: 'ambiguous', retry_safe: false });
      }
      if (!response.ok) throw Object.assign(new Error(typeof response.error === 'string' ? response.error : 'Plugin tool failed'), { action_outcome: 'unknown', failure_class: 'ambiguous', retry_safe: false });
      return { content: [{ type: 'text', text: JSON.stringify(response.result ?? null) }],
        details: { result: response.result, plugin: { id: plugin.id, version: plugin.version, digest: plugin.digest } } };
    },
  })));
}
