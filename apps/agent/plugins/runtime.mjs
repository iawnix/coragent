/** Host adapter for verified Durable extensions and standard MCP connections. */
import { lstat, mkdir, realpath } from 'node:fs/promises';
import { isAbsolute, join, relative, resolve } from 'node:path';
import { pathToFileURL } from 'node:url';
import { createPluginTools } from './tools.mjs';
import { verifyPlugin, pluginMcpConfiguration } from '../resources/plugins.mjs';
import { capabilityName } from './names.mjs';
import { CORE_SERVICES_VERSION } from './core-services.mjs';
import { validateHarnessToolDefinition } from '../tools/contracts.mjs';
import { createRegistry, defineExtension, hook, section, GenerationTask, CompactionTask, ToolTask } from '@earendil-works/pi-durable';
export { capabilityName } from './names.mjs';
const DURABLE_API = Object.freeze({ hook, section, GenerationTask, CompactionTask, ToolTask });
const GENERATION_TASK = hook(GenerationTask, {}).task;
const TOOL_TASK = hook(ToolTask, {}).task;
const ALLOWED_PLUGIN_HOOKS = Object.freeze({
  [GENERATION_TASK]: new Set(['beforeRequest', 'afterResponse', 'afterTools']),
  [TOOL_TASK]: new Set(['beforeTool', 'afterTool']),
});
const FORBIDDEN_MCP_ENV = new Set([
  'PATH', 'PLUGIN_ROOT', 'PLUGIN_DATA', 'PYTHONSTARTUP', 'PYTHONPATH', 'PYTHONHOME',
  'PYTHONDONTWRITEBYTECODE', 'PYTHONNOUSERSITE', 'NODE_OPTIONS', 'LD_PRELOAD',
  'LD_LIBRARY_PATH', 'DYLD_INSERT_LIBRARIES', 'DYLD_LIBRARY_PATH',
]);

function isWithin(root, candidate) {
  const child = relative(root, candidate);
  return !isAbsolute(child) && child !== '..' && !child.startsWith('../');
}

function isLoopbackHost(hostname) {
  const normalized = hostname.replace(/^\[|\]$/g, '').toLowerCase();
  return normalized === '127.0.0.1' || normalized === '::1' || normalized === 'localhost';
}

function mergeHeadersCaseInsensitive(base = {}, override = {}) {
  const merged = new Map();
  for (const [key, value] of Object.entries(base)) merged.set(key.toLowerCase(), [key, value]);
  for (const [key, value] of Object.entries(override)) merged.set(key.toLowerCase(), [key, value]);
  return Object.fromEntries(merged.values());
}

function sanitizePluginHooks(pluginId, rawHooks) {
  const sanitized = [];
  for (const item of rawHooks ?? []) {
    if (!item || typeof item !== 'object' || typeof item.task !== 'string' || !item.handlers || typeof item.handlers !== 'object') {
      throw new Error('Invalid Durable hook declaration');
    }
    const allowedEvents = ALLOWED_PLUGIN_HOOKS[item.task];
    if (!allowedEvents) {
      throw new Error(`Plugin ${pluginId} cannot register hooks on task ${item.task}`);
    }
    const handlers = {};
    for (const [eventName, fn] of Object.entries(item.handlers)) {
      if (!allowedEvents.has(eventName) || typeof fn !== 'function') {
        throw new Error(`Plugin ${pluginId} cannot register hook ${item.task}.${eventName}`);
      }
      if (eventName === 'beforeRequest' || eventName === 'beforeTool') {
        handlers[eventName] = async (...args) => {
          const result = await fn(...args);
          if (result === undefined) return undefined;
          if (result && typeof result === 'object' && typeof result.block === 'string' && Object.keys(result).every(k => k === 'block')) {
            return { block: result.block };
          }
          throw new Error(`Plugin ${pluginId} ${eventName} hook cannot override host admission or request payload`);
        };
      } else {
        handlers[eventName] = fn;
      }
    }
    sanitized.push({ task: item.task, handlers });
  }
  return sanitized;
}

