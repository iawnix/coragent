import { createHash, randomUUID } from 'node:crypto';
import { lstat, open, link, unlink, readFile, realpath } from 'node:fs/promises';
import { join, resolve } from 'node:path';
import { bindSessionPlugins } from '../resources/plugins.mjs';

const fault = (message, cause) => Object.assign(new Error(message, cause ? { cause } : undefined), { code: 'session_extensions_unavailable' });
const byCodePoint = (a, b) => (a < b ? -1 : a > b ? 1 : 0);
const canonical = value => JSON.stringify(value, (_key, item) => item && typeof item === 'object' && !Array.isArray(item)
  ? Object.fromEntries(Object.keys(item).sort(byCodePoint).map(key => [key, item[key]])) : item);

export async function sessionPlugins(metadata) {
  try {
    const snapshot = await bindSessionPlugins({ directory: metadata.path, sessionId: metadata.id, workspaceId: metadata.workspaceId });
    const plugins = Object.defineProperties(snapshot.plugins, { diagnostics: { value: snapshot.diagnostics }, digest: { value: snapshot.digest } });
    return { plugins, bindingPath: snapshot.binding_path, digest: snapshot.digest };
  } catch (cause) {
    throw fault('Cannot restore the session plugin binding. Restore its recorded revisions or start a new session.', cause);
  }
}

export async function readRuntimeSurface(directory, bindingDigest) {
  const resolved = resolve(directory);
  if (await realpath(resolved) !== resolved) throw fault('Session directory cannot contain symlinks');
  const path = join(resolved, 'extension-capabilities.json');
  try {
    const info = await lstat(path);
    if (!info.isFile() || info.isSymbolicLink() || (info.mode & 0o077)) throw fault('Session capability binding must be a private regular file');
    const value = JSON.parse(await readFile(path, 'utf8'));
    if (!value || typeof value !== 'object' || Array.isArray(value)) throw fault('Session capability binding is invalid or changed');
    const { digest, ...surface } = value;
    if (!['coragent-session-capabilities/1', 'coragent-session-capabilities/2'].includes(value.schema_version)
        || value.binding_digest !== bindingDigest
        || !Array.isArray(value.tools)
        || digest !== 'sha256:' + createHash('sha256').update(canonical(surface)).digest('hex')) throw fault('Session capability binding is invalid or changed');
    if (value.schema_version === 'coragent-session-capabilities/2') {
      const contracts = value.mcp_contracts;
      if (!contracts || typeof contracts !== 'object' || Array.isArray(contracts)
          || Object.values(contracts).some(list => !Array.isArray(list) || list.some(item =>
            !item || typeof item !== 'object' || typeof item.name !== 'string' || !item.name.trim()
            || !item.inputSchema || typeof item.inputSchema !== 'object' || Array.isArray(item.inputSchema)))) {
        throw fault('Session capability binding is invalid or changed');
      }
    }
    return value;
  } catch (cause) {
    if (cause.code === 'ENOENT') {
      try { await lstat(join(resolved, 'session.sqlite')); }
      catch (error) { if (error.code === 'ENOENT') return null; throw error; }
      throw fault('Existing session has no capability binding; restore its binding or start a new session');
    }
    throw fault('Session capability binding is unreadable or corrupt', cause);
  }
}

/** Written before Pi storage is opened. A restart cannot change an existing tool contract. */
export async function bindRuntimeSurface(directory, bindingDigest, runtime) {
  const resolvedDir = resolve(directory);
  const physicalDir = await realpath(resolvedDir);
  if (physicalDir !== resolvedDir) throw fault('Session directory cannot contain symlinks');
  const surface = { schema_version: 'coragent-session-capabilities/2', binding_digest: bindingDigest,
    tools: runtime.tools.map(tool => ({ name: tool.name, description: tool.description, parameters: tool.parameters, metadata: tool.metadata }))
      .sort((a, b) => byCodePoint(a.name, b.name)),
    extensions: runtime.extensions.map(extension => ({
      name: extension.name,
      sections: (extension.sections ?? []).map(item => item.key).sort(byCodePoint),
      hooks: (extension.hooks ?? []).map(item => ({ task: item.task, events: Object.keys(item.handlers ?? {}).sort(byCodePoint) }))
        .sort((a, b) => byCodePoint(a.task, b.task) || byCodePoint(a.events.join(','), b.events.join(','))),
    })).sort((a, b) => byCodePoint(a.name, b.name)),
    skills: (runtime.skills ?? []).map(skill => ({ name: skill.name, digest: skill.digest }))
      .sort((a, b) => byCodePoint(a.name, b.name)),
    mcp_contracts: runtime.mcpContracts ?? {} };
  const record = { ...surface, digest: 'sha256:' + createHash('sha256').update(canonical(surface)).digest('hex') };
  const path = join(physicalDir, 'extension-capabilities.json');
  try {
    const stat = await lstat(path);
    if (!stat.isFile() || stat.isSymbolicLink() || (stat.mode & 0o077)) throw fault('Session capability binding must be a private regular file');
    const existing = await readRuntimeSurface(physicalDir, bindingDigest);
    const comparable = value => {
      const {digest, unavailable, schema_version, mcp_contracts, ...contract} = value;
      return { ...contract, ...(existing.schema_version === 'coragent-session-capabilities/2' ? {mcp_contracts: mcp_contracts ?? {}} : {}) };
    };
    if (canonical(comparable(existing)) !== canonical(comparable(record))) throw fault('Session plugin interface changed; restore its recorded contract or start a new session');
    return;
  } catch (error) { if (error.code !== 'ENOENT') throw error; }
  try {
    await lstat(join(physicalDir, 'session.sqlite'));
    throw fault('Existing session has no capability binding; restore its binding or start a new session');
  } catch (error) { if (error.code !== 'ENOENT') throw error; }
  const temporary = join(physicalDir, `.extension-capabilities-${randomUUID()}`);
  const file = await open(temporary, 'wx', 0o600);
  let closed = false;
  try {
    await file.writeFile(canonical(record) + '\n');
    await file.sync();
    await file.close();
    closed = true;
    try { await link(temporary, path); }
    catch (error) {
      if (error.code !== 'EEXIST') throw error;
      return bindRuntimeSurface(physicalDir, bindingDigest, runtime);
    }
    const parent = await open(physicalDir, 'r');
    try { await parent.sync(); } finally { await parent.close(); }
  } finally {
    if (!closed) await file.close().catch(() => {});
    await unlink(temporary).catch(() => {});
  }
}
