import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { test } from "node:test";
import { mkdir, mkdtemp, readFile, rm } from "node:fs/promises";
import { join } from "node:path";
import { tmpdir } from "node:os";
import { fileURLToPath } from "node:url";
import { promisify } from "node:util";
import {
  createJobManagerBridge,
  deliverJobEvent,
  parseJobWorkerArguments,
  runJobWorkerLoops,
  workspaceHasMonitors,
} from "../../../apps/agent/host/jobs/worker.mjs";
import { createObservationScheduler, firstSessionBatches, observationDelayMs } from "../../../apps/agent/host/jobs/scheduling.mjs";
import { JOB_EVENT_IDS_LIMIT } from "../../../apps/agent/contracts/monitor.mjs";
import { create_workspace_initializer } from "../../../apps/agent/host/workspace.mjs";

async function fixture(t) {
  const temporaryRoot = await mkdtemp(join(tmpdir(), "t-"));
  t.after(() => rm(temporaryRoot, { recursive: true, force: true }));
  const workspace = join(temporaryRoot, "ts_001");
  const canonicalId = "ws_" + "a".repeat(24);
  const initializer = create_workspace_initializer();
  await initializer.initialize_workspace({ workspace_root: workspace, workspace_id: canonicalId, workspace_mode: "research" });
  await initializer.admit_workspace(workspace);
  const event = { event_id: "evt_1", monitor_id: "mon_1", workspace_id: canonicalId, node_id: "node_1", job_id: "job_1", node_revision: 1, state: "succeeded" };
  const delivery = { event_id: event.event_id, session_id: "existing-session", request_id: "monitor:evt_1" };
  const completed = new Set();
  const receipts = [];
  return { workspace, canonicalId, event, delivery, deliveries: [delivery], completed, receipts,
    async runJson(command, _workspace, args) {
      assert.equal(args.request_id, delivery.request_id);
      const channel = args.channel;
      if (command === "claim") return { ...delivery, claimed: !completed.has(channel), claim_token: `token-${channel}`,
        batch_event_ids: [event.event_id], events: [event] };
      assert.equal(command, "complete");
      assert.equal(args.claim_token, `token-${channel}`);
      const delivered = Boolean(args.delivered);
      receipts.push({ channel, delivered });
      if (delivered) completed.add(channel);
      return {};
    },
  };
}

test("monitor only wakes the owning session and never sends mail", async (t) => {
  const state = await fixture(t);
  const wakes = [];
  let notifications = 0;
  const dependencies = { ...state,
    async sendWake(params) { wakes.push(params); return { accepted: true, consumed: true }; },
    async sendNotification() { notifications++; },
  };
  assert.deepEqual(await deliverJobEvent(dependencies), []);
  assert.deepEqual(await deliverJobEvent(dependencies), []);
  assert.equal(wakes.length, 1);
  assert.equal(notifications, 0);
  assert.equal(wakes[0].session_id, "existing-session");
  assert.equal(wakes[0].mode, "next_run");
  assert.deepEqual(wakes[0].event_ids, [state.event.event_id]);
  assert.equal(wakes[0].text, undefined);
});

test("an offline session leaves wake retryable", async (t) => {
  const state = await fixture(t);
  const errors = await deliverJobEvent({ ...state,
    async sendWake() { throw Object.assign(new Error("session offline"), { code: "session_offline", retryable: true }); },
    async sendNotification() {},
  });
  assert.deepEqual(errors, ["wake: session offline"]);
  assert.deepEqual([...state.completed], []);
  assert.deepEqual(state.receipts, [{ channel: "wake", delivered: false }]);
});

test("busy wake remains undelivered and retryable without a research-state token", async (t) => {
  const state = await fixture(t);
  const errors = await deliverJobEvent({ ...state,
    sendWake: async () => ({ accepted: false, error: { code: "busy" } }),
  });
  assert.deepEqual(errors, []);
  assert.deepEqual(state.receipts, [{ channel: "wake", delivered: false }]);
});

