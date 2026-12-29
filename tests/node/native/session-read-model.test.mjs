import assert from "node:assert/strict";
import test from "node:test";
import { mkdtemp, rm, stat, readFile, symlink } from "node:fs/promises";
import { join } from "node:path";
import { DatabaseSync } from "node:sqlite";
import { Harness, createRegistry, LiveDoc, InboxDoc } from "@earendil-works/pi-durable";
import { openNodeSqliteStorage } from "@earendil-works/pi-durable/storage/sqlite/node";
import { createModels, fauxProvider, fauxAssistantMessage } from "@earendil-works/pi-ai";
import { TODO_CONTEXT as context } from "@earendil-works/chord/context";
import { TEST_ROOT, pinnedPiSource } from "./test-environment.mjs";
import { loadPi } from "../../../apps/agent/runtime/source.mjs";
import { createInputAdmission } from "../../../apps/agent/runtime/admission/input.mjs";
import { createTaskController, UserTask, UserTasks } from "../../../apps/agent/tasks/controller.mjs";
import { UserRecoveryAttempt } from "../../../apps/agent/tasks/controller-store.mjs";
import { createMonitorService, RunIndex } from "../../../apps/agent/tasks/service.mjs";
import { createSessionReadModel, projectUsage } from "../../../apps/agent/runtime/read-model.mjs";
import { messagePage } from "../../../apps/agent/runtime/message-page.mjs";

async function fixture(t) {
  const root = await mkdtemp(join(TEST_ROOT, "read-model-"));
  const path = join(root, "session.sqlite");
  const faux = fauxProvider(), models = createModels(); models.setProvider(faux.provider);
  const harness = await Harness.open(await openNodeSqliteStorage(path), { models, registry: createRegistry(), settings: { retry: { enabled: false } } }, context);
  const conversation = await harness.root(context, { agent: { model: { provider: "faux", modelId: "faux-1" } } });
  const { admitSubmission } = await loadPi("submissions", pinnedPiSource());
  const admission = createInputAdmission({ harness, conversation, LiveDoc, InboxDoc, admitSubmission });
  const jobs = [{ job_id: "job_1", state: "running" }];
  const queryKernel = { async execute_command(command) {
    if (command === "job_list") return { jobs: structuredClone(jobs), next_cursor: null };
    if (command === "research_allocate_task") return { identifier: "task_1" };
    if (command === "research_read") return { running_jobs: [], uncollected_jobs: [], research: {} };
    throw new Error("Unexpected command");
  } };
  const controller = createTaskController({ harness, conversation, admission, LiveDoc, InboxDoc,
    kernel: queryKernel, queryKernel, workspaceId: "workspace", sessionId: "session", context });
  const monitor = createMonitorService({ controller, harness, conversation, LiveDoc, queryKernel, workspaceId: "workspace", sessionId: "session" });
  const monitors = [];
  const reader = createSessionReadModel({ sourceRoot: pinnedPiSource(), queryWorkspace: (_id, command, params) => queryKernel.execute_command(command, params),
    jobMonitors: async () => ({ monitors }) });
  const summary = { path: root, workspaceId: "workspace", id: "session" };
  t.after(async () => { reader.clear(); await controller.close(); await harness.close(context); await rm(root, { recursive: true, force: true }); });
  const online = async (method, params = {}) => {
    const response = await monitor.handle({ method, params }, context);
    assert.equal(response.error, null);
    return response.result;
  };
  const begin = async () => {
    faux.setResponses([fauxAssistantMessage("Retained answer")]);
    const source = await admission.submitUser({ requestId: "user-request", content: "Compare the result and explain limitations" }, context);
    await conversation.waitForIdle(context);
    const task = await controller.begin({ title: "Comparison", objective: "Compare the result and explain limitations",
      source_submission_ids: [String(source.id)], criteria: [{ id: "report", description: "Explain limitations" }] }, "begin", context);
    await conversation.commit(async tx => {
      const tasks = await tx.scanTasks({ conversationId: conversation.id }, 100);
      (await tx.doc(RunIndex, conversation.id)).runs.push({ run_id: String(source.id), user_task_id: task.user_task_id, input_ids: [source.id], generation_ids: tasks.items.map(item => item.id) });
    }, context);
    return { task, source };
  };
  return { root, path, harness, conversation, admission, controller, reader, summary, online, begin, jobs, monitors };
}

