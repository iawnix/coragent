import { startQrunFixture } from "./qrun-fixture.mjs";
import { createHash } from "node:crypto";
import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import { mkdir, mkdtemp, readFile, writeFile, rm, readdir, symlink } from "node:fs/promises";
import { createServer } from "node:http";
import { dirname, join, resolve, relative } from "node:path";
import { pathToFileURL, fileURLToPath } from "node:url";
import { execFile } from "node:child_process";
import { promisify } from "node:util";
import test from "node:test";
import { TEST_ROOT, TEST_SOCKET_ROOT, retainPiDiagnostics, managedPython, pinnedPiSource, assertInstalledRuntime } from "./test-environment.mjs";

const execute = promisify(execFile);
const sourceRoot = pinnedPiSource();
const packageRoot = resolve(process.env.CORAGENT_TEST_PACKAGE_ROOT || process.cwd());
const quote = value => `'${value.replaceAll("'", "'\\''")}'`;

test("Worker reads installed Skills, runs a Job, publishes a Node result after a Monitor next_run and restart", {
  timeout: 120_000,
}, async () => {
  await assertInstalledRuntime(packageRoot);
  await mkdir(TEST_ROOT, { recursive: true });
  const root = await mkdtemp(join(TEST_ROOT, "flow-"));
  const socketRoot = join(TEST_SOCKET_ROOT, "f");
  await mkdir(socketRoot);
  const saved = { ...process.env };
  let closeQueue;
  let completed = false;
  let backend, server, monitorRequest, host, jobWorker, jobWorkerController, jobWorkerError;
  let nodeId, outputArtifact;
  const requests = [];
  let stage = "prepare";
  try {
    process.env.CORAGENT_DEBUG = "1";
    process.env.CORAGENT_CACHE_DIAGNOSTICS = "1";
    process.env.CORAGENT_PI_DIAGNOSTIC_FILE = join(root, "pi-child.log");
    const agentDir = join(root, "agent");
    const workspaceRoot = join(root, "workspaces");
    const workspace = join(workspaceRoot, "flow");
    const python = managedPython();
    await mkdir(agentDir); await mkdir(workspaceRoot);
    const config = join(root, "email.toml");
    await writeFile(config, 'enabled=true\nprovider="smtp"\npreset="custom"\nhost="127.0.0.1"\nport=9\nsecurity="ssl"\nusername="sender@example.test"\nrecipient="reader@example.test"\npassword_env="FIXTURE_MAIL_PASSWORD"\n', { mode: 0o600 });
    Object.assign(process.env, { PI_CODING_AGENT_DIR: agentDir, PI_AGENT_DIR: agentDir, CORAGENT_PYTHON: python,
      PYTHONDONTWRITEBYTECODE: "1", CORAGENT_PLUGIN_EMAIL_CONFIG: config });
    delete process.env.CORAGENT_PLUGIN_DIRS;
    const pluginInstallRoot = process.env.CORAGENT_TEST_INSTALLED_ROOT || join(root, "plugin-host");
    process.env.CORAGENT_INSTALL_ROOT = pluginInstallRoot;
    process.env.CORAGENT_CREDENTIALS_FILE = join(root, "credentials.json");
    await writeFile(process.env.CORAGENT_CREDENTIALS_FILE, '{"models":{},"secrets":{}}\n', { mode: 0o600 });
    const pluginSource = fileURLToPath(new URL("../../../packs/", import.meta.url));
    const installer = join(packageRoot, "packaging/coragent_packaging/installer/installer.py");
    const pluginCommand = async (...args) => JSON.parse((await execute(python,
      ["-B", installer, "install", "plugin", ...args, "--install-root", pluginInstallRoot, "--json"])).stdout);
    const installed = {};
    const manifestPath = process.env.CORAGENT_TEST_PLUGINS_MANIFEST;
    if (process.env.CORAGENT_TEST_INSTALLED_ROOT) assert.ok(manifestPath, "installed acceptance requires exact plugin archives");
    const release = manifestPath ? JSON.parse(await readFile(manifestPath, 'utf8')) : null;
    for (const id of ["chemical", "email", "qrun", "batch-schedulers"]) {
      const entry = release?.plugins[id];
      const args = release
        ? [join(dirname(resolve(manifestPath)), entry.filename), '--expected-sha256', entry.sha256]
        : [join(pluginSource, id)];
      const result = await pluginCommand("install", ...args);
      if (release) {
        assert.equal(result.id, id); assert.equal(result.version, entry.version); assert.equal(result.digest, entry.digest);
      }
      assert.equal(result.ok, true);
      assert.ok(!relative(pluginInstallRoot, result.path).startsWith(".."));
      installed[id] = result.path;
    }
    // Exercise the archived scheduler protocol without contacting a cluster.
    const probe = await execute(python, ['-c',
      'import json,subprocess,sys; p=subprocess.run([sys.executable,sys.argv[1],"slurm"],input=json.dumps({"schema_version":"coragent-external-job/1","action":"probe"}),text=True,capture_output=True,check=True); print(p.stdout)',
      join(installed['batch-schedulers'], 'scripts/batch.py')]);
    assert.equal(JSON.parse(probe.stdout).schema_version, 'coragent-external-job/1');
    await pluginCommand("disable", "email");
    assert.equal((await pluginCommand("list")).plugins.find(plugin => plugin.id === "email").state, "disabled");
    await pluginCommand("enable", "email");
    const resource = path => {
      const match = /^packs\/([^/]+)\/(.*)$/.exec(path);
      return match ? join(installed[match[1]], match[2]) : join(packageRoot, path);
    };
    const jobConfig = join(root, "job.toml");
    closeQueue = await startQrunFixture(jobConfig, root, { qrunScript: join(installed.qrun, "scripts/qrun.py") });
    process.env.CORAGENT_JOB_CONFIG = jobConfig;
    await execute(python, [join(packageRoot, "apps/cli/workspace_mode.py"), "--root", workspace, "--workspace-id", "flow"]);
    const fixtureJobId = "job_1";
    const preparedPath = join(workspace, "prepared.json");
    const prepared = JSON.stringify({request_id:"fixture_run", work_id:"fixture_work", metadata:{skill:"fixture", configuration_sha256:"fixture"},
      command:[python,"-c","from pathlib import Path;Path('result.txt').write_text('fixture evidence')"],outputs:[{path:"result.txt",required:true,min_bytes:1}]});
    await writeFile(preparedPath, prepared);
    await writeFile(join(workspace, "large-history.txt"), "Historical artifact metadata\n".repeat(12000) + "TAIL_MUST_BE_TRUNCATED\n");
    const call = (name, args) => ({ name, arguments: args });
    const steps = [
      ...["skills/core/research-memory/SKILL.md", "skills/core/research-workflow/SKILL.md",
        "skills/core/research-memory/references/evidence.md", "skills/core/research-workflow/references/jobs-and-artifacts.md",
        "packs/chemical/skills/validation-energetics/SKILL.md", "packs/chemical/skills/cf22d/SKILL.md",
        "packs/chemical/skills/cf22d/references/cf22d_workflow.md", "packs/chemical/_shared/science.py",
        "packs/chemical/skills/reaction-mechanism/references/pathway_execution.md",
        "packs/chemical/skills/validation-energetics/references/kinetics_execution.md",
        "packs/chemical/skills/gaussian/references/electronic_states.md",
        "packs/chemical/skills/reaction-mechanism/SKILL.md",
        "packs/email/scripts/email_cli.py"].map(path => call("read", { path: resource(path) })),
      call("read", { path: resource("packs/email/skills/email/SKILL.md") }),
      call("bash", { command: [python, resource("packs/email/scripts/email_cli.py"), "check", "--root", workspace, "--output", join(workspace, "reports/email-check.json")].map(quote).join(" ") }),
      call("read", { path: resource("packs/chemical/skills/structure-prep/references/reaction_mapping.md") }),
      call("write", {path: join(workspace, "工具 verification.txt"), content: "initial marker\n"}),
      call("edit", {path: join(workspace, "工具 verification.txt"), edits: [{oldText: "initial marker", newText: "verified native tools"}]}),
      call("grep", {pattern: "verified native tools", path: workspace, literal: true}),
      call("find", {pattern: "*verification.txt", path: workspace}),
      call("ls", {path: workspace}),
      call("research_read", {}),
      call("research_create", {goal: "Check the fixture output", plan: "Run the fixture and inspect its actual outputs."}),
      () => call("research_update", {node_id:nodeId, note: "Prepare the first attempt."}),
      call("read", { path: join(workspace, "large-history.txt") }),
      () => call("job_start", {node_id:nodeId,request_file:preparedPath,request_sha256:createHash("sha256").update(prepared).digest("hex")}),
      "Waiting for the fixture Job.",
      call("job_status", {job_id:fixtureJobId}),
      call("job_collect", {job_id:fixtureJobId}),
      () => call("research_read", {ref:nodeId}),
      () => call("research_result", {node_id:nodeId, conclusion:"The fixture produced its required output. User delivery remains unrequested.", evidence_refs:[fixtureJobId], files:[{name:"result.txt",artifact_ref:outputArtifact}], as_assessment:true}),
      "Fixture evidence collected.",
    ];
    server = createServer(async (req, res) => {
      let body = ""; for await (const part of req) body += part;
      const request = JSON.parse(body);
      requests.push(request);
      const createdResult = request.messages.filter(message => message.role === "tool").map(message => {
        try { return JSON.parse(message.content); } catch { return null; }
      }).find(result => result?.node?.goal === "Check the fixture output");
      if (createdResult) nodeId = createdResult.node.id;
      const collected = request.messages.filter(message => message.role === "tool").map(message => {
        try { return JSON.parse(message.content); } catch { return null; }
      }).find(result => result?.artifacts?.some(artifact => artifact.path === "result.txt"));
      if (collected) outputArtifact = collected.artifacts.find(artifact => artifact.path === "result.txt").artifact_id;
      const pendingStep = steps[requests.length - 1] || "Unexpected continuation.";
      const step = typeof pendingStep === "function" ? pendingStep() : pendingStep;
      if (step?.name === "job_status") {
        const statusFile = join(workspace, `runs/jobs/${fixtureJobId}/status.json`);
        for (let i = 0; i < 100 && !existsSync(statusFile); i++) await new Promise(done => setTimeout(done, 20));
        assert.ok(existsSync(statusFile), "fixture process must finish before collection");
      }
      const delta = typeof step === "string" ? { role: "assistant", content: step } : {
        role: "assistant", tool_calls: [{ index: 0, id: `call_${requests.length}`, type: "function",
          function: { name: step.name, arguments: JSON.stringify(step.arguments) } }],
      };
      res.writeHead(200, { "Content-Type": "text/event-stream" });
      for (const [chunk, finish] of [[delta, null], [{}, typeof step === "string" ? "stop" : "tool_calls"]]) {
        res.write(`data: ${JSON.stringify({ id: `reply_${requests.length}`, object: "chat.completion.chunk", created: 1,
          model: "fixture", choices: [{ index: 0, delta: chunk, finish_reason: finish }] })}\n\n`);
      }
      res.end("data: [DONE]\n\n");
    });
    await new Promise(done => server.listen(0, "127.0.0.1", done));
    await writeFile(join(agentDir, "models.json"), JSON.stringify({ providers: { fixture: {
      baseUrl: `http://127.0.0.1:${server.address().port}/v1`, apiKey: "fixture-only", api: "openai-completions",
      models: [{ id: "fixture", name: "Fixture", reasoning: false, input: ["text"],
        cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 }, contextWindow: 400000, maxTokens: 4096 }],
    } } }));
    const { createCoRAgentHarnessBackend } = await import(pathToFileURL(join(packageRoot, "apps/agent/runtime/backend.mjs")));
    const packageAlias = join(root, "current-package");
    await symlink(packageRoot, packageAlias, "dir");
    const backendOptions = { sourceRoot, packageRoot: packageAlias, workspaceRoot,
      serverDirectory: socketRoot, sessionDir: join(root, "sessions"), stateRoot: join(root, "state"),
      model: { provider: "fixture", id: "fixture" } };
    stage = "start-backend";
    backend = await createCoRAgentHarnessBackend(backendOptions);
    stage = "create-session";
    const created = await backend.createSession({ workspace_id: "flow", model: { provider: "fixture", id: "fixture" } });
    const session_id = created.session.session_id;
    stage = "send-input";
    await backend.sendInput({ workspace_id: "flow", session_id, request_id: "fixture_request", client_message_id: "fixture_message",
      text: "Exercise the local fixture without sending mail.", mode: "auto" });
    const {runJobWorker} = await import(pathToFileURL(join(packageRoot,"apps/agent/host/jobs/worker.mjs")));
    const {startCoRAgentHost} = await import(pathToFileURL(join(packageRoot,"apps/agent/host/server.mjs")));
    const runJson = async (command, root, extra=[]) => JSON.parse((await execute(python,[join(packageRoot,"apps/cli/job_manager.py"),command,"--root",root,...extra])).stdout);
    let read, restarted=false, monitorDelivered=false;
    stage = "wait-flow";
    for (let i = 0; i < 250; i++) {
      read = await backend.readSession("flow", session_id);
      if (!read.session.is_streaming && existsSync(join(workspace, `operations/jobs/${fixtureJobId}.json`)) && !monitorDelivered) {
        if (!restarted) {
          await backend.close(); backend = await createCoRAgentHarnessBackend(backendOptions); restarted=true;
          assert.equal((await backend.listSessions("flow"))[0].online, false, "persisted Job outbox does not need a startup Worker");
          assert.equal((await backend.overviewBatch()).workers.hibernated, 1);
          const sendInput = backend.sendInput.bind(backend);
          backend.sendInput = params => {
            if (params.source === 'job_manager') monitorRequest = params;
            return sendInput(params);
          };
          const jobToken = 'local-job-worker-fixture';
          host = await startCoRAgentHost({ socketPath: join(socketRoot, 'host.sock'), workspaceRoot,
            stateRoot: join(root, 'state'), sessionBackend: backend, jobToken, monitorPollMs: 0 });
          process.env.CORAGENT_INTERNAL_JOB_TOKEN = jobToken;
          jobWorkerController = new AbortController();
          jobWorker = runJobWorker({ workspaceRoot, hostSocket: host.socketPath, stateRoot: join(root, 'state'),
            intervalMs: 100, once: false }, jobWorkerController.signal).catch(error => { jobWorkerError = error; });
        }
        assert.ifError(jobWorkerError);
        const status = await runJson('status', workspace);
        monitorDelivered = Boolean(monitorRequest) && status.pending_deliveries.length === 0;
      }
      if (requests.length >= steps.length && !read.session.is_streaming && monitorDelivered) break;
      await new Promise(done => setTimeout(done, 100));
    }
    assert.equal(read.session.is_streaming, false);
    assert.ok(restarted);
    assert.ok(monitorDelivered, JSON.stringify({ requests: requests.length, failure: read.snapshot.runtime_error,
      lastResult: read.snapshot.last_result }));
    assert.equal(requests.length, steps.length, JSON.stringify(read.snapshot.failure));
    const resident = await readFile(join(packageRoot, "apps/agent/prompts/coragent.md"), "utf8");
    const evidenceGuide = await readFile(join(packageRoot, "skills/core/research-memory/references/evidence.md"), "utf8");
    const firstSystem = requests[0].messages.filter(message => message.role === "system").map(message => String(message.content)).join("\n");
    assert.ok(firstSystem.includes(resident.trim()), "resident object semantics reach the first provider request");
    assert.equal(JSON.stringify(requests[0].messages).includes(evidenceGuide.trim()), false, "reference bodies are not preloaded");
    const toolResults = requests.at(-1).messages.filter(message => message.role === "tool");
    assert.ok(toolResults.some(result => String(result.content).includes(evidenceGuide.trim())), "evidence guidance reaches the model after an explicit read");
    assert.equal(toolResults.length, steps.filter(step => typeof step !== "string").length);
    for (const result of toolResults) {
      let parsed;
      try { parsed = JSON.parse(result.content); } catch { continue; }
      assert.notEqual(parsed.ok, false, `Scripted tool failed: ${result.content}`);
    }
    for (const result of toolResults) assert.doesNotMatch(String(result.content), /Tool call blocked|^research_decision_required|^operation references unknown/);
    assert.equal(await readFile(join(workspace, "工具 verification.txt"), "utf8"), "verified native tools\n");
    const nativeNames = ["read", "write", "edit", "bash", "grep", "find", "ls"];
    for (const name of nativeNames) {
      assert.ok(requests[0].tools.some(tool => tool.function.name === name));
      assert.ok(steps.some(step => step?.name === name));
    }
    for (const name of ["grep", "find", "ls"]) {
      const index = steps.findIndex(step => step?.name === name);
      const result = requests[index + 1].messages.filter(message => message.role === "tool").at(-1);
      assert.match(String(result.content), /verification\.txt/, `${name} output must reach the model`);
    }
    const publication = toolResults.at(-1);
    assert.ok(JSON.parse(publication.content).assessment_selected, publication.content);
    const journal = JSON.parse(await readFile(join(workspace, "research/journal.json")));
    const originals = journal.records.filter(r => r.origin === "user");
    assert.equal(originals.length, 1);
    const source = JSON.parse(await readFile(join(workspace, "research/records", originals[0].ref + ".json")));
    assert.equal(source.content, "Exercise the local fixture without sending mail.");
    assert.equal(source.data.session_id, session_id);
    const execution = JSON.parse(await readFile(join(workspace, `operations/executions/${fixtureJobId}.json`)));
    assert.equal(execution.state, "succeeded");
    assert.equal(execution.metadata.work_id, "fixture_work");
    assert.equal(execution.node_id, nodeId);
    assert.equal(monitorRequest.mode, "next_run");
    const node = JSON.parse(await readFile(join(workspace, "research/nodes", nodeId, "node.json")));
    assert.ok(node.assessment_ref);
    const result = JSON.parse(await readFile(join(workspace, "research/nodes", nodeId, "results", node.assessment_ref + ".json")));
    assert.match(result.conclusion, /fixture produced its required output/);
    const intent = JSON.parse(await readFile(join(workspace, `operations/jobs/${fixtureJobId}.json`)));
    assert.equal(intent.prepared_ref, "prepared_1", "Worker submits the file through Runtime's atomic preparation/dispatch boundary");
    const preparedRecord = JSON.parse(await readFile(join(workspace, "operations/references/records/prepared_1.json")));
    assert.equal(preparedRecord.payload.source_sha256, createHash("sha256").update(prepared).digest("hex"));
    assert.ok(journal.records.some(r => r.kind === "material"));
    for (const request of requests) {
      const snapshots = request.messages.filter(m => JSON.stringify(m.content).includes("<runtime_control"));
      assert.ok(snapshots.length >= 1, "each provider request retains its committed control snapshots");
      assert.equal(snapshots.at(-1).role, "user", "runtime data uses a user message carrier");
      assert.match(snapshots.at(-1).content, /origin="runtime"/);
    }
    const truncated = toolResults.find(result => String(result.content).includes("Historical artifact metadata"));
    assert.ok(truncated, "actual Native read result must reach the provider");
    assert.match(String(truncated.content), /Showing lines|truncated/);
    assert.doesNotMatch(String(truncated.content), /TAIL_MUST_BE_TRUNCATED/);
    const afterTruncation = requests[steps.findIndex(step => step?.name === "read" && step.arguments.path.endsWith("large-history.txt")) + 1];
    assert.match(JSON.stringify(afterTruncation.messages), /Exercise the local fixture/);
    assert.match(JSON.stringify(requests.at(-1).messages), /Exercise the local fixture/);
    assert.match(JSON.stringify(requests.at(-1).messages), /fixture produced its required output/);
    assert.equal(read.snapshot.messages.some(m => JSON.stringify(m).includes("<runtime_control")), true, "control snapshots remain in the durable transcript");
    const researchEntries = requests.at(-1).messages.filter(m => String(m.content).startsWith('<research_context origin="runtime">'));
    assert.ok(researchEntries.length >= 1, "the durable orientation remains available after internal evidence");
    assert.ok((await readdir(join(workspace, "operations/contexts"))).length > 0);
    assert.ok(journal.records.filter(r => r.origin === "agent").length >= 3);
    const email = JSON.parse(await readFile(join(workspace, "reports/email-check.json")));
    assert.equal(email.recipient, "reader@example.test");
    assert.equal(email.enabled, true);
    assert.equal(existsSync(join(workspace, "reports/email/deliveries")), false);
    assert.equal(requests.at(-1).messages.some(message => JSON.stringify(message.content).includes("Research turn ended")), false);
    assert.equal(existsSync(join(workspace, "lifecycle")), false);
    jobWorkerController.abort();
    await jobWorker;
    assert.ifError(jobWorkerError);
    const monitorRecord = await backend.inputStatus(monitorRequest);
    assert.ok(monitorRecord.operation_id);
    // Forget all process memory and recover by Pi's durable business ID.
    const requestCount = requests.length;
    read = await backend.readSession("flow", session_id);
    const activityBeforeRestart = (await backend.listSessions("flow"))[0].updated_at;
    assert.equal(Date.parse(activityBeforeRestart), Math.max(...read.snapshot.messages.map(message => message.timestamp)));
    await host.close();
    host = undefined;
    const cacheLog = await readFile(join(root, "sessions", "flow", session_id, "request-cache.jsonl"), "utf8");
    const cacheRows = cacheLog.trim().split("\n").map(JSON.parse).filter(row => row.phase === "response");
    assert.equal(cacheRows.length, requestCount);
    assert.ok(cacheRows.every(row => row.cache_read_status === "not_reported"));
    assert.ok(cacheRows.some(row => row.sources.some(source => source.producer === "user")));
    assert.ok(cacheRows.some(row => row.sources.some(source => source.producer === "job_manager")));
    assert.ok(cacheRows.some(row => row.prefix.common_prefix_bytes_lower_bound > 0));
    assert.doesNotMatch(cacheLog, /fixture-only|Exercise the local fixture|fixture evidence|runtime_control/);
    backend = await createCoRAgentHarnessBackend(backendOptions);
    assert.equal((await backend.listSessions("flow"))[0].updated_at, activityBeforeRestart);
    const recovered = await backend.sendInput(monitorRequest);
    assert.equal(recovered.accepted, true);
    assert.equal(recovered.operation_id, monitorRecord.operation_id);
    await new Promise(done => setTimeout(done, 100));
    assert.equal(requests.length, requestCount);

    completed = true;
  } catch (error) {
    console.error("Fixture stage:", stage, "requests:", requests.length);
    for (const file of await readdir(root, { recursive: true })) {
      if (file.endsWith(".log")) console.error(file, await readFile(join(root, file), "utf8"));
    }
    throw error;
  } finally {
    try {
      jobWorkerController?.abort();
      await jobWorker;
      await host?.close();
      await backend?.close();
    }
    finally {
      await closeQueue?.();
      if (server) { server.closeAllConnections(); await new Promise(done => server.close(done)); }
      for (const key of Object.keys(process.env)) if (!(key in saved)) delete process.env[key];
      Object.assign(process.env, saved);
      if (!completed) await retainPiDiagnostics(socketRoot, join(root, "pi-diagnostics"));
      if (completed) await rm(root, { recursive: true, force: true });
      await rm(socketRoot, { recursive: true, force: true });
    }
  }
});
