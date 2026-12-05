import { createHash } from 'node:crypto';
import { existsSync } from 'node:fs';
import { lstat, readFile, readdir } from 'node:fs/promises';
import { delimiter, dirname, isAbsolute, join, relative, resolve, sep } from 'node:path';

const ID = /^[a-z][a-z0-9-]{0,31}$/;
const SECTION = /^[a-z][a-z0-9_]{0,63}$/;
const hash = bytes => `sha256:${createHash('sha256').update(bytes).digest('hex')}`;

function ownedPath(root, value, { allowDot = false } = {}) {
  if (typeof value !== 'string' || !value || value.includes('\\') || isAbsolute(value)
      || value.split('/').some(part => part === '..' || part === '' || part === '.') && !(allowDot && value === '.')) {
    throw new Error('Invalid plugin resource path');
  }
  const path = resolve(root, value);
  if (path === root && allowDot) return path;
  const child = relative(root, path);
  if (!child || child === '..' || child.startsWith(`..${sep}`) || isAbsolute(child)) throw new Error('Plugin resource escapes root');
  return path;
}

async function assertNoSymlinkPrefix(path) {
  for (let current = resolve(path); ; current = dirname(current)) {
    if ((await lstat(current)).isSymbolicLink()) throw new Error('Plugin path cannot contain symlinks');
    if (dirname(current) === current) break;
  }
}

async function walk(path, files) {
  const info = await lstat(path);
  if (info.isSymbolicLink()) throw new Error('Plugin resource cannot be a symlink');
  if (info.isDirectory()) {
    for (const name of (await readdir(path)).sort()) {
      if (name !== '__pycache__') await walk(join(path, name), files);
    }
  } else if (info.isFile()) {
    if (!path.endsWith('.pyc') && !path.endsWith('.pyo')) files.push(path);
  } else throw new Error('Plugin resource must be a regular file');
}

function strings(manifest, field) {
  const items = manifest[field] ?? [];
  if (!Array.isArray(items) || items.some(item => typeof item !== 'string' || !item) || new Set(items).size !== items.length) {
    throw new Error(`Invalid plugin ${field}`);
  }
  return items;
}

export async function verifyPlugin(directory) {
  const root = resolve(directory);
  await assertNoSymlinkPrefix(root);
  const files = [];
  await walk(root, files);
  const manifest = JSON.parse(await readFile(join(root, 'plugin.json'), 'utf8'));
  if (manifest?.schema_version !== 'coragent-plugin/1' || !ID.test(manifest.id)
      || typeof manifest.name !== 'string' || !manifest.name.trim()
      || typeof manifest.version !== 'string' || !manifest.version.trim()
      || (manifest.requires_core_api ?? 1) !== 1) throw new Error('Invalid or incompatible plugin manifest');
  if (Object.keys(manifest).some(key => !['schema_version', 'id', 'name', 'version', 'description', 'requires_core_api', 'skills', 'execution', 'environments', 'config_sections', 'tools', 'resources'].includes(key))) throw new Error('Unsupported plugin manifest field');
  const resourcesRel = manifest.resources ?? 'resources.json';
  const inventoryBytes = await readFile(ownedPath(root, resourcesRel));
  const inventory = JSON.parse(inventoryBytes);
  if (inventory?.schema_version !== 'coragent-resources/1' || !inventory.files || typeof inventory.files !== 'object' || Array.isArray(inventory.files)) {
    throw new Error('Invalid plugin resource inventory');
  }
  const resourceFiles = files.filter(file => relative(root, file).split(sep).join('/') !== resourcesRel);
  const observed = new Set();
  for (const file of resourceFiles) {
    const key = relative(root, file).split(sep).join('/');
    observed.add(key);
    if (inventory.files[key] !== hash(await readFile(file))) throw new Error(`Plugin resource digest mismatch: ${key}`);
  }
  for (const key of Object.keys(inventory.files)) if (!observed.has(key)) throw new Error(`Plugin resource is missing: ${key}`);
  const skillRoots = [];
  for (const item of strings(manifest, 'skills')) {
    const path = ownedPath(root, item, { allowDot: true });
    if (!(await lstat(path)).isDirectory()) throw new Error('Missing plugin Skill directory');
    skillRoots.push(path);
  }
  for (const field of ['execution', 'environments']) for (const item of strings(manifest, field)) {
    if (!(await lstat(ownedPath(root, item))).isFile()) throw new Error(`Missing plugin ${field} declaration`);
  }
  const sections = manifest.config_sections ?? {};
  if (typeof sections !== 'object' || Array.isArray(sections) || sections === null) throw new Error('Invalid plugin configuration declarations');
  const filenames = new Set();
  for (const [name, spec] of Object.entries(sections)) {
    if (!SECTION.test(name) || !spec || typeof spec !== 'object' || Array.isArray(spec) || Object.keys(spec).some(key => !['validator', 'validator_function', 'generated_filename', 'env_var', 'inject_backends'].includes(key)) || !/^[A-Za-z_][A-Za-z0-9_]*$/.test(spec.validator_function)) {
      throw new Error('Invalid plugin configuration section');
    }
    if (!(await lstat(ownedPath(root, spec.validator))).isFile()) throw new Error('Missing plugin configuration validator');
    const filename = spec.generated_filename ?? `${name}.toml`;
    if (typeof filename !== 'string' || !filename || ['.', '..'].includes(filename) || /[/\\]/.test(filename) || filenames.has(filename)) {
      throw new Error('Invalid or duplicate plugin configuration filename');
    }
    filenames.add(filename);
    if (spec.env_var !== undefined && !/^[A-Z][A-Z0-9_]{0,127}$/.test(spec.env_var)) throw new Error('Invalid plugin environment variable');
    strings(spec, 'inject_backends');
  }
  const tools = manifest.tools ?? [];
  if (!Array.isArray(tools)) throw new Error('Plugin tools must be an array');
  const names = new Set();
  for (const tool of tools) {
    if (!tool || typeof tool !== 'object' || Object.keys(tool).some(key => !['name', 'description', 'parameters', 'command', 'effect', 'timeout_seconds', 'pass_environment'].includes(key))
        || !/^[a-z][a-z0-9_]{0,23}$/.test(tool.name) || names.has(tool.name)
        || typeof tool.description !== 'string' || !tool.description.trim()
        || tool.parameters?.type !== 'object' || !['read', 'external_write'].includes(tool.effect)
        || !Number.isInteger(tool.timeout_seconds ?? 60) || (tool.timeout_seconds ?? 60) < 1 || (tool.timeout_seconds ?? 60) > 600
        || !Array.isArray(tool.command) || !tool.command.length || tool.command.some(arg => typeof arg !== 'string' || !arg || arg.includes('\0'))) {
      throw new Error('Invalid plugin tool declaration');
    }
    if (strings(tool, 'pass_environment').some(name => !/^[A-Z][A-Z0-9_]{0,127}$/.test(name))) throw new Error('Invalid plugin tool environment variable');
    names.add(tool.name);
    const entries = tool.command.filter(arg => arg.startsWith('{plugin}/'));
    if (!entries.length) throw new Error('Plugin tool must reference a verified entrypoint');
    for (const arg of entries) if (!observed.has(arg.slice(9))) throw new Error('Missing plugin tool entrypoint');
  }
  return { id: manifest.id, name: manifest.name, version: manifest.version, digest: hash(inventoryBytes),
    root, skillRoots, tools, resources: inventory.files, resourceFiles };
}