test("usage projection preserves unknown fields instead of treating them as zero", () => {
  const available = projectUsage({ models: { "fixture/model": { input: 10, output: 2, totalTokens: 12 } } });
  assert.equal(available.available, true);
  assert.deepEqual(available.totals, { input: 10, output: 2, cacheRead: null, cacheWrite: null, reasoning: null, totalTokens: 12 });
  assert.equal(projectUsage(null).available, false);
  assert.equal(projectUsage({ models: { broken: "not-an-object" } }).reason, "usage_corrupt");
});

test("real Pi WAL task, run, submission and research projections agree without opening a Worker", async t => {
  const f = await fixture(t);
  const { task } = await f.begin();
  assert.ok((await stat(f.path + "-wal")).size > 0);
  assert.deepEqual(await f.reader.submission(f.summary, "user-request"), await f.admission.status("user-request", context));
  assert.equal(await f.reader.submission(f.summary, "missing"), null);
  for (const [method, params] of [
    ["monitor/tasks", { limit: 1 }], ["monitor/task/read", { user_task_id: task.user_task_id }],
    ["monitor/jobs", {}], ["monitor/job/read", { job_id: "job_1" }], ["monitor/runs", { limit: 1 }],
  ]) assert.deepEqual(await f.reader.monitor(f.summary, method, params), await f.online(method, params));
  const runs = await f.online("monitor/runs");
  let cursor;
  do {
    const params = { run_id: runs.items[0].run_id, limit: 1, ...(cursor ? { cursor } : {}) };
    const expected = await f.online("monitor/run/read", params);
    assert.deepEqual(await f.reader.monitor(f.summary, "monitor/run/read", params), expected);
    cursor = expected.next_cursor;
  } while (cursor);
  for (const state of ["active", "waiting", "paused", "blocked", "completing", "completed", "partial", "cancelled"]) {
    await f.conversation.commit(async tx => {
      const value = await tx.doc(UserTask, f.conversation.id, task.user_task_id, null);
      value.state = state;
    }, context);
    const expected = await f.online("monitor/overview");
    const actual = await f.reader.monitor(f.summary, "monitor/overview");
    assert.deepEqual({ ...actual, continuation: null, updated_at: null }, { ...expected, continuation: null, updated_at: null });
    assert.equal(actual.continuation.state, { active: "hibernated", waiting: "waiting", paused: "paused", blocked: "blocked", completing: "hibernated", completed: "idle", partial: "idle", cancelled: "idle" }[state]);
  }
  await f.conversation.commit(async tx => {
    const value = await tx.doc(UserTask, f.conversation.id, task.user_task_id, null);
    value.state = "active"; value.execution_recovery = { state: "attention_required", phase: "research" };
  }, context);
  assert.equal((await f.reader.monitor(f.summary, "monitor/overview")).continuation.state, "attention_required");
  // Job facts change independently of the session DB and are never cached with it.
  f.jobs[0].state = "succeeded";
  assert.equal((await f.reader.monitor(f.summary, "monitor/overview")).jobs.counts.running, 0);
});

test("active transcript, compaction head and chunk cursors match Pi view before and after close", async t => {
  const f = await fixture(t);
  const append = entry => f.conversation.commit(tx => tx.appendEntry(f.conversation.id, entry), context);
  await append({ kind: "pi.assistant", model: [fauxAssistantMessage("Old answer")] });
  const retained = await append({ kind: "pi.assistant", model: [fauxAssistantMessage("新答案".repeat(200000))] });
  await append({ kind: "pi.compaction", head: retained.id, model: [{ role: "user", content: "Summary", timestamp: 0 }] });
  await append({ kind: "pi.assistant", model: [fauxAssistantMessage("Final answer")] });
  const viewState = await f.conversation.viewState(context);
  const view = structuredClone(viewState.value);
  await viewState.dispose(context);
  assert.deepEqual((await f.reader.view(f.summary)).view, view);
  let cursor;
  do {
    const args = { limit: 1, ...(cursor ? { cursor } : {}) };
    const expected = messagePage(view.entries, args, JSON.stringify(["workspace", "session"]));
    assert.deepEqual(await f.reader.messages(f.summary, args), expected);
    cursor = expected.next_cursor;
  } while (cursor);
  await f.harness.close(context);
  const before = await readFile(f.path);
  assert.deepEqual((await f.reader.view(f.summary)).view, view);
  assert.deepEqual(await readFile(f.path), before);
});

