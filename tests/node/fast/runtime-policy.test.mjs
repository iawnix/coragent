import assert from "node:assert/strict";
import test from "node:test";
import { mkdtemp, rm, readdir, utimes, rename, mkdir } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { createRequestStore } from "../../../apps/agent/host/requests.mjs";
import { messagePage } from "../../../apps/agent/runtime/message-page.mjs";
import { createObservationScheduler } from "../../../apps/agent/host/jobs/scheduling.mjs";
import { createWorkerRecovery } from "../../../apps/agent/runtime/recovery.mjs";
import { jobPolicy } from "../../../apps/agent/platform/runtime-policy.mjs";

test("request identities survive age, more than 256 mutations and store restart", async t => {
  const root = await mkdtemp(join(tmpdir(), "receipts-"));
  t.after(() => rm(root, { recursive: true, force: true }));
  const store = createRequestStore(root);
  let effects = 0;
  for (let i = 0; i < 300; i++) {
    await store("mutation", String(i), {}, async () => ({ value: ++effects }));
  }
  for (const file of await readdir(join(root, "requests"))) {
    await utimes(join(root, "requests", file), new Date(0), new Date(0));
  }
  const replay = await createRequestStore(root)("mutation", "0", {}, async () => ({ value: ++effects }));
  assert.deepEqual(replay, { value: 1, duplicate: true });
  assert.equal(effects, 300);
});

test("unknown mutation failures retain identity and known no-effect failures may retry", async t => {
  const root = await mkdtemp(join(tmpdir(), "receipts-"));
  t.after(() => rm(root, { recursive: true, force: true }));
  const store = createRequestStore(root);
  let effects = 0;
  await assert.rejects(store("m", "unknown", {}, async () => { effects++; throw new Error("write then fail"); }));
  await assert.rejects(createRequestStore(root)("m", "unknown", {}, async () => { effects++; }), { code: "request_uncertain" });
  assert.equal(effects, 1);
  await assert.rejects(store("m", "safe", {}, async () => {
    throw Object.assign(new Error("not started"), { action_outcome: "not_executed" });
  }));
  assert.deepEqual(await store("m", "safe", {}, async () => ({ accepted: true })), { accepted: true });
});

test("receipt persistence failure after mutation never authorizes replay", async t => {
  const root = await mkdtemp(join(tmpdir(), "receipts-"));
  t.after(() => rm(root, { recursive: true, force: true }));
  const records = join(root, "requests");
  let record, effects = 0;
  await assert.rejects(createRequestStore(root)("m", "io", {}, async () => {
    effects++;
    [record] = await readdir(records);
    await rename(join(records, record), join(root, "pending"));
    await mkdir(join(records, record)); // deterministic failure of atomic rename
    return { accepted: true };
  }));
  await rm(join(records, record), { recursive: true });
  await rename(join(root, "pending"), join(records, record));
  await assert.rejects(createRequestStore(root)("m", "io", {}, async () => { effects++; }), { code: "request_uncertain" });
  assert.equal(effects, 1);
});

test("worker message pages reconstruct a message larger than the Host frame without leaking reasoning", () => {
  const source = "α🙂\\\"\n".repeat(2_000_000);
  assert.ok(Buffer.byteLength(source) > 16 * 1024 * 1024);
  const entries = [{ id: 1, model: [{ role: "assistant", content: [
    { type: "thinking", thinking: "secret" }, { type: "text", text: source },
  ] }] }];
  const chunks = [];
  let cursor, last;
  do {
    const page = messagePage(entries, { ...(cursor ? { cursor } : {}) }, "session");
    assert.ok(Buffer.byteLength(JSON.stringify(page)) <= 512 * 1024);
    assert.equal(page.messages[0].offset, chunks.join("").length);
    chunks.push(page.messages[0].text);
    cursor = page.next_cursor;
    last = page;
  } while (cursor);
  assert.equal(chunks.join(""), source);
  assert.equal(last.last_entry, 1);
});

test("message cursor rejects another session or changed/compacted content", () => {
  const entries = [{ id: 1, model: [{ role: "assistant", content: "🙂".repeat(3000) }] }];
  const { next_cursor: cursor } = messagePage(entries, {}, "a", 2048);
  assert.ok(cursor);
  assert.throws(() => messagePage(entries, { cursor }, "b"), { code: "invalid_query" });
  assert.throws(() => messagePage([], { cursor }, "a"), { code: "message_page_changed" });
  entries[0].model[0].content = "different";
  assert.throws(() => messagePage(entries, { cursor }, "a"), { code: "message_page_changed" });
});

test("message cursors survive a non-monotonic compaction head view", () => {
  const entries = [
    { id: 3, head: 2, model: [{ role: "assistant", content: "Compaction summary" }] },
    { id: 2, model: [{ role: "assistant", content: "Retained answer" }] },
    { id: 4, model: [{ role: "assistant", content: "Final answer" }] },
  ];
  const first = messagePage(entries, { limit: 1 }, "compaction");
  assert.equal(first.messages[0].entry_id, 3);
  const second = messagePage(entries, {
    limit: 1, after_entry: first.next_after_entry, cursor: first.next_cursor,
  }, "compaction");
  assert.equal(second.messages[0].entry_id, 2);
  assert.equal(second.last_entry, 3);
  const third = messagePage(entries, {
    limit: 1, after_entry: second.next_after_entry, cursor: second.next_cursor,
  }, "compaction");
  assert.equal(third.messages[0].entry_id, 4);
  assert.equal(third.last_entry, 4);
  assert.equal(third.next_cursor, null);
});

