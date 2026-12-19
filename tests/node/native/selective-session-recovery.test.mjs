import assert from "node:assert/strict";
import test from "node:test";
import { createServer } from "node:http";
import { mkdtemp, mkdir, rm, readFile, writeFile } from "node:fs/promises";
import { join } from "node:path";
import { DatabaseSync } from "node:sqlite";
import { Harness, createRegistry, LiveDoc, InboxDoc } from "@earendil-works/pi-durable";
import { openNodeSqliteStorage } from "@earendil-works/pi-durable/storage/sqlite/node";
import { createModels, fauxProvider, fauxAssistantMessage } from "@earendil-works/pi-ai";
import { TODO_CONTEXT as context } from "@earendil-works/chord/context";
import { TEST_ROOT, pinnedPiSource } from "./test-environment.mjs";
import { loadPi } from "../../../apps/agent/runtime/source.mjs";
import { createSessionCatalog } from "../../../apps/agent/runtime/session-catalog.mjs";
import { createInputAdmission } from "../../../apps/agent/runtime/admission/input.mjs";
import { createTaskController, UserTask, UserTasks } from "../../../apps/agent/tasks/controller.mjs";
import { createCoRAgentHarnessBackend } from "../../../apps/agent/runtime/backend.mjs";
import { create_workspace_initializer } from "../../../apps/agent/host/workspace.mjs";