test("document delta decoding follows Pi and invalidates after WAL checkpoint", async t => {
  const f = await fixture(t);
  const { task } = await f.begin();
  for (let i = 0; i < 4; i++) {
    await f.conversation.commit(async tx => {
      const value = await tx.doc(UserTask, f.conversation.id, task.user_task_id, null);
      value.objective = "Stable context ".repeat(2000);
      value.title = `Revision ${i}`;
    }, context);
    assert.deepEqual(await f.reader.monitor(f.summary, "monitor/tasks"), await f.online("monitor/tasks"));
  }
  const db = new DatabaseSync(f.path);
  try {
    assert.ok(db.prepare("SELECT COUNT(*) AS n FROM document_revisions WHERE kind = 'delta'").get().n > 0);
    db.exec("PRAGMA wal_checkpoint(TRUNCATE)");
  } finally { db.close(); }
  await f.conversation.commit(async tx => { (await tx.doc(UserTask, f.conversation.id, task.user_task_id, null)).title = "After checkpoint"; }, context);
  assert.equal((await f.reader.monitor(f.summary, "monitor/tasks")).items[0].title, "After checkpoint");
});

test("read model rejects missing, incompatible and symlink storage without creating or migrating databases", async t => {
  const f = await fixture(t);
  await assert.rejects(f.reader.view({ ...f.summary, path: join(f.root, "missing") }), { code: "session_storage_missing" });
  await f.harness.close(context);
  const db = new DatabaseSync(f.path);
  try { db.exec("DELETE FROM durable_schema WHERE version = 2"); } finally { db.close(); }
  const before = await readFile(f.path);
  await assert.rejects(f.reader.view(f.summary), { code: "session_schema_unsupported" });
  assert.deepEqual(await readFile(f.path), before);
  await rm(f.path);
  await symlink(join(f.root, "absent"), f.path);
  await assert.rejects(f.reader.view(f.summary), { code: "invalid_session_storage" });
});

test("persisted cancellation and first-failure work prevents hibernation", async t => {
  const f = await fixture(t);
  const { task } = await f.begin();
  await f.conversation.commit(async tx => {
    (await tx.doc(UserTask, f.conversation.id, task.user_task_id, null)).state = "cancelled";
    (await tx.doc(UserTasks, f.conversation.id)).job_cancellations.push("cancel-job");
  }, context);
  assert.ok((await f.reader.work(f.summary)).includes("cancellation"));
});

test("queued compaction writes do not pin a Worker, while unplaced user input does", async t => {
  const f = await fixture(t);
  await f.conversation.commit(async tx => {
    const record = await tx.createSubmission({ conversationId: f.conversation.id, type: "write", status: "queued", requestId: "compaction-write" });
    (await tx.doc(InboxDoc, f.conversation.id)).items.push({ id: record.id, mode: "write", entry: { kind: "pi.compaction" } });
  }, context);
  assert.deepEqual(await f.reader.work(f.summary), []);
  await f.conversation.commit(tx => tx.createSubmission({ conversationId: f.conversation.id, type: "input", status: "queued", requestId: "queued-user" }), context);
  assert.ok((await f.reader.work(f.summary)).includes("execution"));
});

test("startup and hibernation verify waiting Job ownership and recover already satisfied waits", async t => {
  const f = await fixture(t);
  const { task } = await f.begin();
  await f.conversation.commit(async tx => {
    const value = await tx.doc(UserTask, f.conversation.id, task.user_task_id, null);
    value.state = "waiting"; value.wait = { mode: "all", job_ids: ["job_1"] };
  }, context);
  assert.deepEqual(await f.reader.work(f.summary), ["wait_unowned"]);
  f.monitors.push({ workspace_id: "workspace", session_id: "other", user_task_id: task.user_task_id, job_id: "job_1", wake_policy: "next_run" });
  assert.deepEqual(await f.reader.work(f.summary), ["wait_unowned"]);
  f.monitors[0].session_id = "session";
  assert.deepEqual(await f.reader.work(f.summary), []);
  f.jobs[0].state = "succeeded";
  assert.deepEqual(await f.reader.work(f.summary), ["wait_ready"]);
  await f.conversation.commit(async tx => {
    const value = await tx.doc(UserTask, f.conversation.id, task.user_task_id, null);
    value.wait.job_ids.push("job_2");
  }, context);
  f.jobs.push({ job_id: "job_2", state: "running" });
  f.monitors.push({ ...f.monitors[0], job_id: "job_2" });
  assert.deepEqual(await f.reader.work(f.summary), []);
  await f.conversation.commit(async tx => {
    (await tx.doc(UserTask, f.conversation.id, task.user_task_id, null)).wait.mode = "any";
  }, context);
  assert.deepEqual(await f.reader.work(f.summary), ["wait_ready"]);
});