test("configured capacity batches jobs, respects endpoint isolation and exposes queue metrics", async () => {
  const controller = new AbortController(), pending = [], started = [];
  const scheduler = createObservationScheduler({ signal: controller.signal, intervalMs: Infinity,
    concurrency: 3, endpointConcurrency: 2, batchSize: 10,
    observeBatch(items) { started.push(items); return new Promise(resolve => pending.push(resolve)); }, onResult() {} });
  const items = Array.from({ length: 50 }, (_, i) => ({ workspace: "/a", monitor_id: String(i), endpoint: "a", platform: "same" }));
  items.push({ workspace: "/b", monitor_id: "other", endpoint: "b", platform: "same" });
  scheduler.update(items);
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(started.map(batch => batch.length), [10, 1, 10]);
  assert.equal(scheduler.metrics().running_jobs, 21);
  assert.equal(scheduler.metrics().queued_jobs, 30);
  scheduler.stop();
  pending.forEach(resolve => resolve({}));
  await scheduler.drain();
  assert.equal(scheduler.metrics().completed, 21);
});

test("observation failure backs off without suppressing healthy endpoint refresh", async () => {
  let now = 100;
  const controller = new AbortController();
  const calls = [];
  const scheduler = createObservationScheduler({ signal: controller.signal, intervalMs: 100, now: () => now,
    observe(item) { calls.push(item.monitor_id); if (item.monitor_id === "bad") throw new Error("offline"); return {}; },
    onResult() {} });
  const items = ["bad", "good"].map(id => ({ workspace: "/a", monitor_id: id, platform: id }));
  scheduler.update(items);
  await scheduler.drain();
  assert.equal(scheduler.metrics().backoff_jobs, 1);
  now = 200;
  scheduler.update(items);
  await scheduler.drain();
  assert.deepEqual(calls, ["bad", "good", "good"]);
  scheduler.stop();
});

test("worker recovery retries startup failure beyond five attempts and stops on removal", async () => {
  const scheduled = [], delays = [];
  let attempts = 0, allowed = true, successes = 0;
  const recovery = createWorkerRecovery({ env: {}, allowed: () => allowed,
    open: async () => { if (++attempts < 8) throw new Error("temporarily unavailable"); },
    onFailure() {}, onSuccess() { successes++; },
    schedule(fn, delay) { scheduled.push(fn); delays.push(delay); return fn; }, cancel() {},
  });
  const summary = { workspaceId: "ws", id: "session" };
  recovery.schedule(summary);
  recovery.schedule(summary);
  while (scheduled.length) await scheduled.shift()();
  assert.equal(attempts, 8);
  assert.equal(successes, 1);
  assert.deepEqual(delays.slice(0, 3), [250, 500, 1000]);
  recovery.schedule(summary);
  allowed = false;
  await scheduled.shift()();
  assert.equal(attempts, 8);
  recovery.stop();
});

test("invalid policies fail explicitly; configured limits are not silently clamped", () => {
  assert.equal(jobPolicy({ CORAGENT_JOB_CONCURRENCY: "96" }).concurrency, 96);
  assert.throws(() => jobPolicy({ CORAGENT_JOB_CONCURRENCY: "0" }), /CORAGENT_JOB_CONCURRENCY/);
  assert.throws(() => jobPolicy({ CORAGENT_JOB_BATCH_SIZE: "257" }), /CORAGENT_JOB_BATCH_SIZE/);
});

test("early polls only fill spare slots after due monitors and retries", async () => {
  let now = 0;
  const calls = [];
  const scheduler = createObservationScheduler({
    signal: new AbortController().signal, intervalMs: 100, concurrency: 1, batchSize: 2,
    now: () => now, canShareEndpoint: () => true,
    observeBatch(items) { calls.push(items.map(item => item.monitor_id)); },
    onResult(item) { return item.monitor_id !== "retry" || now > 0; },
  });
  const item = id => ({ workspace: "/" + id, endpoint: "shared", monitor_id: id });
  const peers = ["early1", "early2"].map(item);
  const retry = item("retry");
  try {
    scheduler.update([retry]);
    await scheduler.drain();
    now = 103;
    scheduler.update([...peers, retry]);
    await scheduler.drain();
    // Refresh inventory order before the retry comes due at 200. Both peers
    // are eligible for the early window, but their next poll is due at 203.
    now = 200;
    scheduler.update([...peers, retry, item("due")]);
    await scheduler.drain();
    assert.deepEqual(calls, [["retry"], ["early1", "early2"], ["retry", "due"]]);
    assert.equal(scheduler.metrics().backoff_jobs, 0);
    now = 202;
    scheduler.update([...peers, item("new")]);
    await scheduler.drain();
    assert.equal(calls.at(-1)[0], "new");
    assert.equal(calls.at(-1).length, 2);
  } finally { scheduler.stop(); }
});

test("single observation callback belongs to the due item even with early peers", async () => {
  let now = 0;
  const completed = [];
  const scheduler = createObservationScheduler({
    signal: new AbortController().signal, intervalMs: 100, concurrency: 1, batchSize: 1,
    now: () => now, canShareEndpoint: () => true,
    observe(item) { return item.monitor_id; },
    onResult(item, id) {
      completed.push([item.monitor_id, id]);
      if (completed.length === 2) scheduler.stop();
    },
  });
  const early = { workspace: "/one", endpoint: "shared", monitor_id: "early" };
  try {
    scheduler.update([early]);
    await scheduler.drain();
    now = 98;
    scheduler.update([early, { ...early, monitor_id: "due" }]);
    await scheduler.drain();
    assert.deepEqual(completed, [["early", "early"], ["due", "due"]]);
  } finally { scheduler.stop(); }
});
