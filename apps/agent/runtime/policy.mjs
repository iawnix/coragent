import { existsSync, realpathSync } from "node:fs";
import { homedir } from "node:os";
import { basename, dirname, isAbsolute, relative, resolve, sep } from "node:path";

// The retired ExtensionAPI path enforced this policy in its tool_call hook.
// The Harness has no ExtensionAPI, so keep the security boundary as a small,
// presentation-independent hook that can run for every client (TUI, phone,
// monitor, or another trusted client).
export const PACKAGE_READ_TOOLS = Object.freeze(["read", "grep", "find", "ls"]);

export function createPackageSourceReadGuard({
  packageRoot,
  cwd = process.cwd(),
  publicKnowledgeRoots = [],
  publicResourceFiles = [],
  pluginRoots = [],
}) {
  const root = canonicalPath(packageRoot);
  const releases = dirname(dirname(root));
  const publicRoots = publicKnowledgeRoots.map(canonicalPath);
  const publicFiles = new Set(publicResourceFiles.map(canonicalPath));
  // Pin the registry snapshot for this session, including plugins with no Skills.
  const selected = pluginRoots.map(canonicalPath);
  const stores = new Set(selected.map(path => dirname(dirname(path)))
    .filter(path => basename(path) === ".versions"));
  // Suggest only registered, unambiguous resources. Never rewrite tool arguments.
  function replacement(target, matches) {
    if (basename(target) === "SKILL.md" && matches.length === 1) return resolve(matches[0], "SKILL.md");
    const base = selected.find(path => isWithin(path, target))
      ?? [...stores].find(path => isWithin(path, target)) ?? root;
    const suffix = ("/" + relative(base, target)).match(/\/(references|scripts|_shared)\/.+$/);
    if (!suffix) return undefined;
    const candidates = [...publicFiles].filter(file => file.endsWith(suffix[0]));
    const local = candidates.filter(file => matches.some(base => isWithin(base, file)));
    if (local.length === 1) return local[0];
    return candidates.length === 1 ? candidates[0] : undefined;
  }
  function checkResource(target) {
    const inStore = [...stores].some(path => isWithin(path, target));
    const active = selected.some(path => isWithin(path, target));
    if (!inStore && !active && !isWithin(root, target)) return undefined;
    const exists = existsSync(target);
    if (exists && (!inStore || active)) return undefined;
    const segments = target.split(/[\\/]/);
    const matches = publicRoots.filter(path => segments.includes(basename(path)));
    return { block: { reason: JSON.stringify({ code: exists ? "inactive_plugin_resource" : "skill_resource_not_found", path: target,
      message: (exists ? "This path is outside the session's selected plugin versions." : "This path does not exist.")
        + " Use the exact listed Skill location and resolve references relative to it. Do not search historical installations.",
      resource_location: replacement(target, matches),
      skill_locations: (matches.length ? matches : publicRoots).map(path => resolve(path, "SKILL.md")),
    }) } };
  }
  return (event) => {
    if (!event) return undefined;
    const args = event.args && typeof event.args === "object" && !Array.isArray(event.args) ? event.args : {};
    // Catch literal history searches and script references, including quoted
    // paths and --dependency source=destination. This is not a shell sandbox.
    if (event.toolName === "bash" && typeof args.command === "string") {
      const command = args.command.replace(/(^|[\s"'=:;|&(<>\x60])~(?=\/)/g, (_, boundary) => boundary + homedir());
      for (const store of stores) {
        let offset = 0;
        while ((offset = command.indexOf(store, offset)) !== -1) {
          const start = offset;
          offset += store.length;
          if (start && !/[\s"'=:;|&(<>\x60]/.test(command[start - 1])) continue;
          const tail = command.slice(offset).match(/^[^\s"'=:;|&()<>\x60]*/)[0];
          if (tail && !tail.startsWith("/")) continue;
          const target = canonicalPath(store + tail);
          if (selected.some(base => isWithin(base, target))) continue;
          const blocked = checkResource(target);
          if (blocked) return blocked;
        }
      }
      return undefined;
    }
    if (event.toolName === "job_start") {
      // Relative argv paths belong to staged Job inputs. Input sources resolve
      // against the workspace, including aliases to an installed resource.
      const argv = Array.isArray(args.command) ? args.command : [];
      const inputs = Array.isArray(args.inputs) ? args.inputs : [];
      for (const argument of argv) {
        if (typeof argument !== "string") continue;
        const path = argument.replace(/^--[\w-]+=(?=\/)/, "");
        if (!isAbsolute(path)) continue;
        const blocked = checkResource(canonicalPath(path));
        if (blocked) return blocked;
      }
      for (const input of inputs) {
        const source = typeof input === "string" ? input : input?.source;
        if (typeof source !== "string") continue;
        const blocked = checkResource(resolveToolPath(source, cwd));
        if (blocked) return blocked;
      }
      return undefined;
    }
    if (!PACKAGE_READ_TOOLS.includes(event.toolName)) return undefined;
    const rawPath = typeof args.path === "string" && args.path.trim() ? args.path.trim() : "";
    const target = resolveToolPath(rawPath || cwd, cwd);
    // Resumed histories may contain absolute Core paths from a collected release.
    // Only suggest the corresponding file in this session's verified Skill tree.
    if (event.toolName === "read" && basename(root) === "agent" && basename(releases) === "releases"
        && isWithin(releases, target) && !isWithin(root, target) && !existsSync(target)) {
      const [, agent, ...parts] = relative(releases, target).split(sep);
      const current = resolve(root, ...parts);
      if (agent === "agent" && publicFiles.has(current) && publicRoots.some(path => isWithin(path, current))) {
        return { block: { reason: JSON.stringify({ code: "skill_resource_not_found", path: target,
          message: "This release path is missing. Read the current Skill resource.", resource_location: current }) } };
      }
    }
    const blocked = checkResource(target);
    if (blocked) return blocked;
    if (!isWithin(root, target) || publicRoots.some(path => isWithin(path, target)) || publicFiles.has(target)) return undefined;
    return {
      block: {
        reason: [
          "CoRAgent package implementation and tests are not usage documentation in the installed research runtime.",
          "Use the registered tool schema and research_read with an exact ref,",
          "or the listed Skill locations and their references/scripts. Diagnose or change package implementation",
          "from the separate authored checkout, then build and install a validated release.",
        ].join(" "),
      },
    };
  };
}

function resolveToolPath(value, cwd) {
  let expanded = value;
  if (value === "~") expanded = homedir();
  else if (value.startsWith("~/")) expanded = resolve(homedir(), value.slice(2));
  return canonicalPath(isAbsolute(expanded) ? resolve(expanded) : resolve(cwd, expanded));
}

function canonicalPath(path) {
  if (!existsSync(path)) return resolve(path);
  return realpathSync.native(path);
}

function isWithin(root, target) {
  const child = relative(root, target);
  return child === "" || (child !== ".." && !child.startsWith(".." + sep) && !isAbsolute(child));
}
