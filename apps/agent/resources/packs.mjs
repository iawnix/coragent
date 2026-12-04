import { createHash } from "node:crypto";
import { existsSync } from "node:fs";
import { lstat, readFile, readdir } from "node:fs/promises";
import { delimiter, dirname, isAbsolute, join, relative, resolve, sep } from "node:path";

const PACK_SCHEMA = "coragent-domain-pack/1";
const RESOURCES_SCHEMA = "coragent-resources/1";
const PACK_ID_PATTERN = /^[a-z0-9][a-z0-9_-]{0,63}$/;

function ownedPath(root, value, { allowDot = false } = {}) {
  if (typeof value !== "string" || !value || value.includes("\\")) {
    throw new Error(`Domain pack path is invalid: ${String(value)}`);
  }
  if (value === ".") {
    if (!allowDot) throw new Error("Domain pack file path cannot be '.'");
    return root;
  }
  const path = resolve(root, value);
  const child = relative(root, path);
  if (!child || child.startsWith(`..${sep}`) || child === ".." || isAbsolute(child)) {
    throw new Error(`Domain pack resource escapes pack root: ${value}`);
  }
  return path;
}

async function assertNoSymlinkPrefix(target) {
  let current = resolve(target);
  while (true) {
    const info = await lstat(current);
    if (info.isSymbolicLink()) throw new Error(`Domain pack path cannot contain symlinks: ${current}`);
    const parent = dirname(current);
    if (parent === current) break;
    current = parent;
  }
}

async function walkRegularFiles(root, current, files) {
  const info = await lstat(current);
  if (info.isSymbolicLink()) throw new Error(`Domain pack resource must not be a symlink: ${relative(root, current)}`);
  if (info.isDirectory()) {
    for (const entry of (await readdir(current)).sort()) {
      if (entry === "__pycache__") continue;
      await walkRegularFiles(root, join(current, entry), files);
    }
  } else if (info.isFile()) {
    if (current.endsWith(".pyc") || current.endsWith(".pyo")) return;
    files.push(current);
  } else {
    throw new Error(`Domain pack resource is not a regular file: ${relative(root, current)}`);
  }
}

function stringList(manifest, field) {
  const value = manifest[field] ?? [];
  if (!Array.isArray(value) || value.some(item => typeof item !== "string" || !item)) {
    throw new Error(`Domain pack field ${field} must be a list of non-empty strings`);
  }
  if (new Set(value).size !== value.length) {
    throw new Error(`Domain pack field ${field} contains duplicate entries`);
  }
  return value;
}

export async function verifyDomainPack(packRoot) {
  const resolved = resolve(packRoot);
  await assertNoSymlinkPrefix(resolved);
  const manifestPath = join(resolved, "pack.json");
  const manifestInfo = await lstat(manifestPath);
  if (manifestInfo.isSymbolicLink() || !manifestInfo.isFile()) {
    throw new Error(`Domain pack is missing pack.json: ${resolved}`);
  }
  const manifest = JSON.parse(await readFile(manifestPath, "utf8"));
  if (!manifest || typeof manifest !== "object" || manifest.schema_version !== PACK_SCHEMA) {
    throw new Error(`Unsupported domain pack schema: ${manifestPath}`);
  }
  if (typeof manifest.id !== "string" || !PACK_ID_PATTERN.test(manifest.id)) {
    throw new Error(`Invalid domain pack id: ${String(manifest.id)}`);
  }
  const resourcesRel = manifest.resources ?? "resources.json";
  const resourcesPath = ownedPath(resolved, resourcesRel);
  const inventory = JSON.parse(await readFile(resourcesPath, "utf8"));
  if (!inventory || inventory.schema_version !== RESOURCES_SCHEMA || !inventory.files || typeof inventory.files !== "object") {
    throw new Error(`Invalid domain pack resource inventory: ${resourcesPath}`);
  }

  const skillRoots = [];
  for (const item of stringList(manifest, "skills")) {
    const target = ownedPath(resolved, item, { allowDot: true });
    for (let parent = dirname(target); parent !== resolved && parent.startsWith(resolved); parent = dirname(parent)) {
      if ((await lstat(parent)).isSymbolicLink()) throw new Error(`Domain pack skill parent must not be a symlink: ${item}`);
    }
    const info = await lstat(target);
    if (info.isSymbolicLink() || !info.isDirectory()) throw new Error(`Domain pack skill directory is missing: ${item}`);
    skillRoots.push(target);
  }

  const allFiles = [];
  await walkRegularFiles(resolved, resolved, allFiles);
  const observed = new Set();
  for (const file of allFiles) {
    const key = relative(resolved, file).split(sep).join("/");
    if (key === resourcesRel) continue;
    observed.add(key);
    const digest = `sha256:${createHash("sha256").update(await readFile(file)).digest("hex")}`;
    if (inventory.files[key] !== digest) {
      throw new Error(`Domain pack ${manifest.id} resource digest mismatch: ${key}`);
    }
  }
  for (const key of Object.keys(inventory.files)) {
    if (!observed.has(key)) {
      throw new Error(`Domain pack ${manifest.id} resource is missing: ${key}`);
    }
  }

  return {
    id: manifest.id,
    name: manifest.name,
    version: manifest.version,
    root: resolved,
    skillRoots,
    resources: inventory.files,
    resourceFiles: allFiles.filter(file => relative(resolved, file).split(sep).join("/") !== resourcesRel),
  };
}

async function expandEntry(entry) {
  const resolved = resolve(entry);
  if (!existsSync(resolved)) return [];
  await assertNoSymlinkPrefix(resolved);
  const info = await lstat(resolved);
  if (!info.isDirectory()) throw new Error(`Domain pack search path must be a directory: ${resolved}`);
  if (existsSync(join(resolved, "pack.json"))) return [resolved];
  const roots = [];
  for (const name of (await readdir(resolved)).sort()) {
    if (name.startsWith(".") || name === "__pycache__") continue;
    const child = join(resolved, name);
    const childInfo = await lstat(child);
    if (childInfo.isSymbolicLink()) throw new Error(`Domain pack directory must not be a symlink: ${child}`);
    if (childInfo.isDirectory() && existsSync(join(child, "pack.json"))) roots.push(child);
  }
  return roots;
}

export async function loadInstalledPacks({ packageRoot, installRoot = process.env.CORAGENT_INSTALL_ROOT, packDirs } = {}) {
  const candidates = [];
  if (packDirs !== undefined) {
    for (const item of packDirs) {
      if (String(item).trim()) candidates.push(...await expandEntry(String(item).trim()));
    }
  } else if (process.env.CORAGENT_PACK_DIRS !== undefined) {
    const raw = process.env.CORAGENT_PACK_DIRS.trim();
    if (raw) {
      for (const item of raw.split(delimiter)) {
        if (item.trim()) candidates.push(...await expandEntry(item.trim()));
      }
    }
  } else if (installRoot) {
    const dir = join(resolve(installRoot), "packs");
    if (existsSync(dir)) candidates.push(...await expandEntry(dir));
  } else if (packageRoot) {
    const bundled = join(resolve(packageRoot), "packs");
    if (existsSync(bundled)) candidates.push(...await expandEntry(bundled));
  }

  const packs = [];
  const seen = new Set();
  for (const root of candidates) {
    const pack = await verifyDomainPack(root);
    if (seen.has(pack.id)) throw new Error(`Duplicate domain pack id: ${pack.id}`);
    seen.add(pack.id);
    packs.push(pack);
  }
  return packs;
}
