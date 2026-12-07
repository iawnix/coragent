import { lstat, mkdir, realpath } from 'node:fs/promises';
import { isAbsolute, join, relative, resolve } from 'node:path';
import { pathToFileURL } from 'node:url';
import { integerPolicy } from '../platform/runtime-policy.mjs';
import { verifyPlugin, pluginMcpConfiguration } from '../resources/plugins.mjs';
import { capabilityName } from './names.mjs';
import { TRANSPORT_PAYLOAD_BYTES } from './results.mjs';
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


/** Bound JSON/error bodies before the SDK parses them. SSE is bounded per event by the SDK. */
export async function boundedMcpFetch(input, init) {
  const response = await fetch(input, init);
  if (!response.body || (response.ok && response.headers.get('content-type')?.split(';')[0].trim() === 'text/event-stream')) return response;
  const limit = integerPolicy(process.env, 'CORAGENT_PLUGIN_TRANSPORT_MAX_BYTES', 64 * 1024 * 1024);
  const reader = response.body.getReader();
  let size = 0;
  const body = new ReadableStream({
    async pull(controller) {
      try {
        const next = await reader.read();
        if (next.done) { controller.close(); reader.releaseLock(); return; }
        size += next.value.byteLength;
        if (size > limit) {
          await reader.cancel(); reader.releaseLock();
          controller.error(new Error('MCP HTTP response exceeds transport limit')); return;
        }
        controller.enqueue(next.value);
      } catch (error) {
        try { reader.releaseLock(); } catch { /* already released */ }
        controller.error(error);
      }
    },
    async cancel(reason) { await reader.cancel(reason); reader.releaseLock(); },
  });
  return new Response(body, { status: response.status, statusText: response.statusText, headers: response.headers });
}

async function makeTransport(plugin, serverName, declaration, options) {
  const { StdioTransport, StreamableHttpTransport } = await import('@earendil-works/pi-mcp');
  const dataRoot = options.dataRoot && join(options.dataRoot, plugin.id);
  const configDir = options.configRoot && join(options.configRoot, plugin.id);
  const realPluginRoot = await realpath(plugin.root);
  let realDataRoot, transport;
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
      maxMessageBytes: integerPolicy(process.env, 'CORAGENT_PLUGIN_TRANSPORT_MAX_BYTES', 64 * 1024 * 1024),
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
      fetch: boundedMcpFetch,
      maxMessageBytes: integerPolicy(process.env, 'CORAGENT_PLUGIN_TRANSPORT_MAX_BYTES', 64 * 1024 * 1024),
      headers: mergeHeadersCaseInsensitive(declaration.headers, configured.headers),
    });
  }
  return transport;
}

const canonical = value => JSON.stringify(value, (_key, item) => item && typeof item === 'object' && !Array.isArray(item)
  ? Object.fromEntries(Object.keys(item).sort().map(key => [key, item[key]])) : item);
const unavailable = message => Object.assign(new Error(message), {
  code: 'service_unavailable', failure_class: 'transient', action_outcome: 'not_executed', retry_safe: true,
});
const contractFailure = () => Object.assign(new Error('MCP tool contract changed; restore the recorded interface or start a new session'), {
  code: 'plugin_mcp_contract_changed', failure_class: 'contract', action_outcome: 'not_executed', retry_safe: false,
});
function descriptor(plugin, server, definition) {
  const effect = plugin.mcp_policy?.[server]?.[definition.name] ?? 'external_write';
  return {
    name: capabilityName(plugin.id, server, definition.name),
    description: definition.description ?? definition.name,
    parameters: { ...definition.inputSchema, type: 'object', properties: definition.inputSchema?.properties ?? {} },
    metadata: { authority: 'external_side_effect', effect, replay: effect === 'read' ? 'safe' : 'never', phase: effect === 'read' ? 'orient' : 'execute' },
  };
}
const ordered = (plugin, server, definitions) => definitions.map(def => descriptor(plugin, server, def)).sort((a, b) => a.name.localeCompare(b.name));

