import { withPluginResultStorage } from './results.mjs';
import { loadMcpServices, restoreLegacyMcpTools } from './mcp.mjs';
/** Host adapter for verified Durable extensions and standard MCP connections. */
import { join } from 'node:path';
import { pathToFileURL } from 'node:url';
import { createPluginTools } from './tools.mjs';
import { verifyPlugin } from '../resources/plugins.mjs';
import { capabilityName } from './names.mjs';
import { CORE_SERVICES_VERSION } from './core-services.mjs';
import { validateHarnessToolDefinition } from '../tools/contracts.mjs';
import { createRegistry, defineExtension, hook, section, GenerationTask, ToolTask } from '@earendil-works/pi-durable';
export { capabilityName } from './names.mjs';
const DURABLE_API = Object.freeze({ hook, section, GenerationTask, ToolTask });
const GENERATION_TASK = hook(GenerationTask, {}).task;
const TOOL_TASK = hook(ToolTask, {}).task;
const ALLOWED_PLUGIN_HOOKS = Object.freeze({
  [GENERATION_TASK]: new Set(['beforeRequest', 'afterResponse', 'afterTools']),
  [TOOL_TASK]: new Set(['beforeTool', 'afterTool']),
});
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
  const available = new Set(), mcpServices = [], mcpContracts = {};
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
      if (options.recordedSurface?.schema_version === 'coragent-session-capabilities/1'
          && options.recordedSurface.unavailable?.includes(plugin.id)) {
        diagnostics.push({id: plugin.id, state: 'unavailable', error: 'This legacy session did not bind this plugin; use a new session to enable it'});
        continue;
      }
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
      const pluginDiagnostics = [];
      const services = await loadMcpServices(plugin, options, pluginDiagnostics);
      owned.push(...services.map(service => () => service.close()));
      for (const service of services) {
        pluginTools.push(...service.tools());
      }
      const names = new Set(tools.map(tool => tool.name));
      for (const tool of pluginTools) {
        validateHarnessToolDefinition(tool);
        if (names.has(tool.name)) throw new Error('Duplicate plugin tool');
        names.add(tool.name);
      }
      diagnostics.push(...pluginDiagnostics);
      mcpServices.push(...services);
      for (const service of services) {
        mcpContracts[service.key] = service.definitions;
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
  if (options.recordedSurface?.schema_version === 'coragent-session-capabilities/1') {
    const legacyTools = restoreLegacyMcpTools(options.recordedSurface.tools, tools, mcpServices);
    const names = new Set(tools.map(tool => tool.name));
    for (const tool of legacyTools) {
      validateHarnessToolDefinition(tool);
      if (names.has(tool.name)) throw new Error('Duplicate plugin tool');
      names.add(tool.name);
      tools.push(tool);
    }
  }
  return { tools: tools.map(tool => withPluginResultStorage(tool, options)), extensions, diagnostics, cleanup, mcpContracts };
}
