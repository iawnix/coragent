/** Host adapter for verified Durable extensions and standard MCP connections. */
import { mkdir } from 'node:fs/promises';
import { isAbsolute, join, relative, resolve } from 'node:path';
import { pathToFileURL } from 'node:url';
import { createPluginTools } from './tools.mjs';
import { verifyPlugin, pluginMcpConfiguration } from '../resources/plugins.mjs';
import { capabilityName } from './names.mjs';
import { validateHarnessToolDefinition } from '../tools/contracts.mjs';
import { createRegistry, defineExtension, hook, section, GenerationTask, CompactionTask, ToolTask } from '@earendil-works/pi-durable';
export { capabilityName } from './names.mjs';
const DURABLE_API = Object.freeze({ hook, section, GenerationTask, CompactionTask, ToolTask });

export async function loadPluginRuntime(plugins, options = {}) {
  const tools = createPluginTools(plugins, options), extensions = [], closers = [], diagnostics = [];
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
      const host = Object.freeze({ plugin: Object.freeze({ id: plugin.id, digest: plugin.digest, version: plugin.version }),
        pi: DURABLE_API,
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
              const bound = { ...api, coragent: Object.freeze({ ...api?.coragent, resource_root: plugin.root, config_dir: configDir,
                task: await options.getTaskBinding?.(context) ?? null }) };
              try { return await tool.execute(params, bound, context); }
              catch (error) {
                if (effect !== 'read') throw Object.assign(error instanceof Error ? error : new Error(String(error)), { action_outcome: 'unknown', retry_safe: false, failure_class: 'ambiguous' });
                throw error;
              }
            },
          };
          validateHarnessToolDefinition(adapted);
          if (pluginTools.some(item => item.name === adapted.name)) throw new Error('Duplicate plugin tool');
          pluginTools.push(adapted);
        }
        const extension = { name: capabilityName(plugin.id, 'extension', entry), hooks: contribution.hooks ?? [],
          sections: (contribution.sections ?? []).map(section => {
            if (typeof section?.key !== 'string' || !section.key) throw new Error('Invalid Durable section key');
            return { ...section, key: capabilityName(plugin.id, entry, section.key) };
          }) };
        createRegistry().install(defineExtension(extension));
        pluginExtensions.push(extension);
      }
      if (Object.keys(plugin.mcp).length) {
        const { McpClient, StdioTransport, StreamableHttpTransport, toLlmContent } = await import('@earendil-works/pi-mcp');
        for (const [serverName, declaration] of Object.entries(plugin.mcp)) {
          if (!dataRoot) throw new Error('MCP plugin requires an installation data directory');
          await mkdir(dataRoot, { recursive: true, mode: 0o700 });
          const expand = value => value.replaceAll('${PLUGIN_ROOT}', plugin.root).replaceAll('${PLUGIN_DATA}', dataRoot);
          const client = new McpClient({ name: 'coragent', version: '1', roots: [{ uri: pathToFileURL(options.workspaceRoot).href, name: 'workspace' }] });
          owned.push(() => client.close());
          let transport;
          if (declaration.type === 'stdio') {
            const cwd = resolve(plugin.root, expand(declaration.cwd ?? './'));
            if (![plugin.root, dataRoot].some(root => { const child = relative(root, cwd); return !isAbsolute(child) && child !== '..' && !child.startsWith('../'); })) throw new Error('MCP directory escapes plugin');
            const command = expand(declaration.command);
            transport = new StdioTransport({ command: command.startsWith('./') ? resolve(plugin.root, command) : command,
              args: (declaration.args ?? []).map(expand), cwd, inheritEnv: false, maxMessageBytes: 1024 * 1024,
              env: { PATH: process.env.PATH, PYTHONDONTWRITEBYTECODE: '1', ...(process.env.TMPDIR ? { TMPDIR: process.env.TMPDIR } : {}),
                ...Object.fromEntries(Object.entries(declaration.env ?? {}).map(([k, v]) => [k, expand(v)])), PLUGIN_ROOT: plugin.root, PLUGIN_DATA: dataRoot } });
          } else {
            // Credentials are installation-owned; MCP files never need secrets.
            const configured = await pluginMcpConfiguration(plugin, serverName, configDir);
            transport = new StreamableHttpTransport({ url: declaration.url, headers: { ...declaration.headers, ...configured.headers } });
          }
          let timer;
          try {
            await Promise.race([client.connect(transport), new Promise((_, reject) => { timer = setTimeout(() => reject(new Error('MCP connection timed out')), 15000); })]);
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
                  if (JSON.stringify(result).length > 1024 * 1024) throw new Error('MCP response exceeds limit');
                  if (result.isError) throw new Error('MCP tool reported a failure');
                  return { content: toLlmContent(result), details: { result: result.structuredContent, plugin: host.plugin } };
                } catch (error) {
                  throw Object.assign(error, { action_outcome: 'unknown', retry_safe: false, failure_class: effect === 'read' ? 'execution' : 'ambiguous' });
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
    } catch {
      for (const close of owned.reverse()) await Promise.resolve().then(close).catch(() => {});
      diagnostics.push({ id: plugin.id, state: 'unavailable', error: 'Plugin runtime could not start' });
      // No half-registered capabilities from an unavailable plugin.
      for (let i = tools.length - 1; i >= 0; i--) if (tools[i].pluginId === plugin.id) tools.splice(i, 1);
    }
  }
  return { tools, extensions, diagnostics, cleanup };
}
