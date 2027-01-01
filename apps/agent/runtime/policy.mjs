import { existsSync, realpathSync } from "node:fs";
import { homedir } from "node:os";
import { basename, dirname, isAbsolute, relative, resolve } from "node:path";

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
  const publicRoots = publicKnowledgeRoots.map(canonicalPath);
  const publicFiles = new Set(publicResourceFiles.map(canonicalPath));
  // Pin the registry snapshot for this session, including plugins with no Skills.
  const selected = pluginRoots.map(canonicalPath);
  const stores = new Set(selected.map(path => dirname(dirname(path)))
    .filter(path => basename(path) === ".versions"));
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
      skill_locations: (matches.length ? matches : publicRoots).map(path => resolve(path, "SKILL.md")),
    }) } };
  }
  return (event) => {
    if (!event) return undefined;
    const args = event.args && typeof event.args === "object" && !Array.isArray(event.args) ? event.args : {};
    // Reject missing or unselected installed resources before allocating a Job.
    // Relative argv paths belong to staged Job inputs and are not package reads.
    if (event.toolName === "job_start" && Array.isArray(args.command)) {
      for (const argument of args.command) {
        if (typeof argument !== "string" || !isAbsolute(argument)) continue;
        const blocked = checkResource(canonicalPath(argument));
        if (blocked) return blocked;
      }
      return undefined;
    }
    if (!PACKAGE_READ_TOOLS.includes(event.toolName)) return undefined;
    const rawPath = typeof args.path === "string" && args.path.trim() ? args.path.trim() : "";
    const target = resolveToolPath(rawPath || cwd, cwd);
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
  return child === "" || (!child.startsWith("..") && !isAbsolute(child));
}
