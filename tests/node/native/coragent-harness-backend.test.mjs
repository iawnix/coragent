import assert from "node:assert/strict";
import test from "node:test";

import { failureSummary, normalizeOperationFailure } from "../../../apps/agent/runtime/backend.mjs";

const workspaceCatalog = (...ids) => ({ list: async () => ids.map(workspace_id => ({ workspace_id })) });

test("normalizes auth_unavailable failures with an HTTP status and operation id", () => {
  const detail = "503 auth_unavailable: no auth available providers=codex, model=gpt-5.6-sol\nlast upstream error: server_error: Our servers are currently overloaded";
  assert.deepEqual(
    normalizeOperationFailure({
      operationId: "run-1",
      status: "failed",
      error: { code: "auth_unavailable", message: detail },
    }),
    {
      code: "auth_unavailable",
      summary: "模型服务认证不可用",
      detail,
      statusCode: 503,
      retryable: false,
      operationId: "run-1",
    },
  );
});

test("maps server and upstream failures to stable summaries", () => {
  assert.equal(failureSummary("server_error"), "模型服务发生服务器错误");
  assert.equal(failureSummary("upstream_server_error"), "模型服务发生服务器错误");
  assert.equal(failureSummary("unknown_error", 503), "模型服务暂时不可用");
});

test("preserves provider failure fields when the result is already terminal", () => {
  const failure = normalizeOperationFailure({
    operationId: "run-2",
    status: "failed",
    retryable: true,
    error: {
      code: "server_error",
      message: "upstream unavailable",
      statusCode: 503,
      retryable: false,
    },
  });
  assert.deepEqual(failure, {
    code: "server_error",
    summary: "模型服务发生服务器错误",
    detail: "upstream unavailable",
    statusCode: 503,
    retryable: true,
    operationId: "run-2",
  });
});

test("input status is a projection of Pi submission, including durable failure", async () => {
  const { submissionReceipt } = await import("../../../apps/agent/runtime/backend.mjs");
  const record = { id: 4, type: "input", status: "unanswered", reason: "faulted", detail: "worker failed" };
  const receipt = submissionReceipt(record, "business-input");
  assert.equal(receipt.accepted, true);
  assert.equal(receipt.state, "failed");
  assert.equal(receipt.operation_id, "4");
  assert.equal(receipt.submission, record);
  assert.deepEqual(receipt.error, { code: "faulted", message: "worker failed" });
  assert.equal(submissionReceipt(null, "unknown").state, "not_found");
});

test("catalog recovery selects durable work, bounds startup, and reports failed sessions", async () => {
  const { recoverSessionCatalog } = await import("../../../apps/agent/runtime/backend.mjs");
  const sessions = Array.from({ length: 11 }, (_, index) => ({ workspaceId: "workspace-a", id: `session-${index}` }));
  let concurrent = 0, peak = 0;
  const visited = [];
  const result = await recoverSessionCatalog({ sessions, workspaceCatalog: workspaceCatalog("workspace-a"),
    isClosed: () => false, readWork: async () => ["execution"], openSession: async summary => {
    concurrent++;
    peak = Math.max(peak, concurrent);
    visited.push(summary.id);
    await new Promise(resolve => setImmediate(resolve));
    concurrent--;
    if (summary.id === "session-2") throw Object.assign(new Error("Fixture session unavailable"), { code: "session_unavailable" });
  } });
  assert.equal(peak, 4);
  assert.equal(visited.length, 11);
  assert.equal(new Set(visited).size, 11);
  assert.deepEqual(result, { state: "degraded", scanned: 11, skipped: 0, recovered: 10, failures: [{ workspace_id: "workspace-a", session_id: "session-2", code: "session_unavailable", message: "Fixture session unavailable" }] });
});

test("catalog recovery stops opening workers during backend shutdown", async () => {
  const { recoverSessionCatalog } = await import("../../../apps/agent/runtime/backend.mjs");
  let closed = false;
  const sessions = Array.from({ length: 20 }, (_, index) => ({ workspaceId: "workspace-a", id: `session-${index}` }));
  const opened = [];
  const result = await recoverSessionCatalog({ sessions, workspaceCatalog: workspaceCatalog("workspace-a"),
    isClosed: () => closed, readWork: async () => ["execution"], openSession: async summary => {
    opened.push(summary.id);
    closed = true;
  } });
  assert.equal(opened.length, 1);
  assert.equal(result.state, "stopped");
});