export async function loadInstalledPlugins({ packageRoot, installRoot, pluginDirs, strict = false } = {}) {
  const diagnostics = [], candidates = [];
  const failed = (id, error) => {
    if (strict) throw error;
    diagnostics.push({ id, state: 'unavailable', error: error.message });
  };
  const directories = pluginDirs ?? (installRoot ? [join(installRoot, 'plugins')] : process.env.CORAGENT_PLUGIN_DIRS !== undefined
    ? process.env.CORAGENT_PLUGIN_DIRS.split(delimiter).filter(value => value.trim())
    : process.env.CORAGENT_INSTALL_ROOT ? [join(process.env.CORAGENT_INSTALL_ROOT, 'plugins')] : []);
  for (const value of directories) {
    const directory = resolve(value);
    try {
      if (!existsSync(directory)) continue;
      await assertNoSymlinkPrefix(directory);
      if (existsSync(join(directory, 'plugin.json'))) { candidates.push({ root: directory }); continue; }
      for (const name of (await readdir(directory)).sort()) {
        if (name.startsWith('.') || name === '__pycache__') continue;
        try {
          const path = join(directory, name), info = await lstat(path);
          if (info.isSymbolicLink()) throw new Error('Plugin selection cannot be a symlink');
          if (info.isDirectory() && existsSync(join(path, 'plugin.json'))) candidates.push({ root: path });
          else if (name.endsWith('.json') && info.isFile()) {
            const id = name.slice(0, -5), selected = JSON.parse(await readFile(path, 'utf8'));
            if (!ID.test(id) || selected?.schema_version !== 'coragent-plugin-selection/1'
                || typeof selected.enabled !== 'boolean' || !/^[a-f0-9]{64}$/.test(selected.digest)) throw new Error('Invalid plugin selection');
            if (selected.enabled) candidates.push({ root: join(directory, '.versions', id, selected.digest), id, digest: `sha256:${selected.digest}` });
          }
        } catch (error) { failed(name.replace(/\.json$/, ''), error); }
      }
    } catch (error) { failed(directory, error); }
  }
  const plugins = [], seen = new Set(), conflicted = new Set();
  for (const selected of candidates) {
    try {
      const plugin = await verifyPlugin(selected.root);
      if (selected.id && (selected.id !== plugin.id || selected.digest !== plugin.digest)) throw new Error('Plugin revision identity mismatch');
      if (seen.has(plugin.id)) { conflicted.add(plugin.id); throw new Error(`Duplicate plugin id: ${plugin.id}`); }
      seen.add(plugin.id);
      plugins.push(plugin);
    } catch (error) { failed(selected.id ?? selected.root, error); }
  }
  return Object.defineProperty(plugins.filter(plugin => !conflicted.has(plugin.id)), 'diagnostics', { value: diagnostics });
}
