import assert from "node:assert/strict";
import { test } from "node:test";
import {
  createGlobalModelGate,
  isStandardRateLimitStatus,
  parseRetryAfterMs,
  wrapModelRuntimeWithGate,
} from "../../../apps/agent/runtime/model-gate.mjs";

test("global model gate bounds concurrency and releases leases when a session disconnects", async () => {
  const gate = createGlobalModelGate({ maxConcurrent: 2, cooldownBaseMs: 100, cooldownMaxMs: 1000 });
  try {
    const first = await gate.acquire({ provider: "openai", sessionKey: "w/s1" });
    const second = await gate.acquire({ provider: "openai", sessionKey: "w/s2" });
    let thirdGranted = false;
    const thirdPromise = gate.acquire({ provider: "openai", sessionKey: "w/s3" }).then(lease => {
      thirdGranted = true;
      return lease;
    });
    const fourthPromise = gate.acquire({ provider: "openai", sessionKey: "w/s2" });
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(thirdGranted, false);
    assert.equal(gate.metrics().in_flight, 2);
    assert.equal(gate.metrics().queued, 2);

    // Disconnecting s2 releases its active lease AND cancels its queued waiter, immediately waking s3.
    const released = gate.releaseSession("w/s2");
    assert.equal(released, 1);
    await assert.rejects(fourthPromise, { code: "worker_unavailable" });
    const third = await thirdPromise;
    assert.equal(thirdGranted, true);
    assert.equal(gate.metrics().in_flight, 2);

    gate.release({ leaseId: first.lease_id });
    gate.release({ leaseId: third.lease_id });
    assert.equal(gate.metrics().in_flight, 0);
  } finally {
    gate.close();
  }
});

test("provider rate-limit cooldown pauses only the affected provider and resets after clean completion", async () => {
  let clock = 10_000;
  const gate = createGlobalModelGate({ maxConcurrent: 4, cooldownBaseMs: 200, cooldownMaxMs: 1000, now: () => clock });
  try {
    const a = await gate.acquire({ provider: "provA", sessionKey: "w/s1" });
    gate.release({ leaseId: a.lease_id, rateLimited: true });
    assert.equal(gate.metrics().providers.provA.backoff_level, 1);
    assert.equal(gate.metrics().providers.provA.cooldown_remaining_ms, 200);

    // Other provider is unaffected by provA's cooldown.
    const b = await gate.acquire({ provider: "provB", sessionKey: "w/s2" });
    assert.ok(b.lease_id);
    gate.release({ leaseId: b.lease_id });

    // provA waits until cooldown expires, then resets backoff after clean release.
    let resumed = false;
    const waiting = gate.acquire({ provider: "provA", sessionKey: "w/s1" }).then(lease => {
      resumed = true;
      return lease;
    });
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(resumed, false);

    clock += 250;
    const realGate = createGlobalModelGate({ maxConcurrent: 4, cooldownBaseMs: 30, cooldownMaxMs: 200 });
    try {
      const r1 = await realGate.acquire({ provider: "provA", sessionKey: "w/s1" });
      realGate.release({ leaseId: r1.lease_id, rateLimited: true });
      const started = Date.now();
      const r2 = await realGate.acquire({ provider: "provA", sessionKey: "w/s2" });
      assert.ok(Date.now() - started >= 20);
      realGate.release({ leaseId: r2.lease_id, rateLimited: false });
      assert.deepEqual(realGate.metrics().providers, {});
    } finally {
      realGate.close();
    }
    gate.releaseSession("w/s1");
    await assert.rejects(waiting, { code: "worker_unavailable" });
  } finally {
    gate.close();
  }
});

test("standard HTTP rate-limit signal checks status codes and Retry-After without vendor prose matching", () => {
  assert.equal(isStandardRateLimitStatus(429), true);
  assert.equal(isStandardRateLimitStatus(503), true);
  assert.equal(isStandardRateLimitStatus(529), true);
  assert.equal(isStandardRateLimitStatus(400), false);
  assert.equal(isStandardRateLimitStatus(403), false);
  assert.equal(isStandardRateLimitStatus(500), false);
  assert.equal(parseRetryAfterMs("3"), 3000);
});

test("wrapModelRuntimeWithGate holds lease through streaming response and reports standard HTTP 429/503", async () => {
  const events = [];
  const gate = {
    async acquire(params) { events.push(["acquire", params.provider]); return { lease_id: "L1" }; },
    async release(params) { events.push(["release", params.leaseId, params.rateLimited, params.retryAfterMs]); return { released: true }; },
  };
  const fakeRuntime = {
    streamSimple(model, _context, options) {
      return {
        async result() {
          const response = await options.fetch("http://mock", {});
          return response.text();
        },
      };
    },
  };
  const wrapped = wrapModelRuntimeWithGate(fakeRuntime, gate);
  const encoder = new TextEncoder();
  const okText = await wrapped.streamSimple({ provider: "p1", id: "m1" }, {}, {
    async fetch() {
      return new Response(new ReadableStream({
        start(controller) {
          controller.enqueue(encoder.encode("hello"));
          controller.close();
        },
      }), { status: 200 });
    },
  }).result();
  assert.equal(okText, "hello");
  assert.deepEqual(events, [["acquire", "p1"], ["release", "L1", false, null]]);

  events.length = 0;
  await wrapped.streamSimple({ provider: "p1", id: "m1" }, {}, {
    async fetch() {
      return new Response("overloaded", { status: 429, headers: { "retry-after": "2" } });
    },
  }).result();
  assert.deepEqual(events, [["acquire", "p1"], ["release", "L1", true, 2000]]);
});