test("changing the active workspace catalog retains old sessions without reopening their workers", async () => {
  const { recoverSessionCatalog } = await import("../../../apps/agent/runtime/backend.mjs");
  const sessions = Object.freeze([
    Object.freeze({ workspaceId: "old-research", id: "old-protocol-session" }),
    Object.freeze({ workspaceId: "recovered-research", id: "current-session" }),
  ]);
  const opened = [];
  const result = await recoverSessionCatalog({ sessions, workspaceCatalog: workspaceCatalog("recovered-research"),
    isClosed: () => false, readWork: async () => ["execution"], openSession: async summary => {
      if (summary.workspaceId === "old-research") throw new Error("Old session protocol must not be read");
      opened.push(summary.id);
    } });
  assert.deepEqual(opened, ["current-session"]);
  assert.deepEqual(result, { state: "ready", scanned: 1, skipped: 0, recovered: 1, failures: [] });
  assert.equal(sessions.length, 2);
  assert.equal(sessions[0].id, "old-protocol-session");
});

test("an empty active workspace catalog does not recover archived sessions", async () => {
  const { recoverSessionCatalog } = await import("../../../apps/agent/runtime/backend.mjs");
  const result = await recoverSessionCatalog({
    sessions: [{ workspaceId: "old-research", id: "old-session" }],
    workspaceCatalog: workspaceCatalog(), isClosed: () => false,
    openSession: async () => assert.fail("No active workspace owns this session"),
  });
  assert.deepEqual(result, { state: "ready", scanned: 0, skipped: 0, recovered: 0, failures: [] });
});

test("startup skips idle history, isolates inspection errors, and stops after a pending read", async () => {
  const { recoverSessionCatalog } = await import("../../../apps/agent/runtime/backend.mjs");
  const sessions = Array.from({ length: 100 }, (_, i) => ({ workspaceId: "workspace-a", id: String(i) }));
  const opened = [];
  const result = await recoverSessionCatalog({ sessions, workspaceCatalog: workspaceCatalog("workspace-a"),
    isClosed: () => false,
    readWork: async summary => {
      if (summary.id === "7") throw Object.assign(new Error("Unreadable store"), { code: "session_schema_unsupported" });
      return ["3", "8"].includes(summary.id) ? ["cancellation"] : [];
    }, openSession: async summary => { opened.push(summary.id); } });
  assert.deepEqual(opened.sort(), ["3", "8"]);
  assert.equal(result.scanned, 100);
  assert.equal(result.skipped, 97);
  assert.equal(result.recovered, 2);
  assert.equal(result.state, "degraded");
  assert.equal(result.failures[0].session_id, "7");
  let closed = false;
  const stopped = await recoverSessionCatalog({ sessions, workspaceCatalog: workspaceCatalog("workspace-a"),
    isClosed: () => closed, readWork: async () => { closed = true; return ["execution"]; },
    openSession: async () => assert.fail("Shutdown during inspection must not start a Worker") });
  assert.equal(stopped.state, "stopped");
  assert.equal(stopped.recovered, 0);
});