test("startup opens only unfinished work in a durable fleet and settles interrupted cancellation and initial failure", { timeout: 60_000 }, async t => {
  const root = await mkdtemp(join(TEST_ROOT, "selective-startup-"));
  const agentDir = join(root, "agent"), workspaceRoot = join(root, "workspaces"), cwd = join(workspaceRoot, "fleet");
  await mkdir(agentDir);
  const saved = { ...process.env };
  let backend, requests = 0;
  const server = createServer(async (req, res) => {
    for await (const _part of req) { /* Drain the deterministic local request. */ }
    requests++;
    res.writeHead(200, { "content-type": "text/event-stream" });
    for (const [delta, finish_reason] of [[{ role: "assistant", content: "Recovered the initial response." }, null], [{}, "stop"]]) {
      res.write(`data: ${JSON.stringify({ id: "recovery", object: "chat.completion.chunk", created: 1,
        model: "fixture", choices: [{ index: 0, delta, finish_reason }] })}\n\n`);
    }
    res.end("data: [DONE]\n\n");
  });
  t.after(async () => {
    await backend?.close();
    server.closeAllConnections(); await new Promise(resolve => server.close(resolve));
    for (const key of Object.keys(process.env)) if (!(key in saved)) delete process.env[key];
    Object.assign(process.env, saved);
    await rm(root, { recursive: true, force: true });
  });
  await new Promise(resolve => server.listen(0, "127.0.0.1", resolve));
  Object.assign(process.env, { PI_CODING_AGENT_DIR: agentDir, PI_AGENT_DIR: agentDir,
    CORAGENT_TASK_RECOVERY_BASE_DELAY_MS: "10", CORAGENT_TASK_RECOVERY_MAX_DELAY_MS: "10" });
  await writeFile(join(agentDir, "models.json"), JSON.stringify({ providers: { fixture: {
    baseUrl: `http://127.0.0.1:${server.address().port}/v1`, apiKey: "fixture-only", api: "openai-completions",
    models: [{ id: "fixture", name: "Fixture", reasoning: false, input: ["text"],
      cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 }, contextWindow: 200000, maxTokens: 4096 }],
  } } }));
  await writeFile(join(agentDir, "settings.json"), JSON.stringify({ retry: { enabled: false } }));
  const initializer = create_workspace_initializer();
  await initializer.initialize_workspace({ workspace_root: cwd, workspace_id: "fleet" });
  await initializer.admit_workspace(cwd);
  const options = { sourceRoot: pinnedPiSource(), packageRoot: process.cwd(), workspaceRoot,
    serverDirectory: join(root, "server"), sessionDir: join(root, "sessions"), stateRoot: join(root, "state"), idleHibernateMs: 0 };
  const catalog = createSessionCatalog(options.sessionDir);
  const { admitSubmission } = await loadPi("submissions", pinnedPiSource());
  const sleeping = new Map();
  // Create the recoverable sessions through the Worker so their immutable
  // plugin/capability bindings match an ordinary production session.
  backend = await createCoRAgentHarnessBackend(options);
  for (const session_id of ["cancellation", "initial-failure"]) await backend.createSession({ workspace_id: "fleet", session_id });
  await backend.close();
  const scenarios = [...Array.from({ length: 32 }, (_, i) => `idle-${i}`), "completed", "partial", "paused", "blocked", "attention",
    "cancellation", "initial-failure"];
  for (const scenario of scenarios) {
    const summary = await catalog.read("fleet", scenario) ?? await catalog.create({ workspaceId: "fleet", sessionId: scenario, cwd });
    const path = join(summary.path, "session.sqlite");
    const faux = fauxProvider(), models = createModels(); models.setProvider(faux.provider);
    const harness = await Harness.open(await openNodeSqliteStorage(path), { models, registry: createRegistry(), settings: { retry: { enabled: false } } }, context);
    let controller;
    try {
      const conversation = await harness.root(context, { agent: { cwd, model: { provider: "faux", modelId: "faux-1" } } });
      await conversation.configure({ model: { provider: "faux", modelId: "faux-1" } }, context);
      const admission = createInputAdmission({ harness, conversation, LiveDoc, InboxDoc, admitSubmission });
      const kernel = { execute_command: async command => {
        if (command === "research_allocate_task") return { identifier: "task_1" };
        if (command === "job_list") return { jobs: [], next_cursor: null };
        throw new Error("Unexpected seed command");
      } };
      controller = createTaskController({ harness, conversation, admission, LiveDoc, InboxDoc, kernel, queryKernel: kernel,
        workspaceId: "fleet", sessionId: scenario, context });
      if (!scenario.startsWith("idle-") && scenario !== "initial-failure") {
        faux.setResponses([fauxAssistantMessage("The response has been durably delivered.")]);
        const source = await admission.submitUser({ requestId: "seed", content: "Retain the fixture result." }, context);
        await conversation.waitForIdle(context);
        const task = await controller.begin({ title: "Startup fixture", objective: "Retain the fixture result.",
          source_submission_ids: [String(source.id)], criteria: [{ id: "result", description: "Report the result." }] }, "begin", context);
        await conversation.commit(async tx => {
          const value = await tx.doc(UserTask, conversation.id, task.user_task_id, null);
          value.state = { cancellation: "cancelled", attention: "active" }[scenario] || scenario;
          if (scenario === "attention") value.execution_recovery = { state: "attention_required", reason: "runtime_transport" };
          if (scenario === "cancellation") {
            value.cancel_jobs = { discovery_pending: true, pending: [], uncertain: [], acknowledged: [], receipts: {}, errors: {} };
            (await tx.doc(UserTasks, conversation.id)).cancellation_tasks.push(task.user_task_id);
          }
        }, context);
      } else if (scenario === "initial-failure") {
        await conversation.commit(async tx => {
          const failed = await tx.createSubmission({ conversationId: conversation.id, type: "input", status: "unanswered",
            requestId: "failed-initial", reason: "model_error", detail: "503 service unavailable" });
          const index = await tx.doc(UserTasks, conversation.id);
          index.latest_user_submission_id = String(failed.id);
          assert.equal(index.initial_recovery, undefined);
        }, context);
      }
      await conversation.configure({ model: { provider: "fixture", modelId: "fixture" } }, context);
    } finally { await controller?.close(); await harness.close(context); }
    if (!["cancellation", "initial-failure"].includes(scenario)) sleeping.set(path, await readFile(path));
  }
  // Measure only this fixture's Host process tree. Evidence stays in the runner's private root.
  async function treeRss(pid = process.pid) {
    try {
      const status = await readFile(`/proc/${pid}/status`, "utf8");
      const children = (await readFile(`/proc/${pid}/task/${pid}/children`, "utf8")).trim().split(/\s+/).filter(Boolean);
      return Number(status.match(/^VmRSS:\s+(\d+)/m)?.[1] || 0) + (await Promise.all(children.map(treeRss))).reduce((a, b) => a + b, 0);
    } catch { return 0; }
  }
  const baselineRss = await treeRss(), started = performance.now();
  backend = await createCoRAgentHarnessBackend(options);
  const sessions = await backend.listSessions("fleet");
  const elapsed = performance.now() - started;
  const coldReadStarted = performance.now();
  const coldRead = await backend.overviewBatch();
  const coldReadMs = performance.now() - coldReadStarted;
  const warmReadStarted = performance.now();
  const warmRead = await backend.overviewBatch();
  const warmReadMs = performance.now() - warmReadStarted;
  for (let poll = 0; poll < 10; poll++) await backend.overviewBatch();
  assert.equal(coldRead.workers.online, 2);
  assert.equal(warmRead.workers.online, 2);
  assert.deepEqual(sessions.filter(row => row.online).map(row => row.session_id).sort(), ["cancellation", "initial-failure"]);
  const health = await backend.monitor("monitor/health", { workspace_id: "fleet", session_id: "completed" });
  assert.equal(health.recovery.state, "ready");
  assert.equal(health.recovery.scanned, 39);
  assert.equal(health.recovery.skipped, 37);
  assert.equal(health.recovery.recovered, 2);
  assert.equal(health.workers.hibernated, 37);
  for (const [path, before] of sleeping) assert.deepEqual(await readFile(path), before, "skipped history must not be opened for writes");
  const startupRss = await treeRss();
  for (let i = 0; i < 100 && requests < 1; i++) await new Promise(resolve => setTimeout(resolve, 50));
  assert.equal(requests, 1, "only the failed initial response needs a new generation");
  for (let i = 0; i < 100; i++) {
    if (await backend.hibernateIdleWorkers({ force: true }) === 2) break;
    if ((await backend.overviewBatch()).workers.online === 0) break;
    await new Promise(resolve => setTimeout(resolve, 50));
  }
  assert.equal((await backend.overviewBatch()).workers.online, 0, "recovered cancellation and retry records must settle");
  await writeFile(join(TEST_ROOT, "selective-startup-measurements.json"), JSON.stringify({ sessions: sessions.length, recovered: 2,
    startup_ms: elapsed, cold_read_ms: coldReadMs, warm_read_ms: warmReadMs, idle_poll_count: 10,
    baseline_rss_kib: baselineRss, startup_rss_kib: startupRss, settled_rss_kib: await treeRss() }));
  await backend.close(); backend = await createCoRAgentHarnessBackend(options);
  assert.ok((await backend.listSessions("fleet")).every(row => !row.online));
  assert.equal(requests, 1, "settled retries and final responses must not replay on the next restart");
  await backend.close();
  const missing = join(options.sessionDir, "fleet", "idle-0", "session.sqlite");
  const unsupported = join(options.sessionDir, "fleet", "idle-1", "session.sqlite");
  await rm(missing);
  const db = new DatabaseSync(unsupported);
  try { db.exec("DELETE FROM durable_schema WHERE version = 2"); } finally { db.close(); }
  const before = await readFile(unsupported);
  backend = await createCoRAgentHarnessBackend(options);
  assert.ok((await backend.listSessions("fleet")).every(row => !row.online));
  const degraded = (await backend.monitor("monitor/health", { workspace_id: "fleet", session_id: "completed" })).recovery;
  assert.equal(degraded.state, "degraded");
  assert.equal(degraded.skipped, 37);
  assert.equal(degraded.recovered, 0);
  assert.deepEqual(degraded.failures.map(row => row.code).sort(), ["session_schema_unsupported", "session_storage_missing"]);
  await assert.rejects(readFile(missing), { code: "ENOENT" });
  assert.deepEqual(await readFile(unsupported), before, "failed inspection must not migrate storage");
});