test("an uncertain Host wake remains retryable", async (t) => {
  const state = await fixture(t);
  const errors = await deliverJobEvent({ ...state,
    async sendWake() { return { accepted: true, state: "uncertain" }; },
    async sendNotification() {},
  });
  assert.deepEqual(errors, ["wake: Host returned an uncertain monitor wake"]);
  assert.deepEqual(state.receipts, [{ channel: "wake", delivered: false }]);
  assert.deepEqual(await deliverJobEvent({ ...state,
    sendWake: async () => ({ accepted: true, consumed: true }),
  }), []);
  assert.equal(state.completed.has("wake"), true);
});

test("bare admission is retryable and explicitly obsolete events are acknowledged", async t => {
  const state = await fixture(t);
  assert.deepEqual(await deliverJobEvent({ ...state, sendWake: async () => ({ accepted: true }) }),
    ["wake: Host returned an uncertain monitor wake"]);
  assert.equal(state.completed.size, 0);
  assert.deepEqual(await deliverJobEvent({ ...state, sendWake: async () => ({ accepted: true, skipped: true }) }), []);
  assert.equal(state.completed.has("wake"), true);
});

test("managed monitor options require a Host endpoint", () => {
  assert.deepEqual(parseJobWorkerArguments(["--workspace-root", "/workspaces", "--host-socket", "/state/host.sock", "--state-root", "/state", "--interval-ms=1000", "--once"]), {
    workspaceRoot: "/workspaces", hostSocket: "/state/host.sock", stateRoot: "/state", intervalMs: 1000, once: true, adaptive: false,
  });
  assert.throws(() => parseJobWorkerArguments(["--workspace-root", "/workspaces"]), /host-socket/);
});

test("adaptive polling respects explicit fixed intervals and transport-specific boundaries", () => {
  const args = ["--workspace-root", "/w", "--host-socket", "/s"];
  assert.equal(parseJobWorkerArguments(args, {}).adaptive, true);
  assert.equal(parseJobWorkerArguments(args, { CORAGENT_JOB_POLL_INTERVAL_MS: "5000" }).adaptive, false);
  assert.equal(parseJobWorkerArguments([...args, "--interval-ms=5000"], {}).adaptive, false);
  assert.equal(observationDelayMs("ssh", "cancelled", 0, true, 5000), Infinity);
  for (const [state, age, local, ssh] of [
    ["submitted", 0, 2, 3], ["held", 0, 5, 30], ["queued", 0, 5, 30],
    ["running", 59_999, 5, 10], ["running", 60_000, 5, 30],
    ["running", 600_000, 10, 60], ["running", 3_600_000, 15, 120],
  ]) {
    assert.equal(observationDelayMs("local", state, age, false, 999), local * 1000);
    assert.equal(observationDelayMs("ssh", state, age, false, 999), ssh * 1000);
    assert.equal(observationDelayMs("ssh", state, age, true, 999), 3000);
    assert.equal(observationDelayMs(undefined, state, age, false, 999), 999);
  }
});

test("polling follows each batched job, resets on transitions and accelerates cancellation", async t => {
  let clock = 0;
  const calls = [];
  const items = ["a", "b"].map(monitor_id => ({ workspace: "/w", monitor_id, transport: "ssh", endpoint: "one" }));
  const scheduler = createObservationScheduler({
    signal: new AbortController().signal, intervalMs: 5000, adaptive: true, batchSize: 64, now: () => clock,
    observeBatch(batch) { calls.push(batch.map(item => item.monitor_id).join("")); },
    onResult(item) {
      if (clock === 3_600_000 && item.monitor_id === "b") return false;
      return { state: item.monitor_id === "b" && clock < 30_000 ? "queued" : "running" };
    },
  });
  t.after(() => scheduler.stop());
  async function poll(at, expected) {
    clock = at;
    scheduler.update(items);
    await scheduler.drain();
    assert.deepEqual(calls.splice(0).map(ids => [...ids].sort().join("")), expected);
  }
  await poll(0, ["ab"]);
  await poll(5000, []);
  await poll(10_000, ["a"]);
  await poll(30_000, ["ab"]);
  await poll(40_000, ["ab"]);
  await poll(3_600_000, ["ab"]);
  items[0] = { ...items[0], cancelling: true };
  await poll(3_600_500, ["a"]);
  await poll(3_603_499, []);
  await poll(3_603_500, ["a"]);
  await poll(3_610_000, ["ab"]);
});