test("R04: queued model-gate acquire cancels cleanly on AbortSignal without leaking waiters or leases", async () => {
  const gate = createGlobalModelGate({ maxConcurrent: 1, cooldownBaseMs: 100, cooldownMaxMs: 1000 });
  const fakeRuntime = {
    streamSimple(model, _context, options) {
      return {
        async result() {
          const response = await options.fetch("http://mock", { signal: options.signal });
          return response.text();
        },
      };
    },
  };
  const wrapped = wrapModelRuntimeWithGate(fakeRuntime, gate);
  try {
    // Pre-aborted signal rejects before contacting gate or fetch.
    const preAborted = new AbortController();
    preAborted.abort(new Error("already_aborted"));
    let fetchCalled = 0;
    await assert.rejects(
      wrapped.streamSimple({ provider: "p1", id: "m1" }, {}, {
        signal: preAborted.signal,
        async fetch() { fetchCalled += 1; return new Response("ok"); },
      }).result(),
      /already_aborted/,
    );
    assert.equal(fetchCalled, 0);
    assert.equal(gate.metrics().in_flight, 0);
    assert.equal(gate.metrics().queued, 0);

    // Fill the single concurrency slot, then enqueue a second request and abort it while queued.
    const first = await gate.acquire({ provider: "p1", sessionKey: "w/s1" });
    const queuedController = new AbortController();
    const secondPromise = wrapped.streamSimple({ provider: "p1", id: "m1" }, {}, {
      signal: queuedController.signal,
      async fetch() { fetchCalled += 1; return new Response("should_not_run"); },
    }).result();
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(gate.metrics().in_flight, 1);
    assert.equal(gate.metrics().queued, 1);

    queuedController.abort(new Error("user_cancelled"));
    await assert.rejects(secondPromise, /user_cancelled/);
    assert.equal(fetchCalled, 0);
    assert.equal(gate.metrics().queued, 0);
    assert.equal(gate.metrics().in_flight, 1);

    // Grant/cancel race: cancelling an acquireId that was already granted releases its lease cleanly.
    gate.release({ leaseId: first.lease_id });
    const raced = await gate.acquire({ provider: "p1", sessionKey: "w/s1", acquireId: "acq_race_1" });
    assert.ok(raced.lease_id);
    assert.equal(gate.metrics().in_flight, 1);
    const cancelResult = gate.cancel({ acquireId: "acq_race_1", sessionKey: "w/s1" });
    assert.deepEqual(cancelResult, { cancelled: true, released: true });
    assert.equal(gate.metrics().in_flight, 0);
  } finally {
    gate.close();
  }
});

test("R05: concurrent older success cannot clear newer rate-limit cooldown, while post-cooldown success resets backoff", async () => {
  let clock = 50_000;
  const gate = createGlobalModelGate({ maxConcurrent: 4, cooldownBaseMs: 500, cooldownMaxMs: 10_000, now: () => clock });
  try {
    const a = await gate.acquire({ provider: "provA", sessionKey: "w/s1" });
    const b = await gate.acquire({ provider: "provA", sessionKey: "w/s2" });

    // A receives 429 with 10s Retry-After; B (started before the 429) completes cleanly right after.
    gate.release({ leaseId: a.lease_id, rateLimited: true, retryAfterMs: 10_000 });
    assert.equal(gate.metrics().providers.provA.backoff_level, 1);
    assert.equal(gate.metrics().providers.provA.cooldown_remaining_ms, 10_000);

    gate.release({ leaseId: b.lease_id, rateLimited: false, succeeded: true });
    // Cooldown and backoff MUST remain intact!
    assert.equal(gate.metrics().providers.provA.backoff_level, 1);
    assert.equal(gate.metrics().providers.provA.cooldown_remaining_ms, 10_000);

    // Non-success release after cooldown expires does NOT reset backoff.
    clock += 10_001;
    const c = await gate.acquire({ provider: "provA", sessionKey: "w/s3" });
    gate.release({ leaseId: c.lease_id, rateLimited: false, succeeded: false });
    assert.equal(gate.metrics().providers.provA.backoff_level, 1);

    // Clean success acquired after the rate-limit epoch & cooldown expiration DOES reset backoff.
    const d = await gate.acquire({ provider: "provA", sessionKey: "w/s4" });
    gate.release({ leaseId: d.lease_id, rateLimited: false, succeeded: true });
    assert.deepEqual(gate.metrics().providers, {});
  } finally {
    gate.close();
  }
});
