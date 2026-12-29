/** Both runtimes consume the Python resolver's immutable capability description. */
import { resolve } from 'node:path';
import { requestResolver } from './plugin-resolver.mjs';
export { closePluginResolver } from './plugin-resolver.mjs';

export function verifyPlugin(directory) {
  return requestResolver({ action: 'verify', root: resolve(directory) });
}

export async function bindSessionPlugins({ directory, sessionId, workspaceId, installRoot, pluginDirs }) {
  const snapshot = await requestResolver({ action: 'bind_session', directory, session_id: sessionId, workspace_id: workspaceId,
    options: { ...(installRoot ? { install_root: installRoot } : {}), ...(pluginDirs ? { plugin_dirs: pluginDirs } : {}) } });
  if (snapshot.schema_version !== 'coragent-capabilities/1') throw new Error('Invalid capability snapshot');
  return snapshot;
}

export function pluginEnvironment(plugin, tool, configDir) {
  if (!tool.config_environment?.length) return Promise.resolve({});
  return requestResolver({
    action: 'environment',
    root: plugin.root,
    expected_digest: plugin.digest,
    tool: tool.name,
    ...(configDir ? { config_dir: configDir } : {}),
  });
}

export async function loadInstalledPlugins({ installRoot, pluginDirs, strict = false } = {}) {
  const snapshot = await requestResolver({ action: 'resolve', options: {
    ...(installRoot ? { install_root: installRoot } : {}),
    ...(pluginDirs ? { plugin_dirs: pluginDirs } : {}), strict,
  } });
  if (snapshot.schema_version !== 'coragent-capabilities/1') throw new Error('Invalid capability snapshot');
  return Object.defineProperties(snapshot.plugins, {
    diagnostics: { value: snapshot.diagnostics }, digest: { value: snapshot.digest },
  });
}

export function pluginMcpConfiguration(plugin, server, configDir) {
  if (!plugin.mcp_config?.[server] || !configDir) return Promise.resolve({});
  return requestResolver({ action: 'mcp_configuration', root: plugin.root, expected_digest: plugin.digest, server, config_dir: configDir });
}