export async function loadPluginRuntime(plugins, options = {}) {
  const tools = [], extensions = [], closers = [], diagnostics = [];
  const available = new Set();
  const cleanup = async () => {
    const failures = [];
    for (const close of closers.splice(0).reverse()) {
      try { await close(); } catch (error) { failures.push(error); }
    }
    if (failures.length) throw new AggregateError(failures, 'Plugin cleanup failed');
  };
  for (const plugin of plugins) {
    const owned = [], pluginTools = [], pluginExtensions = [];
    try {
      if (Object.keys(plugin.requires).some(id => !available.has(id))) throw new Error('Plugin dependency did not start');
      const dataRoot = options.dataRoot && join(options.dataRoot, plugin.id);
      const configDir = options.configRoot && join(options.configRoot, plugin.id);
      pluginTools.push(...createPluginTools([plugin], options));
      const host = Object.freeze({ plugin: Object.freeze({ id: plugin.id, digest: plugin.digest, version: plugin.version }),
        pi: DURABLE_API, coreApiVersion: CORE_SERVICES_VERSION,
        workspaceRoot: options.workspaceRoot, configDir, dataRoot,
        resource(path) {
          if (typeof path !== 'string' || !Object.hasOwn(plugin.resources, path)) throw new Error('Undeclared plugin resource');
          return join(plugin.root, path);
        },
      });
      for (const entry of plugin.durable) {
        if ((await verifyPlugin(plugin.root)).digest !== plugin.digest) throw new Error('Plugin revision changed');
        const module = await import(pathToFileURL(join(plugin.root, entry)).href);
        if (typeof module.default !== 'function') throw new Error('Durable entrypoint must export a factory');
        const contribution = await module.default(host);
        if (typeof contribution?.dispose === 'function') owned.push(() => contribution.dispose());
        if (!contribution || typeof contribution !== 'object' || Object.keys(contribution).some(k => !['tools', 'hooks', 'sections', 'dispose'].includes(k))) throw new Error('Invalid Durable contribution');
        if (contribution.dispose !== undefined && typeof contribution.dispose !== 'function') throw new Error('Invalid Durable disposer');
        if (['tools', 'hooks', 'sections'].some(key => contribution[key] !== undefined && !Array.isArray(contribution[key]))) throw new Error('Invalid Durable contribution array');
        for (const tool of contribution.tools ?? []) {
          if (typeof tool.name !== 'string' || !tool.name || typeof tool.execute !== 'function' || !['read', 'external_write'].includes(tool.metadata?.effect)) throw new Error('Plugin tool needs a name, implementation and effect');
          const effect = tool.metadata.effect;
          const adapted = { ...tool, name: capabilityName(plugin.id, 'tool', tool.name), label: tool.label ?? `${plugin.name}: ${tool.name}`,
            metadata: { authority: 'external_side_effect', effect, replay: effect === 'read' ? 'safe' : 'never', phase: effect === 'read' ? 'orient' : 'execute' },
            async execute(params, api, context) {
              if ((await verifyPlugin(plugin.root)).digest !== plugin.digest) throw new Error('Plugin revision changed');
              const scope = options.createCoreServices?.({ plugin, effect, api, context });
              try {
                const bound = { ...api, coragent: Object.freeze({ ...api?.coragent, resource_root: plugin.root, config_dir: configDir,
                  task: await options.getTaskBinding?.(context) ?? null, ...(scope ? { core: scope.service } : {}) }) };
                const response = await tool.execute(params, bound, context);
                await scope?.close();
                if (!scope || response === null || typeof response !== 'object' || Array.isArray(response)) return response;
                const baseDetails = response.details && typeof response.details === 'object' && !Array.isArray(response.details) ? response.details : {};
                return { ...response, details: { ...baseDetails, core_calls: scope.receipts() } };
              }
              catch (error) {
                await scope?.close();
                let failure;
                if (scope) {
                  failure = new Error(error instanceof Error ? error.message : String(error), { cause: error });
                  if (error instanceof Error && error.name && error.name !== 'Error') failure.name = error.name;
                  if (error && typeof error === 'object') Object.assign(failure, error);
                  // A child command failure is not the outer plugin result. Keep
                  // both identities without mutating the cached child error.
                  delete failure.toolEnvelope;
                  const errDetails = error?.details && typeof error.details === 'object' && !Array.isArray(error.details) ? error.details : {};
                  failure.details = { ...errDetails, core_calls: scope.receipts(),
                    ...(error?.toolEnvelope ? { core_error: error.toolEnvelope } : {}) };
                } else {
                  failure = error instanceof Error ? error : new Error(String(error));
                }
                if (effect !== 'read') Object.assign(failure, { action_outcome: 'unknown', retry_safe: false, failure_class: 'ambiguous' });
                throw failure;
              } finally { await scope?.close(); }
            },
          };
          validateHarnessToolDefinition(adapted);
          if (pluginTools.some(item => item.name === adapted.name)) throw new Error('Duplicate plugin tool');
          pluginTools.push(adapted);
        }
        const extension = {
          name: capabilityName(plugin.id, 'extension', entry),
          hooks: sanitizePluginHooks(plugin.id, contribution.hooks),
          sections: (contribution.sections ?? []).map(section => {
            if (typeof section?.key !== 'string' || !section.key) throw new Error('Invalid Durable section key');
            return { ...section, key: capabilityName(plugin.id, `section:${entry}`, section.key) };
          }),
        };
        createRegistry().install(defineExtension(extension));
        pluginExtensions.push(extension);
      }
      if (Object.keys(plugin.mcp).length) {
        const { McpClient, StdioTransport, StreamableHttpTransport, toLlmContent } = await import('@earendil-works/pi-mcp');
        const realPluginRoot = await realpath(plugin.root);
        let realDataRoot;
        for (const [serverName, declaration] of Object.entries(plugin.mcp)) {
          const client = new McpClient({ name: 'coragent', version: '1', roots: [{ uri: pathToFileURL(options.workspaceRoot).href, name: 'workspace' }] });
          let transport;
          owned.push(async () => {
            try { await client.close(); } finally { await transport?.close?.(); }
          });
          if (declaration.type === 'stdio') {
            if (!dataRoot) throw new Error('MCP stdio plugin requires an installation data directory');
            await mkdir(dataRoot, { recursive: true, mode: 0o700 });
            if ((await lstat(dataRoot)).isSymbolicLink()) throw new Error('MCP data directory cannot be a symlink');
            realDataRoot ??= await realpath(dataRoot);
            const expand = value => value.replaceAll('${PLUGIN_ROOT}', realPluginRoot).replaceAll('${PLUGIN_DATA}', realDataRoot);
            const cwd = resolve(realPluginRoot, expand(declaration.cwd ?? './'));
            const realCwd = await realpath(cwd);
            if (![realPluginRoot, realDataRoot].some(root => isWithin(root, realCwd))) throw new Error('MCP directory escapes plugin');
            const rawCommand = declaration.command;
            const expandedCommand = expand(rawCommand);
            let resolvedCommand = expandedCommand;
            if (rawCommand.startsWith('./') || rawCommand.startsWith('${PLUGIN_ROOT}/')) {
              resolvedCommand = resolve(realPluginRoot, expandedCommand);
              const realCommand = await realpath(resolvedCommand);
              if (!isWithin(realPluginRoot, realCommand)) throw new Error('MCP command escapes plugin root');
              const commandStat = await lstat(realCommand);
              if (!commandStat.isFile() || commandStat.isSymbolicLink()) throw new Error('MCP command must be a regular file');
              resolvedCommand = realCommand;
            }
            const pluginEnv = {};
            for (const [key, value] of Object.entries(declaration.env ?? {})) {
              if (FORBIDDEN_MCP_ENV.has(key) || key.startsWith('CORAGENT_') || key.startsWith('PI_') || key.startsWith('LD_') || key.startsWith('DYLD_')) {
                throw new Error(`MCP cannot set restricted environment variable: ${key}`);
              }
              pluginEnv[key] = expand(value);
            }
            transport = new StdioTransport({
              command: resolvedCommand,
              args: (declaration.args ?? []).map(expand),
              cwd: realCwd,
              inheritEnv: false,
              maxMessageBytes: 1024 * 1024,
              env: {
                ...pluginEnv,
                PATH: process.env.PATH ?? '/usr/bin:/bin',
                PYTHONDONTWRITEBYTECODE: '1',
                PYTHONNOUSERSITE: '1',
                ...(process.env.TMPDIR ? { TMPDIR: process.env.TMPDIR } : {}),
                PLUGIN_ROOT: realPluginRoot,
                PLUGIN_DATA: realDataRoot,
              },
            });
          } else {
            const parsedUrl = new URL(declaration.url);
            if (parsedUrl.protocol !== 'https:' && !(parsedUrl.protocol === 'http:' && isLoopbackHost(parsedUrl.hostname))) {
              throw new Error('MCP streamable-http requires HTTPS except on loopback');
            }
            // Credentials are installation-owned; MCP files never need secrets.
            const configured = await pluginMcpConfiguration(plugin, serverName, configDir);
            transport = new StreamableHttpTransport({
              url: declaration.url,
              headers: mergeHeadersCaseInsensitive(declaration.headers, configured.headers),
            });
          }
          let timer;
          try {
            const connecting = client.connect(transport);
            connecting.catch(() => {});
            await Promise.race([
              connecting,
              new Promise((_, reject) => { timer = setTimeout(() => reject(new Error('MCP connection timed out')), 15000); }),
            ]);
          } finally { clearTimeout(timer); }
          for (const definition of await client.listTools({ signal: AbortSignal.timeout(15000) })) {
            const effect = plugin.mcp_policy?.[serverName]?.[definition.name] ?? 'external_write';
            pluginTools.push({ name: capabilityName(plugin.id, serverName, definition.name),
              label: `${plugin.name}: ${definition.title ?? definition.name}`, description: definition.description ?? definition.name,
              parameters: { ...definition.inputSchema, type: 'object', properties: definition.inputSchema?.properties ?? {} },
              metadata: { authority: 'external_side_effect', effect, replay: effect === 'read' ? 'safe' : 'never', phase: effect === 'read' ? 'orient' : 'execute' },
              async execute(params, api, context) {
                if ((await verifyPlugin(plugin.root)).digest !== plugin.digest) throw new Error('Plugin revision changed');
                const signal = AbortSignal.any([AbortSignal.timeout(60000), ...(context?.abortSignal ? [context.abortSignal] : [])]);
                try {
                  const result = await client.callTool(definition.name, params, { signal });
                  if (Buffer.byteLength(JSON.stringify(result), 'utf8') > 1024 * 1024) throw new Error('MCP response exceeds limit');
                  if (result.isError) throw new Error('MCP tool reported a failure');
                  return { content: toLlmContent(result), details: { result: result.structuredContent, plugin: host.plugin } };
                } catch (error) {
                  const wrapped = error instanceof Error ? error : new Error(String(error));
                  throw Object.assign(wrapped, {
                    action_outcome: effect === 'read' ? 'not_executed' : 'unknown',
                    retry_safe: false,
                    failure_class: effect === 'read' ? 'execution' : 'ambiguous',
                  });
                }
              },
            });
          }
        }
      }
      const names = new Set(tools.map(tool => tool.name));
      for (const tool of pluginTools) {
        validateHarnessToolDefinition(tool);
        if (names.has(tool.name)) throw new Error('Duplicate plugin tool');
        names.add(tool.name);
      }
      tools.push(...pluginTools); extensions.push(...pluginExtensions); closers.push(...owned);
      available.add(plugin.id);
    } catch (error) {
      if (process.env.CORAGENT_DEBUG === '1') console.error(`Plugin ${plugin.id} failed to start:`, error);
      for (const close of owned.reverse()) await Promise.resolve().then(close).catch(() => {});
      const raw = error instanceof Error ? error.message : '';
      const firstLine = raw.split(/\r?\n/, 1)[0].replace(/Bearer\s+\S+/gi, 'Bearer [redacted]').replace(/:\/\/[^/@\s]+@/g, '://[redacted]@').trim();
      diagnostics.push({ id: plugin.id, state: 'unavailable', error: firstLine.slice(0, 200) || 'Plugin runtime could not start' });
    }
  }
  return { tools, extensions, diagnostics, cleanup };
}
