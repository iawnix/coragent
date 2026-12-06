/** Both runtimes consume the Python resolver's immutable capability description. */
import { execFile } from 'node:child_process';
import { resolve } from 'node:path';

function requestResolver(request) {
  return new Promise((accept, reject) => {
    const python = process.env.CORAGENT_PYTHON;
    if (!python) { reject(new Error('CORAGENT_PYTHON is required for plugin resolution')); return; }
    const child = execFile(python, ['-B', '-m', 'research_agent.foundation.plugin_snapshot'],
      { timeout: 30000, maxBuffer: 16 * 1024 * 1024, env: { ...process.env, PYTHONNOUSERSITE: '1' } }, (error, stdout, stderr) => {
        let result;
        try { result = JSON.parse(stdout); } catch {
          const detail = String(stderr || '').trim().slice(0, 300);
          reject(new Error(detail ? `Plugin resolver failed: ${detail}` : 'Plugin resolver failed'));
          return;
        }
        if (error || result.error) reject(new Error(result.error || 'Plugin resolver failed'));
        else accept(result);
      });
    child.stdin.on('error', () => {});
    child.stdin.end(JSON.stringify(request));
  });
}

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
  if (!tool.config_environment?.length || !configDir) return Promise.resolve({});
  return requestResolver({ action: 'environment', root: plugin.root, expected_digest: plugin.digest, tool: tool.name, config_dir: configDir });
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
