import assert from "node:assert/strict";
import { mkdtemp, mkdir, symlink, writeFile, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";
import { createPackageSourceReadGuard } from "../../../apps/agent/runtime/policy.mjs";
test("Harness package-source guard blocks private package reads but allows public skills", async () => {
  const root = await mkdtemp(join(tmpdir(), "t-"));
  const packageRoot = join(root, "package");
  const workspace = join(root, "workspace");
  const skillRoot = join(packageRoot, "skills", "chemical", "demo");
  await mkdir(skillRoot, { recursive: true });
  await mkdir(join(packageRoot, "src"), { recursive: true });
  await mkdir(workspace, { recursive: true });
  await writeFile(join(skillRoot, "SKILL.md"), "public\n");
  await writeFile(join(skillRoot, "run.py"), "print('ok')\n");
  await writeFile(join(packageRoot, "src", "private.mjs"), "private\n");
  const guard = createPackageSourceReadGuard({ packageRoot, cwd: workspace, publicKnowledgeRoots: [skillRoot] });
  try {
    assert.equal(guard({ toolName: "read", args: { path: join(packageRoot, "src", "private.mjs") } }).block !== undefined, true);
    assert.equal(guard({ toolName: "read", args: { path: join(skillRoot, "SKILL.md") } }), undefined);
    const missing = guard({ toolName: "read", args: { path: join(packageRoot, "skills/other/demo/SKILL.md") } });
    const recovery = JSON.parse(missing.block.reason);
    assert.equal(recovery.code, "skill_resource_not_found");
    assert.equal(recovery.resource_location, join(skillRoot, "SKILL.md"));
    assert.deepEqual(recovery.skill_locations, [join(skillRoot, "SKILL.md")]);
    const alias = guard({ toolName: "read", args: { path: join(packageRoot, "skills/demo/SKILL.md") } });
    assert.equal(JSON.parse(alias.block.reason).code, "skill_resource_not_found");
    assert.equal(alias.arguments, undefined);
    const aliasJob = guard({ toolName: "job_start", args: { command: ["python", join(packageRoot, "skills/demo/run.py")] } });
    assert.equal(JSON.parse(aliasJob.block.reason).code, "skill_resource_not_found");
    assert.equal(aliasJob.arguments, undefined);
    const rejectedJob = guard({ toolName: "job_start", args: { command: ["python", join(packageRoot, "skills/other/demo/run.py")] } });
    assert.equal(JSON.parse(rejectedJob.block.reason).code, "skill_resource_not_found");
    assert.equal(guard({ toolName: "job_start", args: { command: ["python", "skills/demo/run.py"] } }), undefined);
    assert.equal(guard({ toolName: "job_start", args: { command: ["python", "/remote/python/script.py"] } }), undefined);
    await symlink(join(packageRoot, "src", "private.mjs"), join(skillRoot, "escape.mjs"));
    assert.ok(guard({ toolName: "read", args: { path: join(skillRoot, "escape.mjs") } }).block);
    assert.equal(guard({ toolName: "grep", args: { path: workspace } }), undefined);
    assert.equal(guard({ toolName: "bash", args: { path: join(packageRoot, "src", "private.mjs") } }), undefined);
  } finally {
    await rm(root, { recursive: true, force: true });
  }
});

test("Harness package-source guard canonicalizes symlinked private files", async () => {
  const root = await mkdtemp(join(tmpdir(), "t-"));
  const packageRoot = join(root, "package");
  const outside = join(root, "outside");
  await mkdir(join(packageRoot, "src"), { recursive: true });
  await mkdir(outside, { recursive: true });
  await writeFile(join(outside, "private.mjs"), "private\n");
  await symlink(outside, join(packageRoot, "src", "linked"));
  const guard = createPackageSourceReadGuard({ packageRoot, cwd: root });
  try {
    // The canonical target is outside the package, so the guard does not
    // claim it; the normal filesystem policy remains responsible for it.
    assert.equal(guard({ toolName: "read", args: { path: join(packageRoot, "src", "linked", "private.mjs") } }), undefined);
  } finally {
    await rm(root, { recursive: true, force: true });
  }
});

test("Harness package-source guard returns skill_resource_not_found for mistyped installed plugin .versions paths", async () => {
  const root = await mkdtemp(join(tmpdir(), "t-"));
  const packageRoot = join(root, "package");
  const workspace = join(root, "workspace");
  const versionsRoot = join(root, "scripts", "install", "plugins", ".versions");
  const digest = "6d2b28233f7e0d47ccb1ef43d118a3b03bb84f8826f3bbcc7639da88f7d180e1";
  const typoDigest = "6d2b28233f7e0d47ccb1ef43d118a3b03bb84f8826fbbcc7639da88f7d180e1";
  const pluginRoot = join(versionsRoot, "qrun", digest);
  const pluginSkillRoot = join(pluginRoot, "skills", "qrun");
  await mkdir(join(packageRoot, "src"), { recursive: true });
  await mkdir(workspace, { recursive: true });
  await mkdir(pluginSkillRoot, { recursive: true });
  await mkdir(join(pluginRoot, "scripts"), { recursive: true });
  await writeFile(join(pluginSkillRoot, "SKILL.md"), "# Qrun\n");
  await writeFile(join(pluginRoot, "scripts", "qrun.py"), "print('ok')\n");
  await mkdir(join(pluginSkillRoot, "references"));
  await writeFile(join(pluginSkillRoot, "references", "usage.md"), "active");
  const guard = createPackageSourceReadGuard({
    packageRoot,
    cwd: workspace,
    publicKnowledgeRoots: [pluginSkillRoot],
    publicResourceFiles: [join(pluginRoot, "scripts", "qrun.py"), join(pluginSkillRoot, "references", "usage.md")],
    pluginRoots: [pluginRoot],
  });
  try {
    assert.equal(guard({ toolName: "read", args: { path: join(pluginSkillRoot, "SKILL.md") } }), undefined);
    assert.equal(guard({ toolName: "read", args: { path: join(pluginRoot, "scripts", "qrun.py") } }), undefined);
    const stale = join(versionsRoot, "qrun", "b".repeat(64));
    await mkdir(join(stale, "skills", "qrun"), { recursive: true });
    const oldFile = join(stale, "skills", "qrun", "SKILL.md");
    await writeFile(oldFile, "obsolete");
    await symlink(oldFile, join(workspace, "old"));
    const home = process.env.HOME;
    try {
      process.env.HOME = root;
      const shorthand = path => "~" + path.slice(root.length);
      for (const path of [oldFile, shorthand(oldFile)]) {
        const command = "PYTHONPATH=/other:" + path + ":/more python3 run.py";
        const error = JSON.parse(guard({ toolName: "bash", args: { command } }).block.reason);
        assert.equal(error.code, "inactive_plugin_resource");
        assert.equal(error.path, oldFile);
      }
      const active = shorthand(pluginRoot) + "/scripts";
      assert.equal(guard({ toolName: "bash", args: { command: "PYTHONPATH=" + active + ":/more python3" } }), undefined);
    } finally {
      if (home === undefined) delete process.env.HOME;
      else process.env.HOME = home;
    }
    for (const event of [
      { toolName: "read", args: { path: oldFile } },
      { toolName: "read", args: { path: "old" } },
      { toolName: "find", args: { path: versionsRoot } },
      { toolName: "grep", args: { path: stale } },
      { toolName: "ls", args: { path: join(versionsRoot, "qrun") } },
      { toolName: "job_start", args: { command: ["python3", oldFile] } },
      { toolName: "job_start", args: { inputs: [{ source: "old" }] } },
      { toolName: "job_start", args: { inputs: [oldFile] } },
      { toolName: "job_start", args: { command: ["run", "--script=" + oldFile] } },
      { toolName: "bash", args: { command: `find "${versionsRoot}/qrun" -name SKILL.md | head` } },
      { toolName: "bash", args: { command: `cat '${oldFile}'` } },
      { toolName: "bash", args: { command: `prepare --dependency ${oldFile}=staged` } },
    ]) {
      const rejected = JSON.parse(guard(event).block.reason);
      assert.equal(rejected.code, "inactive_plugin_resource");
      assert.deepEqual(rejected.skill_locations, [join(pluginSkillRoot, "SKILL.md")]);
    }
    assert.equal(guard({ toolName: "job_start", args: { command: ["python3", join(pluginRoot, "scripts", "qrun.py")] } }), undefined);
    assert.equal(guard({ toolName: "bash", args: { command: `cat ${pluginSkillRoot}/SKILL.md` } }), undefined);
    assert.equal(guard({ toolName: "bash", args: { command: `find ${versionsRoot}-backup` } }), undefined);
    const wrong = join(pluginRoot, "skills/qrun/qrun/references/usage.md");
    const hint = JSON.parse(guard({ toolName: "read", args: { path: wrong } }).block.reason);
    assert.equal(hint.resource_location, join(pluginSkillRoot, "references", "usage.md"));
    const staleHint = JSON.parse(guard({ toolName: "read", args: { path: join(stale, "scripts", "qrun.py") } }).block.reason);
    assert.equal(staleHint.resource_location, join(pluginRoot, "scripts", "qrun.py"));
    const misplaced = join(packageRoot, "skills/core/workflow/references/usage.md");
    const suggestion = JSON.parse(guard({ toolName: "read", args: { path: misplaced } }).block.reason);
    assert.equal(suggestion.resource_location, join(pluginSkillRoot, "references", "usage.md"));
    const mistyped = guard({
      toolName: "read",
      args: { path: join(versionsRoot, "qrun", typoDigest, "skills", "qrun", "SKILL.md") },
    });
    const recovery = JSON.parse(mistyped.block.reason);
    assert.equal(recovery.code, "skill_resource_not_found");
    assert.deepEqual(recovery.skill_locations, [join(pluginSkillRoot, "SKILL.md")]);
    const mistypedJob = guard({
      toolName: "job_start",
      args: { command: ["python3", join(versionsRoot, "qrun", typoDigest, "scripts", "qrun.py")] },
    });
    assert.equal(JSON.parse(mistypedJob.block.reason).resource_location, join(pluginRoot, "scripts", "qrun.py"));
    assert.equal(JSON.parse(mistypedJob.block.reason).code, "skill_resource_not_found");
    assert.deepEqual(JSON.parse(mistypedJob.block.reason).skill_locations, [join(pluginSkillRoot, "SKILL.md")]);
    assert.equal(guard({ toolName: "read", args: { path: join(workspace, "does-not-exist.txt") } }), undefined);
  } finally {
    await rm(root, { recursive: true, force: true });
  }
});

test("missing old release Skill reads suggest only exact files in the current verified Skill", async t => {
  const cwd = await mkdtemp(join(tmpdir(), "old-skill-"));
  t.after(() => rm(cwd, { recursive: true, force: true }));
  const packageRoot = join(cwd, "releases/new/agent");
  const old = join(cwd, "releases/old/agent");
  const skill = "skills/core/workflow";
  const current = join(packageRoot, skill, "SKILL.md");
  await mkdir(join(packageRoot, skill), { recursive: true });
  await writeFile(current, "current");
  const guard = createPackageSourceReadGuard({ cwd, packageRoot,
    publicKnowledgeRoots: [join(packageRoot, skill)], publicResourceFiles: [current, join(packageRoot, "private")] });
  const read = path => guard({ toolName: "read", args: { path } });
  const hint = read(join(old, skill, "SKILL.md"));
  assert.equal(JSON.parse(hint.block.reason).resource_location, current);
  assert.equal(hint.arguments, undefined);
  for (const path of [current, join(old, "private"), join(old, skill, "missing.md"), join(cwd, skill, "SKILL.md")]) {
    assert.equal(read(path), undefined);
  }
});

test("missing Core and plugin files resolve through the nearest existing symlinked parent", async t => {
  const cwd = await mkdtemp(join(tmpdir(), "skill-alias-"));
  t.after(() => rm(cwd, { recursive: true, force: true }));
  const install = join(cwd, "physical");
  const alias = join(cwd, "alias");
  const packageRoot = join(install, "releases/new/agent");
  const skill = "skills/core/workflow";
  const plugin = join(install, "plugins/.versions/example/pinned");
  const roots = [join(packageRoot, skill), join(plugin, "skills/demo")];
  const files = roots.map(root => join(root, "SKILL.md"));
  for (const root of roots) {
    await mkdir(root, { recursive: true });
    await writeFile(join(root, "SKILL.md"), "verified");
  }
  await symlink(install, alias);
  const guard = createPackageSourceReadGuard({ packageRoot, cwd, publicKnowledgeRoots: roots,
    publicResourceFiles: files, pluginRoots: [plugin] });
  for (const [path, expected] of [
    [join(alias, "releases/deleted/agent", skill, "SKILL.md"), files[0]],
    [join(alias, "plugins/.versions/example/deleted/skills/demo/SKILL.md"), files[1]],
  ]) {
    const hint = JSON.parse(guard({ toolName: "read", args: { path } }).block.reason);
    assert.equal(hint.code, "skill_resource_not_found");
    assert.equal(hint.resource_location, expected);
  }
  assert.equal(guard({ toolName: "read", args: { path: join(alias, "plugins/.versions/example/pinned/skills/demo/SKILL.md") } }), undefined);
});

test("retained Core releases are inactive even when their Skill files still exist", async t => {
  const cwd = await mkdtemp(join(tmpdir(), "rollback-skill-"));
  t.after(() => rm(cwd, { recursive: true, force: true }));
  const packageRoot = join(cwd, "releases/new/agent");
  const old = join(cwd, "releases/rollback/agent");
  const skill = "skills/core/workflow";
  for (const base of [old, packageRoot]) {
    await mkdir(join(base, skill, "references"), { recursive: true });
    await writeFile(join(base, skill, "SKILL.md"), base);
    await writeFile(join(base, skill, "references/jobs.md"), base);
    await writeFile(join(base, "private.mjs"), "private");
  }
  const current = join(packageRoot, skill, "SKILL.md");
  const stale = join(old, skill, "SKILL.md");
  const alias = join(cwd, "old-skill");
  await symlink(stale, alias);
  const guard = createPackageSourceReadGuard({ packageRoot, cwd, publicKnowledgeRoots: [join(packageRoot, skill)],
    publicResourceFiles: [current, join(packageRoot, skill, "references/jobs.md"), join(packageRoot, "private.mjs")] });
  for (const event of [
    { toolName: "read", args: { path: stale } },
    { toolName: "read", args: { path: alias } },
    { toolName: "grep", args: { path: stale } },
    { toolName: "bash", args: { command: `cat "${stale}"` } },
    { toolName: "job_start", args: { inputs: [{ source: stale }] } },
  ]) {
    const decision = guard(event);
    const hint = JSON.parse(decision.block.reason);
    assert.equal(hint.code, "inactive_core_resource");
    assert.equal(hint.resource_location, current);
    assert.equal(decision.arguments, undefined);
  }
  const read = path => guard({ toolName: "read", args: { path } });
  assert.equal(JSON.parse(read(join(old, skill, "references/jobs.md")).block.reason).resource_location,
    join(packageRoot, skill, "references/jobs.md"));
  assert.equal(JSON.parse(read(join(old, "private.mjs")).block.reason).resource_location, undefined);
  for (const toolName of ["ls", "find"]) {
    assert.ok(guard({ toolName, args: { path: old } }).block);
  }
  assert.equal(read(current), undefined);
  assert.equal(guard({ toolName: "bash", args: { command: `cat "${current}"` } }), undefined);
  assert.equal(read(join(cwd, "releases-backup/rollback/agent", skill, "SKILL.md")), undefined);
});
