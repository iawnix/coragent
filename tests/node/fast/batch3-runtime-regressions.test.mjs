import assert from "node:assert/strict";
import test from "node:test";
import { createHostSessions } from "../../../apps/agent/host/sessions.mjs";
import { createWebSocketForwarder } from "../../../packages/link/backpressure.mjs";

test("session/read does not register event consumers and detach/close prunes history", async () => {
  let emit;
  let snapshotCalls = 0;
  const session = { workspace_id: "ws-1", session_id: "s-1", online: true };
  const snapshot = { messages: [{ role: "user", content: "hi" }], is_streaming: false, turn_id: null, model: null };
  const clients = new Set();
  const sessions = createHostSessions({
    sessionBackend: {
      setEventHandler(handler) { emit = handler; },
      async readSession() { return { session, snapshot }; },
    },
    workspace: async () => "/tmp/ws-1",
    deduplicate: async (_m, _id, _p, fn) => fn(),
    clients,
    epoch: "epoch-1",
    jobToken: "tok",
  });

  const clientA = { subscriptions: new Set(), peer: { notify() {}, close() {} } };
  clients.add(clientA);

  // 1. session/read must NOT activate event history recording.
  await sessions.handle(clientA, "session/read", { workspace_id: "ws-1", session_id: "s-1" });
  emit({ workspace_id: "ws-1", session_id: "s-1", session, getSnapshot: () => { snapshotCalls++; return snapshot; }, event: null });
  assert.equal(snapshotCalls, 0, "session/read must not keep computing snapshots for background events");

  // 2. session/attach activates event history recording, and detach clears it.
  await sessions.handle(clientA, "session/attach", { workspace_id: "ws-1", session_id: "s-1" });
  emit({ workspace_id: "ws-1", session_id: "s-1", session, getSnapshot: () => { snapshotCalls++; return snapshot; }, event: { type: "delta" } });
  assert.equal(snapshotCalls, 1);

  await sessions.handle(clientA, "session/detach", { workspace_id: "ws-1", session_id: "s-1" });
  emit({ workspace_id: "ws-1", session_id: "s-1", session, getSnapshot: () => { snapshotCalls++; return snapshot; }, event: { type: "delta" } });
  assert.equal(snapshotCalls, 1, "detach must stop recording snapshot history when no consumers remain");

  // 3. client disconnect clears consumers too.
  await sessions.handle(clientA, "session/attach", { workspace_id: "ws-1", session_id: "s-1" });
  clients.delete(clientA);
  sessions.onClientClose(clientA);
  emit({ workspace_id: "ws-1", session_id: "s-1", session, getSnapshot: () => { snapshotCalls++; return snapshot; }, event: { type: "delta" } });
  assert.equal(snapshotCalls, 1, "closing the last client must stop recording snapshot history");
});

test("createWebSocketForwarder separates encode/send errors from backpressure overflow", () => {
  let overflows = 0;
  let errors = 0;
  const target = { OPEN: 1, readyState: 1, bufferedAmount: 0 };
  const encodeFail = createWebSocketForwarder({
    source: null,
    target,
    encode: () => { throw new Error("malformed frame"); },
    send: () => {},
    onOverflow: () => { overflows++; },
    onError: () => { errors++; },
  });
  assert.throws(() => encodeFail.enqueue(Uint8Array.of(1)), /malformed frame/);
  assert.equal(overflows, 0);
  assert.equal(errors, 0);

  const sendFail = createWebSocketForwarder({
    source: null,
    target,
    send: () => { throw new Error("socket write failed"); },
    onOverflow: () => { overflows++; },
    onError: () => { errors++; },
  });
  assert.equal(sendFail.enqueue(Uint8Array.of(1)), false);
  assert.equal(overflows, 0);
  assert.equal(errors, 1);
});