test("Pi admission alone does not acknowledge a wake before consumption", async t => {
  const state = await fixture(t);
  assert.deepEqual(await deliverJobEvent({ ...state, sendWake: async () => ({ accepted: true, pending: true }) }), []);
  assert.deepEqual(state.receipts, [{ channel: "wake", delivered: false }]);
  assert.deepEqual(await deliverJobEvent({ ...state, sendWake: async () => ({ accepted: true, consumed: true }) }), []);
  assert.equal(state.completed.has("wake"), true);
});

function deferred() {
  let resolve;
  const promise = new Promise(done => { resolve = done; });
  return { promise, resolve };
}
const settled = () => new Promise(resolve => setImmediate(resolve));

test("observation limits are global and per platform, with interleaved workspaces", async () => {
  const controller = new AbortController();
  const started = [];
  const pending = new Map();
  const scheduler = createObservationScheduler({ signal: controller.signal, intervalMs: Infinity, concurrency: 2, endpointConcurrency: 1,
    observe(item) {
      started.push(item.monitor_id);
      const operation = deferred();
      pending.set(item.monitor_id, operation);
      return operation.promise;
    },
    onResult() {},
  });
  scheduler.update([
    { workspace: "/a", monitor_id: "a1", platform: "Com30/qrun" },
    { workspace: "/a", monitor_id: "a2", platform: "Com30/qrun" },
    { workspace: "/b", monitor_id: "b1", platform: "FEDCluster/tri" },
    { workspace: "/b", monitor_id: "b2", platform: "Other/qrun" },
  ]);
  await settled();
  assert.deepEqual(started, ["a1", "b1"]);
  pending.get("b1").resolve({});
  await settled();
  // a2 shares the same endpoint and waits for its configured single slot.
  assert.deepEqual(started, ["a1", "b1", "b2"]);
  pending.get("a1").resolve({});
  await settled();
  assert.deepEqual(started, ["a1", "b1", "b2", "a2"]);
  scheduler.stop();
  for (const operation of pending.values()) operation.resolve({});
  await scheduler.drain();
});

test("a slow Job does not delay later observations or overlap its own refresh", async () => {
  const slow = deferred();
  const controller = new AbortController();
  let clock = 1000;
  const started = [];
  const items = [
    { workspace: "/one", monitor_id: "slow", platform: "Com30/qrun" },
    { workspace: "/one", monitor_id: "fast", platform: "FEDCluster/tri" },
  ];
  const scheduler = createObservationScheduler({ signal: controller.signal, intervalMs: 100, now: () => clock,
    observe(item) { started.push(item.monitor_id); return item.monitor_id === "slow" ? slow.promise : Promise.resolve({}); },
    onResult() {},
  });
  scheduler.update(items);
  await settled();
  clock = 1200;
  scheduler.update(items);
  await settled();
  assert.deepEqual(started, ["slow", "fast", "fast"]);
  scheduler.stop();
  let drained = false;
  const draining = scheduler.drain().then(() => { drained = true; });
  await settled();
  assert.equal(drained, false);
  slow.resolve({});
  await draining;
});

test("a newly discovered workspace joins an existing platform backlog without resetting its rotation", async () => {
  const controller = new AbortController();
  const started = [];
  const pending = new Map();
  const existing = Array.from({ length: 4 }, (_, index) => ({
    workspace: "/existing", monitor_id: `a${index + 1}`, platform: "Com30/qrun",
  }));
  const scheduler = createObservationScheduler({ signal: controller.signal, intervalMs: Infinity, concurrency: 1,
    observe(item) {
      started.push(item.monitor_id);
      const operation = deferred();
      pending.set(item.monitor_id, operation);
      return operation.promise;
    },
    onResult() {},
  });
  try {
    scheduler.update(existing);
    await settled();
    assert.deepEqual(started, ["a1"]);
    pending.get("a1").resolve({});
    await settled();
    assert.deepEqual(started, ["a1", "a2"]);

    const updated = [...existing, { workspace: "/new", monitor_id: "b1", platform: "Com30/qrun" }];
    scheduler.update(updated);
    pending.get("a2").resolve({});
    await settled();
    assert.deepEqual(started, ["a1", "a2", "a3"]);
    // Repeated inventory refresh must retain both workspaces' current place.
    scheduler.update(updated);
    pending.get("a3").resolve({});
    await settled();
    assert.deepEqual(started, ["a1", "a2", "a3", "b1"]);
    pending.get("b1").resolve({});
    await settled();
    assert.deepEqual(started, ["a1", "a2", "a3", "b1", "a4"]);
  } finally {
    scheduler.stop();
    for (const operation of pending.values()) operation.resolve({});
    await scheduler.drain();
  }
});