test("idle SessionWorker hibernates, queries stay offline, and explicit resume wakes on demand", async t => {
  const { mkdtemp, mkdir, rm } = await import("node:fs/promises");
  const { join } = await import("node:path");
  const { TEST_ROOT, pinnedPiSource } = await import("./test-environment.mjs");
  const { create_workspace_initializer } = await import("../../../apps/agent/host/workspace.mjs");
  const { createCoRAgentHarnessBackend } = await import("../../../apps/agent/runtime/backend.mjs");

  const root = await mkdtemp(join(TEST_ROOT, "hibernate-"));
  t.after(() => rm(root, { recursive: true, force: true }));
  const workspaceRoot = join(root, "workspaces");
  const workspaceDir = join(workspaceRoot, "ws_alpha");
  const serverDir = join(root, "server");
  const sessionDir = join(root, "sessions");
  const stateRoot = join(root, "state");
  await mkdir(serverDir, { recursive: true, mode: 0o700 });
  await mkdir(sessionDir, { recursive: true, mode: 0o700 });
  await mkdir(stateRoot, { recursive: true, mode: 0o700 });
  const init = create_workspace_initializer();
  await init.initialize_workspace({ workspace_root: workspaceDir, workspace_id: "ws_alpha", workspace_mode: "research" });
  await init.admit_workspace(workspaceDir);

  const backend = await createCoRAgentHarnessBackend({
    sourceRoot: pinnedPiSource(),
    packageRoot: process.cwd(),
    workspaceRoot,
    serverDirectory: serverDir,
    sessionDir,
    stateRoot,
    idleHibernateMs: 60_000,
  });
  try {
    const created = await backend.createSession({ workspace_id: "ws_alpha" });
    const sessionId = created.session.session_id;
    assert.equal(created.session.online, true);

    // Force an idle sweep; empty session with no subscribers hibernates cleanly.
    const count = await backend.hibernateIdleWorkers({ force: true });
    assert.equal(count, 1);

    // overviewBatch serves the cached overview WITHOUT waking the hibernated worker.
    const batch = await backend.overviewBatch();
    assert.equal(batch.workers.online, 0);
    assert.equal(batch.workers.hibernated, 1);
    assert.equal(batch.workspaces.length, 1);
    assert.equal(batch.workspaces[0].sessions[0].session_id, sessionId);
    assert.equal(batch.workspaces[0].sessions[0].online, false);
    assert.equal(batch.workspaces[0].sessions[0].hibernated, true);
    assert.equal(batch.workspaces[0].sessions[0].overview.workspace_id, "ws_alpha");
    assert.equal(batch.model_gate.in_flight, 0);

    const sleeping = await backend.readSession("ws_alpha", sessionId);
    assert.equal(sleeping.session.online, false);
    assert.equal(sleeping.snapshot.online, false);
    const scope = { workspace_id: "ws_alpha", session_id: sessionId };
    for (let i = 0; i < 10; i++) {
      assert.equal((await backend.inputStatus({ ...scope, client_message_id: "unknown" })).state, "not_found");
      assert.equal((await backend.monitor("monitor/overview", scope)).workspace_id, "ws_alpha");
      assert.deepEqual((await backend.query({ ...scope, query: "messages" })).messages, []);
      assert.equal((await backend.overviewBatch()).workers.online, 0);
    }
    assert.equal((await backend.monitor("monitor/health", scope)).task_controller.state, "hibernated");
    // Only the explicit command starts execution again.
    const woken = await backend.resumeSession(scope);
    assert.equal(woken.session.online, true);
    const afterBatch = await backend.overviewBatch({ workspaceIds: ["ws_alpha"] });
    assert.equal(afterBatch.workers.online, 1);
    assert.equal(afterBatch.workers.hibernated, 0);

    // Polling an online session must not renew its execution idle lease.
    t.mock.timers.enable({ apis: ["Date"], now: Date.now() });
    for (let i = 0; i < 3; i++) {
      t.mock.timers.tick(25_000);
      await backend.monitor("monitor/overview", scope);
      await backend.monitor("monitor/tasks", scope);
      await backend.inputStatus({ ...scope, client_message_id: "missing" });
      await backend.readSession("ws_alpha", sessionId);
    }
    assert.equal(await backend.hibernateIdleWorkers(), 1);
    assert.equal((await backend.overviewBatch()).workers.online, 0);
    t.mock.timers.reset();

    // One damaged/unsupported store must not hide other fleet members or wake either.
    const healthy = await backend.createSession({ workspace_id: "ws_alpha" });
    await backend.hibernateIdleWorkers({ force: true });
    const { DatabaseSync } = await import("node:sqlite");
    const db = new DatabaseSync(join(sessionDir, "ws_alpha", sessionId, "session.sqlite"));
    try { db.exec("DELETE FROM durable_schema WHERE version = 2"); } finally { db.close(); }
    const partialBatch = await backend.overviewBatch();
    assert.equal(partialBatch.workers.online, 0);
    const rows = partialBatch.workspaces[0].sessions;
    assert.equal(rows.find(row => row.session_id === sessionId).overview, null);
    assert.equal(rows.find(row => row.session_id === sessionId).error.code, "session_schema_unsupported");
    assert.equal(rows.find(row => row.session_id === healthy.session.session_id).overview.workspace_id, "ws_alpha");

    const options = { states: ["none"], limit: 1 };
    const first = await backend.overviewBatch(options);
    assert.ok(first.next_cursor);
    const second = await backend.overviewBatch({ ...options, cursor: first.next_cursor });
    assert.equal(second.next_cursor, null);
    assert.deepEqual([...first.read_failures, ...second.read_failures], [{
      workspace_id: "ws_alpha", session_id: sessionId, error: rows.find(row => row.session_id === sessionId).error,
    }]);
    assert.deepEqual([...first.workspaces, ...second.workspaces].flatMap(ws => ws.sessions.map(row => row.session_id)),
      [healthy.session.session_id]);

    // Shutdown drains in-flight offline queries before closing their shared bridge.
    const query = backend.workspaceCatalog.query.bind(backend.workspaceCatalog);
    let release, reached;
    const barrier = new Promise(resolve => { release = resolve; });
    const entered = new Promise(resolve => { reached = resolve; });
    backend.workspaceCatalog.query = async (...args) => { reached(); await barrier; return query(...args); };
    const reading = backend.monitor("monitor/overview", { workspace_id: "ws_alpha", session_id: healthy.session.session_id });
    await entered;
    let closed = false;
    const closing = backend.close().then(() => { closed = true; });
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(closed, false);
    release();
    await Promise.all([reading, closing]);
    await assert.rejects(backend.readSession("ws_alpha", healthy.session.session_id), { code: "backend_closed" });
  } finally {
    await backend.close();
  }
});

