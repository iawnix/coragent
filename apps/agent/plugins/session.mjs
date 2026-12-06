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

/** Written before Pi storage is opened. A restart cannot change an existing tool contract. */
export async function bindRuntimeSurface(directory, bindingDigest, runtime) {
  const resolvedDir = resolve(directory);
  const physicalDir = await realpath(resolvedDir);
  if (physicalDir !== resolvedDir) throw fault('Session directory cannot contain symlinks');
  const surface = { schema_version: 'coragent-session-capabilities/1', binding_digest: bindingDigest,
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
    unavailable: runtime.diagnostics.map(item => item.id).sort(byCodePoint) };
  const record = { ...surface, digest: 'sha256:' + createHash('sha256').update(canonical(surface)).digest('hex') };
  const path = join(physicalDir, 'extension-capabilities.json');
  try {
    const stat = await lstat(path);
    if (!stat.isFile() || stat.isSymbolicLink() || (stat.mode & 0o077)) throw fault('Session capability binding must be a private regular file');
    let existing;
    try { existing = JSON.parse(await readFile(path, 'utf8')); }
    catch (cause) { throw fault('Session capability binding is unreadable or corrupt', cause); }
    if (canonical(existing) !== canonical(record)) throw fault('Session plugin capabilities changed or became unavailable. Restore the recorded service/interface or start a new session.');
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