test("delivery takes only the first immutable batch of each session", () => {
  const rows = [
    { session_id: "a", request_id: "a-first", event_id: "1" },
    { session_id: "a", request_id: "a-first", event_id: "2" },
    { session_id: "a", request_id: "a-next", event_id: "3" },
    { session_id: "b", request_id: "b-first", event_id: "4" },
  ];
  assert.deepEqual(firstSessionBatches(rows), [[rows[0], rows[1]], [rows[3]]]);
});

test("slow observations and a pending session do not block another session's delivery", async t => {
  const state = await fixture(t);
  const slow = deferred();
  t.after(() => slow.resolve({ monitors: [{ monitor_id: "slow", error: "remote timed out" }] }));
  const delivered = deferred();
  const pendingNotified = deferred();
  const controller = new AbortController();
  const wakes = [];
  const claims = [];
  const completed = [];
  const snapshots = [];
  const deliveries = [
    { event_id: "1", session_id: "pending-session", request_id: "first" },
    { event_id: "2", session_id: "pending-session", request_id: "later" },
    { event_id: "3", session_id: "ready-session", request_id: "ready" },
  ];
  const running = runJobWorkerLoops({ intervalMs: 1000, once: true }, controller.signal, {
    listWorkspaces: async () => [{ source_root: state.workspace }],
    async runJson(command, _workspace, args) {
      if (command === "observations") return { observations: [
        { monitor_id: "slow", platform: "Com30/qrun" },
        { monitor_id: "fast", platform: "FEDCluster/tri" },
      ] };
      if (command === "tick") {
        assert.equal(args.timeout_seconds, 0);
        return args.monitor_ids[0] === "slow" ? slow.promise : { monitors: [{ monitor_id: "fast" }] };
      }
      if (command === "pending") return { deliveries };
      const requestId = args.request_id;
      const delivery = deliveries.find(row => row.request_id === requestId);
      if (command === "claim") {
        claims.push(requestId);
        return { ...delivery, claimed: true, claim_token: "token", batch_event_ids: [delivery.event_id],
          events: [{ ...state.event, event_id: delivery.event_id }] };
      }
      assert.equal(command, "complete");
      completed.push({ requestId, delivered: Boolean(args.delivered) });
      if (requestId === "ready") delivered.resolve();
      return {};
    },
    async sendWake(params) {
      wakes.push(params.request_id);
      if (params.session_id === "pending-session") pendingNotified.resolve();
      return params.session_id === "pending-session" ? { accepted: true, pending: true } : { accepted: true, consumed: true };
    },
    async publishHealth(value) { snapshots.push(value); },
  });
  await Promise.all([delivered.promise, pendingNotified.promise]);
  assert.deepEqual(new Set(claims), new Set(["first", "ready"]));
  assert.deepEqual(new Set(wakes), new Set(["first", "ready"]));
  assert.ok(completed.some(row => row.requestId === "ready" && row.delivered));
  slow.resolve({ monitors: [{ monitor_id: "slow", error: "remote timed out" }] });
  await running;
  const health = snapshots.at(-1);
  assert.match(health.last_observation_error, /remote timed out/);
  assert.equal(health.last_delivery_error, null);
  assert.ok(health.last_successful_delivery);
  assert.ok(health.last_successful_observation);
  assert.equal(health.last_successful_poll, null);
});

