import { createHash } from "node:crypto";
import { lstat, readFile, readdir } from "node:fs/promises";
import { dirname, isAbsolute, join, relative, resolve, sep } from "node:path";
import { packageRoot as installedRoot } from "../platform/resources.mjs";
import { loadPi } from "../runtime/source.mjs";
import { loadInstalledPacks } from "./packs.mjs";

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
export async function loadProductSkills({ packageRoot = installedRoot, installRoot = process.env.CORAGENT_INSTALL_ROOT, packDirs } = {}) {
  const [manifest, inventory, { loadSkills }, packs] = await Promise.all([
    readFile(join(packageRoot, "package.json"), "utf8").then(JSON.parse),
    readFile(join(packageRoot, "packaging/coragent_packaging/manifests/resources.json"), "utf8").then(JSON.parse),
    loadPi("skills"),
    loadInstalledPacks({ packageRoot, installRoot, packDirs }),
  ]);
  if (inventory.schema_version !== "coragent-resources/1") throw new Error("Invalid resource inventory");
  const skillRoots = manifest.pi.skills.map(value => ownedPath(packageRoot, value));
  const resourceFiles = [];
  for (const root of skillRoots) {
    // Check ancestors as well as descendants so a replaced grouping directory
    // cannot redirect the selected Skill tree outside the managed package.
    for (let parent = dirname(root); parent !== packageRoot; parent = dirname(parent)) {
      if ((await lstat(parent)).isSymbolicLink()) throw new Error("Managed resource parent must not be a symlink");
    }
    await regularTree(packageRoot, root, resourceFiles);
  }
  const promptFile = ownedPath(packageRoot, "apps/agent/prompts/coragent.md");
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

  const allSkillRoots = [...skillRoots];
  const digestByFile = new Map();
  const packIdByFile = new Map();
  for (const file of resourceFiles) {
    const key = relative(packageRoot, file).split(sep).join("/");
    digestByFile.set(resolve(file), inventory.files[key]);
    packIdByFile.set(resolve(file), null);
  }
  for (const pack of packs) {
    allSkillRoots.push(...pack.skillRoots);
    for (const file of pack.resourceFiles) {
      const key = relative(pack.root, file).split(sep).join("/");
      digestByFile.set(resolve(file), pack.resources[key]);
      packIdByFile.set(resolve(file), pack.id);
      resourceFiles.push(file);
    }
  }

  const loaded = loadSkills({ cwd: packageRoot, agentDir: packageRoot, skillPaths: allSkillRoots, includeDefaults: false });
  if (loaded.diagnostics.length) throw new Error(`Skill loading failed: ${loaded.diagnostics.map(item => item.message).join("; ")}`);
  const seenNames = new Set();
  const skills = loaded.skills.map(skill => {
    if (seenNames.has(skill.name)) throw new Error(`Duplicate skill name across core and domain packs: ${skill.name}`);
    seenNames.add(skill.name);
    const resolvedPath = resolve(skill.filePath);
    return {
      ...skill,
      digest: digestByFile.get(resolvedPath) ?? null,
      pack_id: packIdByFile.get(resolvedPath) ?? null,
      provenance_schema: "coragent-skill-provenance/1",
    };
  });
  return { packageRoot, skillsRoot: packageRoot, skills, resourceFiles, packs };
}
