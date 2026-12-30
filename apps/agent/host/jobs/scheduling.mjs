import { jobPolicy } from "../../platform/runtime-policy.mjs";
/** Interleave workspaces before applying the shared observation limits. */
export function interleaveWorkspaces(items) {
  const groups = new Map();
  for (const item of items) {
    if (!groups.has(item.workspace)) groups.set(item.workspace, []);
    groups.get(item.workspace).push(item);
  }
  const result = [];
  for (let index = 0; groups.size; index++) {
    for (const [workspace, rows] of groups) {
      result.push(rows[index]);
      if (index + 1 === rows.length) groups.delete(workspace);
    }
  }
  return result;
}

// Measure continuous running time on the Host, independent of cluster clock skew.
export function observationDelayMs(transport, state, elapsedMs, cancelling, fallback) {
  if (["succeeded", "failed", "cancelled", "timed_out"].includes(state)) return Infinity;
  if (transport !== "ssh" && transport !== "local") return fallback;
  const remote = transport === "ssh";
  if (cancelling || state === "submitted" || state === "created") return remote ? 3_000 : 2_000;
  if (state === "queued" || state === "held") return remote ? 30_000 : 5_000;
  if (state !== "running") return fallback;
  if (elapsedMs < 60_000) return remote ? 10_000 : 5_000;
  if (elapsedMs < 600_000) return remote ? 30_000 : 5_000;
  if (elapsedMs < 3_600_000) return remote ? 60_000 : 10_000;
  return remote ? 120_000 : 15_000;
}