test("a complete event batch uses one claim and one completion", async t => {
  const state = await fixture(t);
  const events = Array.from({ length: JOB_EVENT_IDS_LIMIT }, (_, index) => ({ ...state.event, event_id: String(index + 1) }));
  const commands = [];
  let deliveredIds;
  const errors = await deliverJobEvent({ workspace: state.workspace, deliveries: [state.delivery],
    async runJson(command) {
      commands.push(command);
      if (command === "claim") return { claimed: true, claim_token: "all", request_id: state.delivery.request_id,
        session_id: state.delivery.session_id, batch_event_ids: events.map(row => row.event_id), events };
      assert.equal(command, "complete");
      return {};
    },
    async sendWake(params) { deliveredIds = params.event_ids; return { accepted: true, consumed: true }; },
  });
  assert.deepEqual(errors, []);
  assert.deepEqual(commands, ["claim", "complete"]);
  assert.equal(deliveredIds.length, JOB_EVENT_IDS_LIMIT);
});

test("once delivers events created after its first pending scan", async t => {
  const state = await fixture(t);
  const firstPending = deferred();
  let observed = false;
  let delivered = false;
  const wakes = [];
  await runJobWorkerLoops({ intervalMs: 1000, once: true }, new AbortController().signal, {
    listWorkspaces: async () => [{ source_root: state.workspace }],
    async runJson(command, workspace, args) {
      if (command === "observations") return { observations: [{ monitor_id: "one", platform: "Com30/qrun" }] };
      if (command === "tick") {
        await firstPending.promise;
        observed = true;
        return { monitors: [{ monitor_id: "one" }] };
      }
      if (command === "pending") {
        firstPending.resolve();
        return { deliveries: observed && !delivered ? [state.delivery] : [] };
      }
      const result = await state.runJson(command, workspace, args);
      if (command === "complete" && args.delivered) delivered = true;
      return result;
    },
    async sendWake(params) { wakes.push(params); return { accepted: true, consumed: true }; },
    async publishHealth() {},
  });
  assert.equal(observed, true);
  assert.equal(delivered, true);
  assert.equal(wakes.length, 1);
});

test("standalone CLI entrypoint runs --once without ReferenceError and writes health snapshot", async t => {
  const temporaryRoot = await mkdtemp(join(tmpdir(), "job-worker-cli-"));
  t.after(() => rm(temporaryRoot, { recursive: true, force: true }));
  const workspaceRoot = join(temporaryRoot, "workspaces");
  const stateRoot = join(temporaryRoot, "state");
  await mkdir(workspaceRoot, { recursive: true });
  const workerPath = fileURLToPath(new URL("../../../apps/agent/host/jobs/worker.mjs", import.meta.url));
  const execFileAsync = promisify(execFile);
  await execFileAsync(process.execPath, [
    workerPath,
    "--workspace-root", workspaceRoot,
    "--host-socket", join(stateRoot, "host.sock"),
    "--state-root", stateRoot,
    "--once",
  ], { env: { ...process.env, CORAGENT_INTERNAL_JOB_TOKEN: "test-token" }, timeout: 15_000 });
  const health = JSON.parse(await readFile(join(stateRoot, "job-manager-health.json"), "utf8"));
  assert.equal(typeof health.pid, "number");
  assert.equal(health.last_error, null);
  assert.ok(health.policy && typeof health.policy.concurrency === "number");
});

test("empty workspaces without operations/monitors skip observations, pending, and health", async t => {
  const state = await fixture(t);
  const calls = [];
  await runJobWorkerLoops({ intervalMs: 1000, once: true }, new AbortController().signal, {
    listWorkspaces: async () => [{ source_root: state.workspace }],
    hasMonitors: workspaceHasMonitors,
    async runJson(command) {
      calls.push(command);
      return { observations: [], deliveries: [] };
    },
    async sendWake() { return { accepted: true, consumed: true }; },
    async publishHealth() {},
  });
  assert.deepEqual(calls, []);

  await mkdir(join(state.workspace, "operations", "monitors", "monitor_1"), { recursive: true });
  assert.equal(await workspaceHasMonitors(state.workspace), true);
  await runJobWorkerLoops({ intervalMs: 1000, once: true }, new AbortController().signal, {
    listWorkspaces: async () => [{ source_root: state.workspace }],
    hasMonitors: workspaceHasMonitors,
    async runJson(command) {
      calls.push(command);
      return { observations: [], deliveries: [] };
    },
    async sendWake() { return { accepted: true, consumed: true }; },
    async publishHealth() {},
  });
  assert.ok(calls.includes("observations"));
  assert.ok(calls.includes("pending"));
  assert.ok(!calls.includes("health"));
});