test("Host work and wake preflight distinguish observation loss from completion", async t => {
  const f = await fixture(t);
  const { task } = await f.begin();
  const change = fn => f.conversation.commit(async tx => {
    fn(await tx.doc(UserTask, f.conversation.id, task.user_task_id, null));
  }, context);
  await change(value => {
    value.state = "waiting";
    value.wait = { mode: "all", job_ids: ["job_1"] };
  });
  f.monitors.push({ workspace_id: "workspace", session_id: "session", user_task_id: task.user_task_id,
    job_id: "job_1", wake_policy: "next_run" });
  const job = f.jobs[0];
  job.state = "unknown";
  assert.deepEqual(await f.reader.work(f.summary), [], "legacy unknown does not count as completion");
  job.observation_gap = { since: new Date().toISOString() };
  assert.deepEqual(await f.reader.work(f.summary), ["wait_observation"]);
  assert.equal((await f.reader.wakePreflight(f.summary)).code, "task_waiting");
  job.observation_gap.since = new Date(Date.now() - 600_000).toISOString();
  assert.deepEqual(await f.reader.work(f.summary), ["wait_reconcile"]);
  assert.equal((await f.reader.wakePreflight(f.summary)).action, "wake");
  await change(value => { value.wait_recoveries = { job_1: job.observation_gap.since }; });
  assert.deepEqual(await f.reader.work(f.summary), []);
  assert.equal((await f.reader.wakePreflight(f.summary)).code, "task_waiting");
  job.state = "succeeded";
  assert.deepEqual(await f.reader.work(f.summary), ["wait_ready"]);
  assert.equal((await f.reader.wakePreflight(f.summary)).action, "wake");
});

test("finished user recovery and continuation reservations remain startup work before reconciliation", async t => {
  const f = await fixture(t);
  const { task, source } = await f.begin();
  await f.conversation.commit(async tx => {
    const value = await tx.doc(UserTask, f.conversation.id, task.user_task_id, null);
    value.state = "waiting";
    value.execution_recovery = { state: "attention_required", submission_id: source.id };
    value.continuation.reservation = { submission_id: source.id };
    Object.assign(await tx.doc(UserRecoveryAttempt, f.conversation.id, task.user_task_id, null), {
      submission_id: source.id, control_epoch: value.control_epoch, failed_submission_id: source.id, progressed: true });
  }, context);
  assert.deepEqual(await f.reader.work(f.summary), ["continuation_settlement", "input_settlement"]);
});

test("wakePreflight defers paused, blocked, attention_required and unsatisfied waiting tasks without waking workers", async t => {
  const f = await fixture(t);
  const { task } = await f.begin();
  assert.equal((await f.reader.wakePreflight(f.summary)).action, "wake");
  for (const [state, code] of [["paused", "task_paused"], ["blocked", "task_blocked"]]) {
    await f.conversation.commit(async tx => {
      const value = await tx.doc(UserTask, f.conversation.id, task.user_task_id, null);
      value.state = state; value.execution_recovery = null;
    }, context);
    const res = await f.reader.wakePreflight(f.summary);
    assert.equal(res.action, "defer");
    assert.equal(res.code, code);
  }
  await f.conversation.commit(async tx => {
    const value = await tx.doc(UserTask, f.conversation.id, task.user_task_id, null);
    value.state = "active"; value.execution_recovery = { state: "attention_required" };
  }, context);
  assert.equal((await f.reader.wakePreflight(f.summary)).code, "task_execution_recovery");
  await f.conversation.commit(async tx => {
    const value = await tx.doc(UserTask, f.conversation.id, task.user_task_id, null);
    value.state = "waiting"; value.execution_recovery = null;
    value.wait = { mode: "all", job_ids: ["job_1", "job_2"] };
  }, context);
  f.jobs[0].state = "succeeded";
  f.jobs.push({ job_id: "job_2", state: "running" });
  assert.equal((await f.reader.wakePreflight(f.summary)).code, "task_waiting");
  f.jobs[1].state = "succeeded";
  assert.equal((await f.reader.wakePreflight(f.summary)).action, "wake");
});