/** Capacity counts observation requests; each request may carry several Jobs. */
export function createObservationScheduler({ observe, observeBatch, onResult, signal, intervalMs, canShareEndpoint = () => false,
  adaptive = false, concurrency = jobPolicy().concurrency, endpointConcurrency = concurrency, batchSize = 1, backoffMaxMs = 300_000, now = Date.now }) {
  const entries = new Map(), running = new Map(), endpoints = new Map();
  const operations = new Set();
  let queue = [], stopped = false, timer;
  const totals = { completed: 0, errors: 0, last_latency_ms: null, max_wait_ms: 0 };
  const keyOf = item => JSON.stringify([item.workspace, item.monitor_id]);
  const endpointOf = item => item.endpoint ?? item.platform;
  const finish = (entry, result, error) => {
    let healthy = false, monitor;
    try {
      monitor = onResult(entry.item, result, error);
      healthy = monitor !== false && !error;
    } finally {
      // Even a failing result consumer must release capacity and back off.
      entry.failures = healthy ? 0 : entry.failures + 1;
      if (!healthy) totals.errors++;
      totals.completed++;
      const finished = now();
      let delay = intervalMs;
      if (healthy) {
        entry.lastObserved = finished;
        if (adaptive && monitor?.state && Number.isFinite(intervalMs)) {
          if (entry.state !== monitor.state) {
            entry.state = monitor.state;
            entry.since = finished;
          }
          delay = observationDelayMs(entry.item.transport, entry.state, finished - entry.since,
            entry.item.cancelling || monitor.cancelling, intervalMs);
        }
      }
      entry.due = finished + (healthy ? delay : Math.max(intervalMs,
        Math.min(backoffMaxMs, intervalMs * 2 ** Math.min(entry.failures, 20))));
    }
  };
  const pump = () => {
    clearTimeout(timer);
    while (!stopped && !signal.aborted && operations.size < concurrency) {
      const started = now();
      const firstKey = queue.find(key => {
        const entry = entries.get(key);
        return entry.due <= started && !running.has(key)
          && (endpoints.get(endpointOf(entry.item)) || 0) < endpointConcurrency;
      });
      if (firstKey === undefined) break;
      const first = entries.get(firstKey), endpoint = endpointOf(first.item);
      const keys = [firstKey];
      if (observeBatch && batchSize > 1) {
        const share = first.item.endpoint && canShareEndpoint(endpoint);
        const windowMs = share && Number.isFinite(intervalMs) ? Math.min(250, intervalMs / 20) : 0;
        // Fill spare capacity with early polls only after all due work, including retries.
        const early = [];
        for (const key of queue) {
          if (key === firstKey || running.has(key)) continue;
          const entry = entries.get(key);
          if (endpointOf(entry.item) !== endpoint) continue;
          if (entry.item.workspace !== first.item.workspace && !(share && entry.item.endpoint === endpoint)) continue;
          if (entry.due <= started) keys.push(key);
          else if (!entry.failures && entry.due <= started + windowMs && early.length < batchSize - 1) early.push(key);
          if (keys.length === batchSize) break;
        }
        keys.push(...early.slice(0, batchSize - keys.length));
      }
      const selected = new Set(keys);
      queue = [...queue.filter(key => !selected.has(key)), ...keys];
      const batch = keys.map(key => entries.get(key));
      for (const [i, entry] of batch.entries()) {
        totals.max_wait_ms = Math.max(totals.max_wait_ms, started - entry.due);
        running.set(keys[i], entry);
      }
      endpoints.set(endpoint, (endpoints.get(endpoint) || 0) + 1);
      const operation = Promise.resolve().then(() => observeBatch
        ? observeBatch(batch.map(entry => entry.item)) : observe(first.item)).then(
        result => { for (const entry of batch) { try { finish(entry, result, null); } catch { /* Failed consumer is backed off. */ } } },
        error => { for (const entry of batch) { try { finish(entry, null, error); } catch { /* Failed consumer is backed off. */ } } },
      ).finally(() => {
        totals.last_latency_ms = now() - started;
        for (const key of keys) running.delete(key);
        if (endpoints.get(endpoint) === 1) endpoints.delete(endpoint);
        else endpoints.set(endpoint, endpoints.get(endpoint) - 1);
        operations.delete(operation);
        pump();
      });
      // Callback failure must not cause an unhandled rejection.
      operation.catch(() => {});
      operations.add(operation);
    }
    if (!stopped && !signal.aborted && operations.size < concurrency) {
      const next = queue.map(key => entries.get(key)).filter(entry => !running.has(keyOf(entry.item))
        && (endpoints.get(endpointOf(entry.item)) || 0) < endpointConcurrency)
        .reduce((due, entry) => Math.min(due, entry.due), Infinity);
      if (Number.isFinite(next)) {
        timer = setTimeout(pump, Math.max(1, Math.min(2_147_483_647, next - now())));
        timer.unref?.();
      }
    }
  };
  const stop = () => { stopped = true; clearTimeout(timer); };
  signal.addEventListener("abort", stop, { once: true });
  return {
    update(items) {
      const ordered = interleaveWorkspaces(items);
      const keys = new Set(ordered.map(keyOf));
      for (const key of entries.keys()) if (!keys.has(key)) entries.delete(key);
      queue = queue.filter(key => keys.has(key));
      for (const item of ordered) {
        const key = keyOf(item);
        const entry = entries.get(key);
        if (entry) {
          if (adaptive && item.cancelling && !entry.item.cancelling && !entry.failures) entry.due = now();
          entry.item = item;
        } else { entries.set(key, { item, due: now(), failures: 0, lastObserved: now() }); queue.push(key); }
      }
      queue = interleaveWorkspaces(queue.map(key => entries.get(key).item)).map(keyOf);
      pump();
    },
    metrics() {
      const waiting = [...entries].filter(([key]) => !running.has(key)).map(([, entry]) => entry);
      return { ...totals, concurrency, endpoint_concurrency: endpointConcurrency, batch_size: batchSize,
        running_requests: operations.size, running_jobs: running.size, total_jobs: entries.size,
        queued_jobs: waiting.filter(entry => entry.due <= now()).length,
        backoff_jobs: waiting.filter(entry => entry.failures && entry.due > now()).length,
        oldest_wait_ms: waiting.reduce((age, entry) => Math.max(age, now() - entry.due), 0),
        oldest_observation_age_ms: [...entries.values()].reduce((age, entry) => Math.max(age, now() - entry.lastObserved), 0) };
    },
    async drain() { while (operations.size) await Promise.allSettled([...operations]); },
    stop() { stop(); signal.removeEventListener("abort", stop); },
  };
}

export async function mapConcurrent(items, concurrency, operation) {
  let index = 0;
  const results = new Array(items.length);
  await Promise.all(Array.from({ length: Math.min(items.length, concurrency) }, async () => {
    while (index < items.length) {
      const current = index++;
      results[current] = await operation(items[current]);
    }
  }));
  return results;
}

/** A pending first batch keeps later batches of that session out of admission. */
export function firstSessionBatches(deliveries) {
  const sessions = new Map();
  for (const delivery of deliveries) {
    if (!sessions.has(delivery.session_id)) sessions.set(delivery.session_id, []);
    const batch = sessions.get(delivery.session_id);
    if (!batch.length || batch[0].request_id === delivery.request_id) batch.push(delivery);
  }
  return [...sessions.values()];
}
