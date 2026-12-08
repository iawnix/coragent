import { createHash } from "node:crypto";
import { lstat, readFile, readdir } from "node:fs/promises";
import { dirname, isAbsolute, join, relative, resolve, sep } from "node:path";
import { packageRoot as installedRoot } from "../platform/resources.mjs";
import { loadPi } from "../runtime/source.mjs";
import { loadInstalledPlugins } from "./plugins.mjs";

function ownedPath(root, value) {
  const path = resolve(root, value);
  const child = relative(root, path);
  if (!child || child.startsWith(`..${sep}`) || child === ".." || isAbsolute(child)) {
    throw new Error(`Resource escapes package: ${value}`);
  }
  return path;
}

async function regularTree(root, path, files) {
  const info = await lstat(path);
  if (info.isSymbolicLink()) throw new Error(`Managed resource must not be a symlink: ${relative(root, path)}`);
  if (info.isDirectory()) {
    for (const entry of await readdir(path)) await regularTree(root, join(path, entry), files);
  } else if (info.isFile()) {
    files.push(path);
  } else {
    throw new Error(`Managed resource is not a regular file: ${relative(root, path)}`);
  }
}

/** Integrity belongs to the installation; parsing and prompt syntax belong to Pi. */
export async function loadProductSkills({ packageRoot = installedRoot, installRoot, pluginDirs, plugins: selectedPlugins } = {}) {
  packageRoot = resolve(packageRoot);
  const [manifest, inventory, { loadSkills }, packs] = await Promise.all([
    readFile(join(packageRoot, "package.json"), "utf8").then(JSON.parse),
    readFile(join(packageRoot, "packaging/coragent_packaging/manifests/resources.json"), "utf8").then(JSON.parse),
    loadPi("skills"),
    selectedPlugins ?? loadInstalledPlugins({ installRoot, pluginDirs }),
  ]);
  if (inventory.schema_version !== "coragent-resources/1") throw new Error("Invalid resource inventory");
  const skillRoots = manifest.pi.skills.map(value => ownedPath(packageRoot, value));
  const resourceFiles = [];
  const checkAncestors = async target => {
    for (let parent = dirname(target); parent !== packageRoot; parent = dirname(parent)) {
      if ((await lstat(parent)).isSymbolicLink()) throw new Error("Managed resource parent must not be a symlink");
    }
  };
  for (const root of skillRoots) {
    // Check ancestors as well as descendants so a replaced grouping directory
    // cannot redirect the selected Skill tree outside the managed package.
    await checkAncestors(root);
    await regularTree(packageRoot, root, resourceFiles);
  }
  const promptFile = ownedPath(packageRoot, "apps/agent/prompts/coragent.md");
  await checkAncestors(dirname(promptFile));
  await regularTree(packageRoot, dirname(promptFile), resourceFiles);
  if (!resourceFiles.includes(promptFile)) throw new Error("Managed system prompt is missing");
  for (const file of resourceFiles) {
    const key = relative(packageRoot, file).split(sep).join("/");
    const digest = `sha256:${createHash("sha256").update(await readFile(file)).digest("hex")}`;
    if (inventory.files[key] !== digest) throw new Error(`Managed resource digest mismatch: ${key}`);
  }
  const observed = new Set(resourceFiles.map(file => relative(packageRoot, file).split(sep).join("/")));
  const prefixes = [...skillRoots, dirname(promptFile)].map(path => `${relative(packageRoot, path).split(sep).join("/")}/`);
  for (const key of Object.keys(inventory.files)) {
    if (prefixes.some(prefix => key.startsWith(prefix)) && !observed.has(key)) {
      throw new Error(`Managed resource is missing: ${key}`);
    }
  }

  const core = loadSkills({ cwd: packageRoot, agentDir: packageRoot, skillPaths: skillRoots, includeDefaults: false });
  if (core.diagnostics.length) throw new Error(`Core Skill loading failed: ${core.diagnostics.map(item => item.message).join('; ')}`);
  const skills = core.skills.map(skill => ({ ...skill,
    digest: inventory.files[relative(packageRoot, skill.filePath).split(sep).join('/')],
    plugin_id: null, provenance_schema: 'coragent-skill-provenance/1',
  }));
  const plugins = [], diagnostics = [...packs.diagnostics];
  for (const plugin of packs) {
    try {
      const loaded = loadSkills({ cwd: plugin.root, agentDir: plugin.root, skillPaths: plugin.skillRoots, includeDefaults: false });
      if (loaded.diagnostics.length) throw new Error(loaded.diagnostics.map(item => item.message).join('; '));
      const names = new Set();
      for (const skill of loaded.skills) {
        if (names.has(skill.name)) throw new Error('Duplicate Skill in plugin');
        names.add(skill.name);
      }
      for (const skill of loaded.skills) {
        const key = relative(plugin.root, skill.filePath).split(sep).join('/');
        const digest = plugin.resources[key];
        if (!digest) throw new Error(`Plugin skill missing from verified resource manifest: ${key}`);
        const liveDigest = `sha256:${createHash('sha256').update(await readFile(skill.filePath)).digest('hex')}`;
        if (liveDigest !== digest) throw new Error(`Plugin skill digest mismatch: ${key}`);
        skills.push({ ...skill, name: `${plugin.id}/${skill.name}`,
          digest,
          plugin_id: plugin.id, plugin_digest: plugin.digest, provenance_schema: 'coragent-skill-provenance/1',
        });
      }
      resourceFiles.push(...plugin.resourceFiles);
      plugins.push(plugin);
    } catch (error) { diagnostics.push({ id: plugin.id, state: 'unavailable', error: error.message }); }
  }
  return { packageRoot, skillsRoot: packageRoot, skills, resourceFiles, plugins, diagnostics };
}