export async function loadMcpServices(plugin, options, diagnostics) {
  return Promise.all(Object.entries(plugin.mcp).map(async ([server, declaration]) => {
    const key = plugin.id + '/' + server;
    const namePrefix = `p_${`${plugin.id}/${server}/`.toLowerCase().replace(/[^a-z0-9_]/g, '_').slice(0, 48)}`;
    let bound = options.recordedSurface?.mcp_contracts?.[key];
    const legacy = options.recordedSurface?.schema_version === 'coragent-session-capabilities/1';
    let definitions = bound ?? [], client, transport, connecting, closed = false, lastFailure = 0;
    const setHealth = (state, error) => {
      const index = diagnostics.findIndex(row => row.id === plugin.id && row.server === server);
      if (index !== -1) diagnostics.splice(index, 1);
      if (state !== 'available') diagnostics.push({ id: plugin.id, server, state,
        error: error || 'MCP service has not connected yet' });
    };
    const disconnect = async (expectedClient) => {
      if (expectedClient && client !== expectedClient) return;
      const previous = client, previousTransport = transport;
      client = transport = undefined;
      try { await previous?.close(); } finally { await previousTransport?.close?.(); }
    };
    const connect = async () => {
      if (closed) throw unavailable('MCP service is closed');
      if (client && !connecting) return client;
      if (connecting) return connecting;
      const reconnectDelay = integerPolicy(process.env, 'CORAGENT_MCP_RECONNECT_DELAY_MS', 1000, 0);
      const timeout = integerPolicy(process.env, 'CORAGENT_MCP_CONNECT_TIMEOUT_MS', 15000);
      if (lastFailure && performance.now() - lastFailure < reconnectDelay) {
        throw unavailable('MCP service is reconnecting; retry after the reconnect delay');
      }
      connecting = (async () => {
        const { McpClient } = await import('@earendil-works/pi-mcp');
        let timer;
        try {
          transport = await makeTransport(plugin, server, declaration, options);
          if (closed) throw unavailable('MCP service closed during connection');
          client = new McpClient({ name: 'coragent', version: '1',
            roots: [{ uri: pathToFileURL(options.workspaceRoot).href, name: 'workspace' }] });
          const connectPromise = client.connect(transport);
          connectPromise.catch(() => {});
          try {
            await Promise.race([
              connectPromise,
              new Promise((_, reject) => { timer = setTimeout(() => reject(unavailable('MCP connection timed out')), timeout); }),
            ]);
          } finally {
            clearTimeout(timer);
            timer = undefined;
          }
          if (closed) throw unavailable('MCP service closed during connection');
          const listed = await client.listTools({ signal: AbortSignal.timeout(timeout) });
          if (!Array.isArray(listed) || listed.some(item => !item || typeof item.name !== 'string' || !item.name.trim()
              || (item.description !== undefined && (typeof item.description !== 'string' || !item.description.trim()))
              || !item.inputSchema || typeof item.inputSchema !== 'object' || Array.isArray(item.inputSchema))) throw contractFailure();
          if (new Set(listed.map(item => item.name)).size !== listed.length) throw contractFailure();
          if (bound !== undefined && canonical(ordered(plugin, server, listed)) !== canonical(ordered(plugin, server, bound))) throw contractFailure();
          definitions = listed;
          if (!legacy && bound === undefined) bound = structuredClone(listed);
          if (closed) throw unavailable('MCP service closed during connection');
          lastFailure = 0; setHealth('available');
          return client;
        } catch (error) {
          lastFailure = performance.now();
          await disconnect().catch(() => {});
          const cause = error.code === 'plugin_mcp_contract_changed' ? error : unavailable('MCP service could not connect or discover tools');
          setHealth(cause.code === 'plugin_mcp_contract_changed' ? 'contract_changed' : 'service_unavailable', cause.message);
          throw cause;
        } finally { clearTimeout(timer); }
      })();
      try { return await connecting; } finally { connecting = undefined; }
    };
    const invoke = async (expected, params, context) => {
      context?.abortSignal?.throwIfAborted();
      let verified;
      try { verified = await verifyPlugin(plugin.root); }
      catch { throw contractFailure(); }
      if (verified.digest !== plugin.digest) throw contractFailure();
      const current = await connect(); // No tool request has been sent if this fails.
      const definition = definitions.find(item => descriptor(plugin, server, item).name === expected.name);
      if (!definition || canonical(descriptor(plugin, server, definition)) !== canonical(expected)) {
        await disconnect(current).catch(() => {});
        setHealth('contract_changed', 'MCP tool contract changed; restore the recorded interface or start a new session');
        throw contractFailure();
      }
      context?.abortSignal?.throwIfAborted();
      const { toLlmContent } = await import('@earendil-works/pi-mcp');
      const callTimeout = integerPolicy(process.env, 'CORAGENT_MCP_CALL_TIMEOUT_MS', 60000);
      const maxBytes = integerPolicy(process.env, 'CORAGENT_PLUGIN_TRANSPORT_MAX_BYTES', 64 * 1024 * 1024);
      const signal = AbortSignal.any([AbortSignal.timeout(callTimeout),
        ...(context?.abortSignal ? [context.abortSignal] : [])]);
      let result;
      try {
        result = await current.callTool(definition.name, params, { signal });
      } catch (error) {
        await disconnect(current).catch(() => {});
        setHealth('service_unavailable', 'MCP call failed; reconnect on the next invocation');
        // Never replay a dispatched write after disconnect/timeout.
        throw Object.assign(error instanceof Error ? error : new Error(String(error)), {
          action_outcome: expected.metadata.effect === 'read' ? 'not_executed' : 'unknown',
          retry_safe: false, failure_class: expected.metadata.effect === 'read' ? 'execution' : 'ambiguous',
        });
      }
      const outcomeMeta = {
        action_outcome: expected.metadata.effect === 'read' ? 'not_executed' : 'unknown',
        retry_safe: false,
        failure_class: expected.metadata.effect === 'read' ? 'execution' : 'ambiguous',
      };
      const resultBytes = Buffer.byteLength(JSON.stringify(result));
      if (resultBytes > maxBytes) {
        throw Object.assign(new Error('MCP response exceeds transport limit'), { code: 'plugin_transport_limit', ...outcomeMeta });
      }
      if (result.isError) {
        throw Object.assign(new Error('MCP tool reported a failure'), { details: { result }, ...outcomeMeta });
      }
      return {
        [TRANSPORT_PAYLOAD_BYTES]: resultBytes,
        content: toLlmContent(result),
        details: { result: result.structuredContent, mcp_result: result, plugin: { id: plugin.id, digest: plugin.digest, version: plugin.version } },
      };
    };
    if (bound === undefined && !legacy) {
      try { await connect(); } catch { /* Only this service is unavailable; keep the plugin's other contributions. */ }
    } else if (Array.isArray(bound) && bound.length === 0) {
      setHealth('unbound', 'MCP service was unavailable when this session started; start a new session to enable its tools');
    } else setHealth('not_connected');
    return {
      key,
      pluginId: plugin.id,
      server,
      namePrefix,
      get definitions() { return definitions; },
      async find(expected) {
        await connect();
        return definitions.some(def => descriptor(plugin, server, def).name === expected.name);
      },
      invoke,
      tools() {
        if (legacy) return [];
        return definitions.map(def => {
          const expected = descriptor(plugin, server, def);
          return { ...expected, label: `${plugin.name}: ${def.title ?? def.name}`,
            execute: (params, _api, context) => invoke(expected, params, context) };
        });
      },
      async close() { closed = true; await disconnect().catch(() => {}); await connecting?.catch(() => {}); await disconnect(); },
    };
  }));
}

/** v1 sidecars lacked MCP raw names/owners. Discover a matching, identical
 * contract before dispatch, while retaining the recorded public tool schema. */
export function restoreLegacyMcpTools(recorded, localTools, services) {
  if (!services.length || !Array.isArray(recorded)) return [];
  const names = new Set(localTools.map(tool => tool.name));
  const restored = [];
  for (const expected of recorded) {
    if (!expected || typeof expected !== 'object' || typeof expected.name !== 'string' || names.has(expected.name)) continue;
    const candidates = services.filter(service => expected.name.startsWith(service.namePrefix));
    if (!candidates.length) continue;
    restored.push({
      ...expected, label: expected.name,
      async execute(params, _api, context) {
        let offline = false, contractChanged = false;
        for (const service of candidates) {
          try { if (await service.find(expected)) return service.invoke(expected, params, context); }
          catch (error) {
            if (error.code === 'service_unavailable') offline = true;
            else if (error.code === 'plugin_mcp_contract_changed') contractChanged = true;
            else throw error;
          }
        }
        if (contractChanged) throw contractFailure();
        if (offline) throw unavailable('The recorded MCP tool is unavailable while its service is offline');
        throw contractFailure();
      },
    });
  }
  return restored;
}