test("dual-channel bridge reuses one control worker, lazy-spawns tick worker, and evicts idle tick worker", async () => {
  let clock = 10_000;
  const spawned = [];
  const transportFactory = (options) => {
    let closed = false;
    const requests = [];
    const instance = {
      options,
      requests,
      closedCount: 0,
      isClosed: () => closed,
      async close() { closed = true; instance.closedCount += 1; },
      async request(method, payload) {
        if (closed) throw new Error("closed");
        requests.push({ method, payload });
        if (method === "workspace_catalog") return { workspaces: [{ source_root: "/ws-a" }] };
        if (payload.action === "observations") return { observations: [], registration_errors: [] };
        if (payload.action === "pending") return { deliveries: [] };
        if (payload.action === "tick") return { monitors: [{ monitor_id: "monitor_1", state: "running" }], registration_errors: [] };
        return {};
      },
    };
    spawned.push(instance);
    return instance;
  };
  const bridge = createJobManagerBridge({
    workspaceRoot: "/workspaces",
    policy: { concurrency: 6 },
    idleTickMs: 30,
    listCacheMs: 500,
    transportFactory,
    now: () => clock,
  });
  try {
    // Coalescing + short TTL cache on workspace list shares one control worker.
    const [firstList, secondList] = await Promise.all([bridge.listWorkspaces(), bridge.listWorkspaces()]);
    assert.deepEqual(firstList, [{ source_root: "/ws-a" }]);
    assert.deepEqual(secondList, [{ source_root: "/ws-a" }]);
    await bridge.runJson("observations", "/ws-a");
    await bridge.runJson("pending", "/ws-a");
    assert.equal(spawned.length, 1);
    assert.equal(spawned[0].requests.filter(row => row.method === "workspace_catalog").length, 1);
    assert.equal(bridge.hasControlWorker(), true);
    assert.equal(bridge.hasTickWorker(), false);

    // Cache expiry triggers a fresh catalog list on the same control worker.
    clock += 600;
    await bridge.listWorkspaces();
    assert.equal(spawned.length, 1);
    assert.equal(spawned[0].requests.filter(row => row.method === "workspace_catalog").length, 2);

    // First tick lazily spawns one tick worker with CORAGENT_BRIDGE_WORKERS; subsequent ticks reuse it.
    await bridge.runJson("tick", "/ws-a", { monitor_ids: ["monitor_1"], timeout_seconds: 0 });
    await bridge.runJson("tick", "/ws-a", { monitor_ids: ["monitor_1"], timeout_seconds: 0 });
    assert.equal(spawned.length, 2);
    assert.equal(spawned[1].options.env.CORAGENT_BRIDGE_WORKERS, "6");
    assert.equal(spawned[1].requests.length, 2);
    assert.equal(bridge.hasTickWorker(), true);

    // After idleTickMs with no in-flight ticks, tick worker is evicted while control worker stays warm.
    await new Promise(resolve => setTimeout(resolve, 70));
    assert.equal(bridge.hasTickWorker(), false);
    assert.equal(spawned[1].closedCount, 1);
    assert.equal(bridge.hasControlWorker(), true);
  } finally {
    await bridge.close();
  }
  assert.equal(bridge.hasControlWorker(), false);
});

test("tick worker crash recycles only the tick channel without disrupting control worker", async () => {
  const spawned = [];
  let failFirstTick = true;
  const transportFactory = (options) => {
    let closed = false;
    const instance = {
      options,
      isClosed: () => closed,
      async close() { closed = true; },
      async request(method, payload) {
        if (payload.action === "tick" && failFirstTick) {
          failFirstTick = false;
          closed = true;
          throw new Error("tick worker exited unexpectedly");
        }
        return payload.action === "tick"
          ? { monitors: [{ monitor_id: "monitor_1", state: "running" }], registration_errors: [] }
          : { deliveries: [] };
      },
    };
    spawned.push(instance);
    return instance;
  };
  const bridge = createJobManagerBridge({
    workspaceRoot: "/workspaces",
    policy: { concurrency: 4 },
    idleTickMs: 0,
    transportFactory,
  });
  try {
    await bridge.runJson("pending", "/ws-a");
    assert.equal(spawned.length, 1);
    await assert.rejects(() => bridge.runJson("tick", "/ws-a", { monitor_ids: ["monitor_1"] }), /exited unexpectedly/);
    assert.equal(bridge.hasControlWorker(), true);
    assert.equal(bridge.hasTickWorker(), false);
    // Next tick spawns a fresh tick worker while control worker remains the original instance.
    const result = await bridge.runJson("tick", "/ws-a", { monitor_ids: ["monitor_1"] });
    assert.equal(result.monitors[0].state, "running");
    assert.equal(spawned.length, 3);
    assert.equal(spawned[0].isClosed(), false);
  } finally {
    await bridge.close();
  }
});

