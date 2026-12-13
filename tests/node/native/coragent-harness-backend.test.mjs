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

test("catalog recovery opens idle sessions without clients, bounds startup, and reports failed sessions", async () => {
  const { recoverSessionCatalog } = await import("../../../apps/agent/runtime/backend.mjs");
  const sessions = Array.from({ length: 11 }, (_, index) => ({ workspaceId: "workspace-a", id: `session-${index}` }));
  let concurrent = 0, peak = 0;
  const visited = [];
  const result = await recoverSessionCatalog({ sessions, workspaceCatalog: workspaceCatalog("workspace-a"),
    isClosed: () => false, openSession: async summary => {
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
  assert.deepEqual(result, { state: "degraded", recovered: 10, failures: [{ workspace_id: "workspace-a", session_id: "session-2", code: "session_unavailable", message: "Fixture session unavailable" }] });
});

test("catalog recovery stops opening workers during backend shutdown", async () => {
  const { recoverSessionCatalog } = await import("../../../apps/agent/runtime/backend.mjs");
  let closed = false;
  const sessions = Array.from({ length: 20 }, (_, index) => ({ workspaceId: "workspace-a", id: `session-${index}` }));
  const opened = [];
  const result = await recoverSessionCatalog({ sessions, workspaceCatalog: workspaceCatalog("workspace-a"),
    isClosed: () => closed, openSession: async summary => {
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
    isClosed: () => false, openSession: async summary => {
      if (summary.workspaceId === "old-research") throw new Error("Old session protocol must not be read");
      opened.push(summary.id);
    } });
  assert.deepEqual(opened, ["current-session"]);
  assert.deepEqual(result, { state: "ready", recovered: 1, failures: [] });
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
  assert.deepEqual(result, { state: "ready", recovered: 0, failures: [] });
});

test("idle SessionWorker hibernates cleanly, overviewBatch reads cached summary without waking, and readSession wakes on demand", async t => {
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

    // On-demand access wakes the SessionWorker transparently.
    const woken = await backend.readSession("ws_alpha", sessionId);
    assert.equal(woken.session.online, true);
    const afterBatch = await backend.overviewBatch({ workspaceIds: ["ws_alpha"] });
    assert.equal(afterBatch.workers.online, 1);
    assert.equal(afterBatch.workers.hibernated, 0);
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