test("projectUsage handles empty initialized ledgers, tools buckets, and rejects corrupt counters", async () => {
  const { projectUsage } = await import("../../../apps/agent/runtime/read-model.mjs");
  assert.equal(projectUsage(null).reason, "usage_unavailable");
  const empty = projectUsage({ models: {}, tools: {} });
  assert.equal(empty.available, true);
  assert.equal(empty.totals.totalTokens, 0);
  assert.equal(empty.totals.input, 0);
  const withTools = projectUsage({
    models: { "gpt-5": { input: 100, output: 50, cacheRead: 20, cacheWrite: 0, reasoning: null, totalTokens: 170 } },
    tools: { search: { input: 10, output: 5, cacheRead: 0, cacheWrite: 0, reasoning: null, totalTokens: 15 } },
  });
  assert.equal(withTools.available, true);
  assert.equal(withTools.totals.totalTokens, 185);
  assert.equal(projectUsage({ models: { m: { input: "bad", output: 0, cacheRead: 0, cacheWrite: 0, totalTokens: 0 } } }).reason, "usage_corrupt");
  assert.equal(projectUsage({ models: { m: { input: -1, output: 0, cacheRead: 0, cacheWrite: 0, totalTokens: 0 } } }).reason, "usage_corrupt");
});

test("read-model messages preserves retained lower-ID entries after a chunked compaction head", async t => {
  const f = await fixture(t);
  const append = entry => f.conversation.commit(tx => tx.appendEntry(f.conversation.id, entry), context);
  const retained = await append({ kind: "pi.assistant", model: [fauxAssistantMessage("Retained lower ID")] });
  const head = await append({ kind: "pi.compaction", head: retained.id, model: [fauxAssistantMessage("A".repeat(600 * 1024))] });
  const final = await append({ kind: "pi.assistant", model: [fauxAssistantMessage("Final higher ID")] });
  await f.harness.close(context);

  const page1 = await f.reader.messages(f.summary, { limit: 10 });
  assert.equal(page1.messages.length, 1);
  assert.equal(page1.messages[0].entry_id, head.id);
  assert.equal(page1.messages[0].complete, false);
  assert.ok(page1.next_cursor);

  const page2 = await f.reader.messages(f.summary, { limit: 10, cursor: page1.next_cursor });
  assert.deepEqual(page2.messages.map(m => m.entry_id), [head.id, retained.id, final.id]);
  assert.equal(page2.messages[0].complete, true);
  assert.equal(page2.messages[1].text, "Retained lower ID");
  assert.equal(page2.messages[2].text, "Final higher ID");
  assert.equal(page2.last_entry, final.id);
  assert.equal(page2.next_cursor, null);
});

test("readModel respects CORAGENT_AUTOMATIC_CONTINUATION=0 for hibernation and startup recovery", async t => {
  const f = await fixture(t);
  await f.begin();
  const prev = process.env.CORAGENT_AUTOMATIC_CONTINUATION;
  try {
    process.env.CORAGENT_AUTOMATIC_CONTINUATION = "1";
    assert.deepEqual(await f.reader.work(f.summary), ["continuation"]);
    process.env.CORAGENT_AUTOMATIC_CONTINUATION = "0";
    assert.deepEqual(await f.reader.work(f.summary), []);
    assert.deepEqual((await f.reader.recovery(f.summary)).reasons, []);
    // Pending user input must still prevent hibernation when continuation is disabled.
    await f.conversation.commit(async tx => {
      const inbox = await tx.doc(InboxDoc, f.conversation.id);
      inbox.items.push({ id: 99, mode: "followUp", text: "queued user message" });
    }, context);
    assert.deepEqual(await f.reader.work(f.summary), ["queued_input"]);
  } finally {
    if (prev === undefined) delete process.env.CORAGENT_AUTOMATIC_CONTINUATION;
    else process.env.CORAGENT_AUTOMATIC_CONTINUATION = prev;
  }
});