test("rejected wake deliveries back off exponentially instead of reclaiming every poll cycle", async t => {
  const state = await fixture(t);
  let clock = 10_000;
  let claims = 0;
  let pendingPolls = 0;
  let delivered = false;
  const controller = new AbortController();
  const snapshots = [];

  await runJobWorkerLoops({ intervalMs: 25, once: false, policy: { concurrency: 2, endpointConcurrency: 2, inventoryConcurrency: 2, deliveryConcurrency: 2, batchSize: 4, observationTimeoutSeconds: 0, backoffMaxMs: 500 } }, controller.signal, {
    now: () => clock,
    listWorkspaces: async () => [{ source_root: state.workspace }],
    async runJson(command, _workspace, args) {
      if (command === "observations") return { observations: [], registration_errors: [] };
      if (command === "pending") {
        pendingPolls += 1;
        if (pendingPolls === 2) {
          // Still inside backoff window -> must not claim again on poll 2.
          clock += 10;
        } else if (pendingPolls === 3) {
          // Advance past backoff window -> should retry and succeed on poll 3.
          clock += 200;
        } else if (pendingPolls >= 4) {
          controller.abort();
        }
        return { deliveries: delivered ? [] : [state.delivery] };
      }
      if (command === "claim") {
        claims += 1;
        return { ...state.delivery, claimed: true, claim_token: `tok-${claims}`, batch_event_ids: [state.event.event_id], events: [state.event] };
      }
      assert.equal(command, "complete");
      if (args.delivered) delivered = true;
      return {};
    },
    async sendWake() {
      if (claims === 1) return { accepted: false, error: { code: "task_execution_recovery", message: "Execution recovery is pending" } };
      return { accepted: true, consumed: true };
    },
    async publishHealth(value) { snapshots.push(value); },
  });

  assert.equal(claims, 2);
  assert.equal(delivered, true);
  assert.ok(snapshots.some(s => s.scheduling.delivery_backoff_batches === 1));
  assert.equal(snapshots.at(-1).scheduling.delivery_backoff_batches, 0);
});

test("runJobWorkerLoops does not apply exponential backoff when Host defers delivery as busy or pending", async t => {
  const state = await fixture(t);
  const controller = new AbortController();
  const snapshots = [];
  let clock = 10_000;
  let claims = 0;
  let delivered = false;
  let pendingPolls = 0;

  await runJobWorkerLoops({ intervalMs: 5, once: false, policy: { concurrency: 2, endpointConcurrency: 2,
    batchSize: 4, observationTimeoutSeconds: 1, backoffMaxMs: 5000, inventoryConcurrency: 2, deliveryConcurrency: 2 } },
  controller.signal, {
    now: () => clock,
    async listWorkspaces() { return [{ source_root: state.workspace }]; },
    async hasMonitors() { return true; },
    async runJson(command, _workspace, args) {
      if (command === "observations") return { observations: [], registration_errors: [] };
      if (command === "pending") {
        pendingPolls += 1;
        clock += 5;
        if (pendingPolls >= 4) controller.abort();
        return { deliveries: delivered ? [] : [state.delivery] };
      }
      if (command === "claim") {
        claims += 1;
        return { ...state.delivery, claimed: true, claim_token: `tok-${claims}`, batch_event_ids: [state.event.event_id], events: [state.event] };
      }
      assert.equal(command, "complete");
      if (args.delivered) delivered = true;
      return {};
    },
    async sendWake() {
      if (claims === 1) return { accepted: false, error: { code: "busy", message: "Session is busy" } };
      if (claims === 2) return { accepted: true, pending: true };
      return { accepted: true, consumed: true };
    },
    async publishHealth(value) { snapshots.push(value); },
  });

  assert.equal(claims, 3);
  assert.equal(delivered, true);
  assert.ok(snapshots.every(s => s.scheduling.delivery_backoff_batches === 0));
});

