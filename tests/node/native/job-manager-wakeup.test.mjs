import assert from "node:assert/strict";
import test from "node:test";
import { spawn } from "node:child_process";
import { createServer } from "node:http";
import { mkdir, mkdtemp, readFile, rm, symlink, writeFile } from "node:fs/promises";
import { join, resolve } from "node:path";
import { setTimeout as delay } from "node:timers/promises";
import { connectHost } from "../../../apps/agent/transport/host-client.mjs";
import { createDelegationClient } from "../../../apps/agent/delegation/client.mjs";
import { TEST_ROOT, TEST_SOCKET_ROOT, managedPython, pinnedPiSource } from "./test-environment.mjs";

test("real Host supervises job-manager CLI process and wakes a waiting task when a Qrun job finishes", { timeout: 90_000 }, async () => {
  const root = await mkdtemp(join(TEST_ROOT, "jm-wake-"));
  const socketRoot = await mkdtemp(join(TEST_SOCKET_ROOT, "jmw-"));
  const workspaceRoot = join(root, "workspaces");
  const stateRoot = join(root, "state");
  const sessionRoot = join(root, "sessions");
  const agentDir = join(root, "agent");
  const qrunPool = join(root, "qrun-pool");
  await mkdir(workspaceRoot, { recursive: true });
  await mkdir(stateRoot, { recursive: true, mode: 0o700 });
  await mkdir(sessionRoot, { recursive: true, mode: 0o700 });
  await mkdir(agentDir, { recursive: true, mode: 0o700 });
  await mkdir(qrunPool, { recursive: true, mode: 0o700 });

  const py = managedPython();
  const repoRoot = resolve(process.cwd());
  const qrunPy = join(repoRoot, "packs/qrun/scripts/qrun.py");
  const qrunSockDir = join(socketRoot, "qrun");
  await mkdir(qrunSockDir, { recursive: true, mode: 0o700 });

  // Deterministic state-driven mock LLM driving the full Core lifecycle:
  // task_begin -> bind_execution -> research_create -> job_start (2.5s Qrun job) -> task_update(wait) -> stop
  // AUTOMATIC WAKEUP by real supervised job-manager CLI process!
  // -> job_collect -> research_result -> artifact_create(assessment) -> task_read -> propose_completion -> final summary
  let step = 0;
  let subId = null;
  let taskId = null;
  let taskRev = 1;
  let bound = false;
  let nodeId = null;
  let jobId = null;
  let refreshedRevBeforeWait = false;
  let waited = false;
  let saidWait = false;
  let artId = null;
  let resultId = null;
  let assessArtId = null;
  let refreshedRevAfterAssess = false;
  let proposed = false;
  let wokeByMonitor = false;
  let lastToolResult;

  const model = createServer((req, res) => {
    const chunks = [];
    req.on("data", c => chunks.push(c));
    req.on("end", () => {
      step += 1;
      const body = JSON.parse(Buffer.concat(chunks).toString("utf8"));
      for (const msg of body.messages || []) {
        const text = typeof msg.content === "string"
          ? msg.content
          : Array.isArray(msg.content) ? msg.content.map(p => p.text || "").join("\n") : "";
        if (!subId) {
          const m = /"actual_user_submission_ids"\s*:\s*\["([0-9]+)"/.exec(text);
          if (m) subId = m[1];
        }
        if (msg.role === "tool") {
          lastToolResult = text;
          try {
            const parsed = JSON.parse(text);
            const payload = parsed?.result ?? parsed;
            if (typeof payload?.user_task_id === "string") taskId = payload.user_task_id;
            if (typeof payload?.revision === "number") taskRev = payload.revision;
            if (payload?.execution_selection) bound = true;
            if (payload?.state === "waiting") waited = true;
            if (payload?.state === "completing") proposed = true;
            if (typeof payload?.node?.id === "string") nodeId = payload.node.id;
            if (typeof payload?.id === "string" && payload.id.startsWith("node_")) nodeId = payload.id;
            if (typeof payload?.job_id === "string" && !jobId) jobId = payload.job_id;
            if (Array.isArray(payload?.artifacts)) {
              const outArt = payload.artifacts.find(a => a.path === "out.txt");
              if (outArt) artId = outArt.artifact_id;
            }
            if (typeof payload?.artifact_id === "string" && payload.artifact_id.startsWith("art_") && resultId) assessArtId = payload.artifact_id;
            if (typeof payload?.result?.id === "string" && payload.result.id.startsWith("result_")) resultId = payload.result.id;
            if (typeof payload?.id === "string" && payload.id.startsWith("result_")) resultId = payload.id;
          } catch {}
        }
      }
      res.writeHead(200, { "content-type": "text/event-stream" });
      const callTool = (name, args) => {
        res.write(`data: ${JSON.stringify({
          id: `jm-mock-${step}`, object: "chat.completion.chunk", created: 1, model: "fixture",
          choices: [{ index: 0, delta: { role: "assistant", tool_calls: [{ index: 0, id: `call_${step}`, type: "function", function: { name, arguments: JSON.stringify(args) } }] }, finish_reason: null }],
        })}\n\n`);
        res.write(`data: ${JSON.stringify({
          id: `jm-mock-${step}`, object: "chat.completion.chunk", created: 1, model: "fixture",
          choices: [{ index: 0, delta: {}, finish_reason: "tool_calls" }],
        })}\n\n`);
      };
      const say = content => {
        res.write(`data: ${JSON.stringify({
          id: `jm-mock-${step}`, object: "chat.completion.chunk", created: 1, model: "fixture",
          choices: [{ index: 0, delta: { role: "assistant", content }, finish_reason: null }],
        })}\n\n`);
        res.write(`data: ${JSON.stringify({
          id: `jm-mock-${step}`, object: "chat.completion.chunk", created: 1, model: "fixture",
          choices: [{ index: 0, delta: {}, finish_reason: "stop" }],
        })}\n\n`);
      };

      if (!taskId) {
        callTool("task_begin", {
          title: "Job manager wakeup check",
          objective: "Run one local Qrun job and verify automatic wakeup",
          source_submission_ids: [subId || "11"],
          criteria: [{ id: "done", description: "Job runs on Qrun and output is collected" }],
          next_action: "Bind execution and start the Qrun job.",
        });
      } else if (!bound) {
        callTool("task_update", { action: "bind_execution", expected_revision: taskRev });
      } else if (!nodeId) {
        callTool("research_create", {
          title: "Wakeup node",
          goal: "Run one local Qrun job",
          plan: "Write out.txt and verify collection after monitor wakeup",
          source_submission_ids: [subId || "11"],
        });
      } else if (!jobId) {
        callTool("job_start", {
          node_id: nodeId,
          command: [py, "-B", "-c", "import time; time.sleep(2.5); open('out.txt', 'w').write('ok-woken\\n')"],
          outputs: [{ path: "out.txt", required: true, min_bytes: 1 }],
        });
      } else if (!refreshedRevBeforeWait) {
        refreshedRevBeforeWait = true;
        callTool("task_read", {});
      } else if (!waited) {
        callTool("task_update", {
          action: "wait",
          expected_revision: taskRev,
          wait: { job_ids: [jobId], mode: "all" },
          next_action: "Collect job outputs and complete the task.",
        });
      } else if (!saidWait) {
        saidWait = true;
        say("Waiting for supervised job-manager wakeup.");
      } else if (!artId) {
        wokeByMonitor = true;
        callTool("job_collect", { job_id: jobId });
      } else if (!resultId) {
        callTool("research_result", {
          node_id: nodeId,
          summary: "Qrun job succeeded after automatic job-manager wakeup",
          conclusion: "out.txt was collected after job-manager delivered the wakeup event.",
          observation: "out.txt exists and is non-empty",
          limitations: "Synthetic wakeup regression test.",
          inputs: [artId],
          evidence_refs: [jobId],
          files: [{ name: "out.txt", artifact_ref: artId }],
        });
      } else if (!assessArtId) {
        callTool("artifact_create", {
          name: "wakeup-assessment.json",
          media_type: "application/json",
          content: JSON.stringify({
            schema_version: "task-assessment/1",
            workspace_id: "jm-wake-ws",
            user_task_id: taskId,
            requirements_revision: 1,
            criterion_id: "done",
            status: "met",
            reason: "Qrun job output collected after supervised job-manager wakeup.",
            conflicts: [],
            checks: [{ method: "programmatic", status: "met", reason: "Collected out.txt artifact.", evidence_refs: [artId, resultId] }],
          }),
        });
      } else if (!refreshedRevAfterAssess) {
        refreshedRevAfterAssess = true;
        callTool("task_read", {});
      } else if (!proposed) {
        callTool("task_update", {
          action: "propose_completion",
          expected_revision: taskRev,
          completion_outcome: "full",
          completion: [{ criterion_id: "done", status: "met", evidence_refs: [artId, resultId], assessment_ref: assessArtId }],
        });
      } else {
        say(`Completed ${jobId} via supervised job-manager wakeup (${artId}, ${resultId}).`);
      }
      res.end("data: [DONE]\n\n");
    });
  });

  let qrunProc = null;
  let hostProc = null;
  let peer = null;
  try {
    await new Promise(r => model.listen(0, "127.0.0.1", r));
    await writeFile(join(agentDir, "models.json"), JSON.stringify({
      providers: {
        fixture: {
          baseUrl: `http://127.0.0.1:${model.address().port}/v1`,
          apiKey: "fixture-only",
          api: "openai-completions",
          models: [{ id: "fixture", name: "Fixture", reasoning: false, input: ["text"],
            cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 }, contextWindow: 200000, maxTokens: 4096 }],
        },
      },
    }));

    // Start isolated Qrun daemon
    const daemonCode = `
import importlib.util, subprocess, sys
from pathlib import Path
qrun_py = Path(${JSON.stringify(qrunPy)})
spec = importlib.util.spec_from_file_location("qrun_mod", qrun_py)
qrun = importlib.util.module_from_spec(spec); spec.loader.exec_module(qrun)
class LocalRuntime:
    def __init__(self, r): self.r = r; self.p = {}
    def probe(self): pass
    def start(self, job): self.p[job["id"]] = subprocess.Popen([sys.executable, "-B", str(qrun_py), "--state-dir", str(self.r), "_run", job["id"]], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    def inspect(self, job):
        proc = self.p.get(job["id"])
        if proc is None: return {"state": "missing"}
        c = proc.poll()
        return {"state": "running"} if c is None else {"state": "finished", "result": "success" if c == 0 else "exit-code", "exit_code": c}
    def stop(self, job):
        proc = self.p.get(job["id"])
        if proc and proc.poll() is None: proc.terminate(); proc.wait(timeout=5)
    def cleanup(self, job): self.stop(job); self.p.pop(job["id"], None); return True
orig = qrun.Queue
class Q(orig):
    def close(self):
        try:
            for j in self.rows(): self.runtime.cleanup(j)
        finally: super().close()
qrun.initialize(Path(${JSON.stringify(qrunPool)}), 2, 2048, [${JSON.stringify(workspaceRoot)}])
qrun.Systemd = LocalRuntime; qrun.Queue = Q; qrun.serve(Path(${JSON.stringify(qrunPool)}))
`;
    qrunProc = spawn(py, ["-B", "-c", daemonCode], {
      env: { ...process.env, XDG_RUNTIME_DIR: qrunSockDir, PYTHONDONTWRITEBYTECODE: "1" },
      stdio: ["ignore", "pipe", "pipe"],
    });
    await delay(400);

    const jobConfig = join(root, "jobs.toml");
    const handler = [py, "-B", qrunPy, "--state-dir", qrunPool, "handler"];
    await writeFile(jobConfig, [
      "[execution]",
      "schema_version = 2",
      'default_platform = "local"',
      "[execution.platforms.local]",
      'transport = "local"',
      'default_scheduler = "main"',
      `storage.work_root = ${JSON.stringify(workspaceRoot)}`,
      'storage.file_mode = "shared"',
      'schedulers.main.executor = "qrun"',
      `schedulers.main.handler = ${JSON.stringify(handler)}`,
      `schedulers.main.handler_environment = { XDG_RUNTIME_DIR = ${JSON.stringify(qrunSockDir)} }`,
      "submission = { resources = { cpus = 1, memory_mb = 512 } }",
      "",
    ].join("\n"));

    const piPin = JSON.parse(await readFile(join(repoRoot, "packaging/coragent_packaging/pi/source.json"), "utf8"));
    const pinnedPiLink = join(root, piPin.commit);
    await symlink(pinnedPiSource(), pinnedPiLink);
    const credFile = join(root, "credentials.json");
    await writeFile(credFile, JSON.stringify({ models: {}, secrets: {} }), { mode: 0o600 });

    // Spawn real apps/agent/main.mjs WITH job-manager supervision ENABLED!
    const serverId = "jm-wake-host";
    const hostSocket = join(socketRoot, `${serverId}.sock`);
    const hostEnv = {
      ...process.env,
      CORAGENT_INSTALL_ROOT: root,
      CORAGENT_CREDENTIALS_FILE: credFile,
      PI_CODING_AGENT_DIR: agentDir,
      PI_AGENT_DIR: agentDir,
      CORAGENT_PYTHON: py,
      CORAGENT_PI_RUNTIME_ROOT: pinnedPiLink,
      CORAGENT_SESSION_ROOT: sessionRoot,
      CORAGENT_JOB_CONFIG: jobConfig,
      CORAGENT_JOB_POLL_INTERVAL_MS: "250",
      PYTHONDONTWRITEBYTECODE: "1",
    };
    delete hostEnv.CORAGENT_JOB_TRACKING_DISABLED;

    hostProc = spawn(process.execPath, [
      join(repoRoot, "apps/agent/main.mjs"),
      "server",
      "--workspace", workspaceRoot,
      "--directory", socketRoot,
      "--server-id", serverId,
      "--state-root", stateRoot,
      "--provider", "fixture",
      "--model", "fixture",
    ], { cwd: repoRoot, env: hostEnv, stdio: ["ignore", "pipe", "pipe"] });
    let hostStderr = "";
    hostProc.stderr.on("data", chunk => { hostStderr += chunk.toString(); });

    const readyDeadline = Date.now() + 20_000;
    while (Date.now() < readyDeadline) {
      if (hostProc.exitCode !== null) throw new Error(`Host exited early (${hostProc.exitCode}): ${hostStderr}`);
      try {
        peer = await connectHost({ socketPath: hostSocket });
        await peer.request("workspace/list", {});
        break;
      } catch {
        peer?.close();
        peer = null;
        await delay(150);
      }
    }
    assert.ok(peer, `Host did not become ready: ${hostStderr}`);

    const client = createDelegationClient((method, params) => peer.request(method, params));
    const identity = { workspace_id: "jm-wake-ws", request_id: "wake-1" };
    const submitted = await client.execute("submit", { ...identity, text: "Run wakeup check job" });
    assert.equal(submitted.input.accepted, true);

    const deadline = Date.now() + 45_000;
    let finalTask = null;
    while (Date.now() < deadline) {
      const st = await client.execute("status", identity);
      const t0 = (st.tasks?.tasks || st.tasks?.items || [])[0];
      if (t0?.state === "completed" && st.input?.state === "completed") {
        finalTask = t0;
        break;
      }
      await delay(250);
    }
    assert.ok(finalTask, `last tool result: ${lastToolResult}\nTask was not woken to completed by supervised job-manager (step=${step}, taskId=${taskId}, bound=${bound}, nodeId=${nodeId}, jobId=${jobId}, waited=${waited}, saidWait=${saidWait}, artId=${artId}, resultId=${resultId}, assessArtId=${assessArtId}, proposed=${proposed}): ${hostStderr}`);
    assert.equal(finalTask.state, "completed");
    assert.equal(wokeByMonitor, true);

    let jmHealth = null;
    const healthDeadline = Date.now() + 10_000;
    while (Date.now() < healthDeadline) {
      jmHealth = JSON.parse(await readFile(join(stateRoot, "job-manager-health.json"), "utf8"));
      if (jmHealth.last_successful_delivery && jmHealth.last_error === null) break;
      await delay(150);
    }
    assert.ok(jmHealth.last_successful_delivery, "Expected supervised job-manager to record successful wake delivery");
    assert.equal(jmHealth.last_error, null);
  } finally {
    peer?.close();
    if (hostProc && hostProc.exitCode === null) {
      hostProc.kill("SIGTERM");
      await Promise.race([new Promise(r => hostProc.once("exit", r)), delay(5000)]);
      if (hostProc.exitCode === null) hostProc.kill("SIGKILL");
    }
    if (qrunProc && qrunProc.exitCode === null) {
      qrunProc.kill("SIGTERM");
      await Promise.race([new Promise(r => qrunProc.once("exit", r)), delay(5000)]);
      if (qrunProc.exitCode === null) qrunProc.kill("SIGKILL");
    }
    model.close();
    await rm(root, { recursive: true, force: true });
    await rm(socketRoot, { recursive: true, force: true });
  }
});