test("maxActiveWorkers evicts idle LRU worker and applies busy backpressure to background wakes when full", async t => {
  const { mkdtemp, mkdir, rm } = await import("node:fs/promises");
  const { join } = await import("node:path");
  const { TEST_ROOT, pinnedPiSource } = await import("./test-environment.mjs");
  const { create_workspace_initializer } = await import("../../../apps/agent/host/workspace.mjs");
  const { createCoRAgentHarnessBackend } = await import("../../../apps/agent/runtime/backend.mjs");

  const root = await mkdtemp(join(TEST_ROOT, "worker-cap-"));
  t.after(() => rm(root, { recursive: true, force: true }));
  const workspaceRoot = join(root, "workspaces");
  const workspaceDir = join(workspaceRoot, "ws_cap");
  const serverDir = join(root, "server");
  const sessionDir = join(root, "sessions");
  const stateRoot = join(root, "state");
  await mkdir(serverDir, { recursive: true, mode: 0o700 });
  await mkdir(sessionDir, { recursive: true, mode: 0o700 });
  await mkdir(stateRoot, { recursive: true, mode: 0o700 });
  const init = create_workspace_initializer();
  await init.initialize_workspace({ workspace_root: workspaceDir, workspace_id: "ws_cap", workspace_mode: "research" });
  await init.admit_workspace(workspaceDir);

  const subscribed = new Set();
  const backend = await createCoRAgentHarnessBackend({
    sourceRoot: pinnedPiSource(),
    packageRoot: process.cwd(),
    workspaceRoot,
    serverDirectory: serverDir,
    sessionDir,
    stateRoot,
    idleHibernateMs: 60_000,
    maxActiveWorkers: 1,
  });
  backend.setSubscriberCheck(key => subscribed.has(key));
  try {
    const first = await backend.createSession({ workspace_id: "ws_cap" });
    const s1 = first.session.session_id;
    // Opening a second session when maxActiveWorkers=1 evicts idle s1 automatically.
    const second = await backend.createSession({ workspace_id: "ws_cap" });
    const s2 = second.session.session_id;
    const batch = await backend.overviewBatch();
    assert.equal(batch.workers.max_active, 1);
    assert.equal(batch.workers.online, 1);
    assert.equal(batch.workers.hibernated, 1);

    // Pin s2 as actively subscribed so it cannot be evicted; a background wake for hibernated s1 gets busy backpressure.
    subscribed.add(`ws_cap/${s2}`);
    const wake = await backend.sendInput({
      workspace_id: "ws_cap",
      session_id: s1,
      client_message_id: "wake-backpressure-1",
      source: "job_manager",
      mode: "next_run",
      event_ids: ["event_1"],
    });
    assert.equal(wake.accepted, false);
    assert.equal(wake.error.code, "busy");
    assert.equal((await backend.overviewBatch()).workers.online, 1);
  } finally {
    await backend.close();
  }
});