test("adaptive worker publishes its policy and uses running and cancellation replies", async () => {
  const controller = new AbortController();
  const times = [0, 5000, 10_000, 12_999, 13_000];
  const checks = [], health = [];
  let clock = 0;
  await runJobWorkerLoops({ intervalMs: 5, adaptive: true }, controller.signal, {
    now: () => clock,
    listWorkspaces: async () => [{ source_root: "/workspace" }],
    async runJson(command) {
      if (command === "pending") return { deliveries: [] };
      if (command === "observations") {
        if (!times.length) {
          controller.abort();
          return { observations: [] };
        }
        clock = times.shift();
        return { observations: [{ monitor_id: "monitor_1", transport: "ssh", endpoint: "remote" }] };
      }
      assert.equal(command, "tick");
      checks.push(clock);
      return { monitors: [{ monitor_id: "monitor_1", state: "running", cancelling: clock >= 10_000 }] };
    },
    async publishHealth(value) { health.push(value); },
  });
  assert.deepEqual(checks, [0, 10_000, 13_000]);
  assert.equal(health.at(-1).adaptive_polling, true);
  assert.ok(health.some(snapshot => snapshot.last_successful_poll));
});

test("shared endpoint batches only advertised routes and scopes repeated monitor IDs by workspace", async () => {
  const controller = new AbortController();
  const workspaces = ["/one", "/two", "/legacy"];
  const calls = [], health = [];
  const timeout = setTimeout(() => controller.abort(), 3000);
  try {
    await runJobWorkerLoops({ intervalMs: 100, once: false }, controller.signal, {
      listWorkspaces: async () => workspaces.map(source_root => ({ source_root })),
      async runJson(command, workspace, args) {
        if (command === "observations") return { observations: [
          { monitor_id: "monitor_1", endpoint: workspace === "/legacy" ? "other" : "shared" },
        ] };
        if (command === "pending") return { deliveries: [] };
        if (command === "tick") {
          calls.push(workspace);
          return { monitors: [{ monitor_id: "monitor_1", status_many: workspace !== "/legacy" }] };
        }
        assert.equal(command, "tick_batch");
        calls.push(args);
        return { items: [...args.items].reverse().map(item => ({ ...item, monitors: [
          { monitor_id: item.monitor_id, status_many: true, error: item.workspace === "/two" ? "fixture error" : null },
        ] })) };
      },
      async publishHealth(value) {
        health.push(value);
        if (value.last_observation_error) controller.abort();
      },
    });
  } finally { clearTimeout(timeout); }
  const batch = calls.find(call => call.endpoint === "shared");
  assert.ok(batch);
  assert.deepEqual(batch.items.map(item => item.workspace).sort(), ["/one", "/two"]);
  assert.equal(health.at(-1).scheduling.errors, 1);
  assert.match(JSON.stringify(health.at(-1).last_observation_error), /fixture error/u);
});

test("confirmed workspace batches keep their capability through local results until a live denial", async () => {
  const calls = [];
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 3000);
  const observations = ["monitor_1", "monitor_2"].map(monitor_id => ({ monitor_id, endpoint: "same" }));
  try {
    await runJobWorkerLoops({ intervalMs: 50, once: false }, controller.signal, {
      listWorkspaces: async () => [{ source_root: "/one" }],
      async runJson(command, workspace, args) {
        if (command === "observations") return { observations };
        if (command === "pending") return { deliveries: [] };
        calls.push(command);
        const monitors = observations.map(({ monitor_id }, i) => ({
          monitor_id, ...(calls.length === 3 ? { status_many: false } : i === 0 ? { status_many: true } : {}),
        }));
        if (calls.length === 4) controller.abort();
        if (command === "tick") return { monitors };
        return { items: args.items.map((item, i) => ({ ...item, monitors: [monitors[i]] })) };
      },
      async publishHealth() {},
    });
  } finally { clearTimeout(timeout); }
  assert.deepEqual(calls, ["tick", "tick_batch", "tick_batch", "tick"]);
});
