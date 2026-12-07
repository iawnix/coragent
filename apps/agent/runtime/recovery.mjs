import { integerPolicy } from "../platform/runtime-policy.mjs";

/** Retry process startup failures as well as crashes; one timer per session. */
export function createWorkerRecovery({ open, allowed, onFailure, onSuccess,
  env = process.env, schedule = setTimeout, cancel = clearTimeout }) {
  const maxAttempts = integerPolicy(env, "CORAGENT_WORKER_RESTART_MAX_ATTEMPTS", 0, 0);
  const maxDelay = integerPolicy(env, "CORAGENT_WORKER_RESTART_MAX_DELAY_MS", 60_000, 250);
  const attempts = new Map(), timers = new Map(), active = new Set(), deferred = new Map();
  let stopped = false;
  const enqueue = summary => {
    const key = `${summary.workspaceId}/${summary.id}`;
    if (stopped || !allowed(summary) || timers.has(key)) return;
    if (active.has(key)) { deferred.set(key, summary); return; }
    const attempt = (attempts.get(key) || 0) + 1;
    attempts.set(key, attempt);
    if (maxAttempts && attempt > maxAttempts) {
      onFailure(summary, Object.assign(new Error("Configured worker restart limit reached"), { code: "worker_restart_limit" }));
      return;
    }
    const timer = schedule(async () => {
      timers.delete(key);
      if (stopped || !allowed(summary)) return;
      active.add(key);
      let retry = false;
      try { await open(summary); onSuccess?.(summary); }
      catch (cause) { onFailure(summary, cause); retry = true; }
      finally {
        active.delete(key);
        const pending = deferred.get(key);
        deferred.delete(key);
        if (retry || pending) enqueue(pending || summary);
      }
    }, Math.min(maxDelay, 250 * 2 ** Math.min(attempt - 1, 20)));
    timer.unref?.();
    timers.set(key, timer);
  };
  return {
    schedule: enqueue,
    reset(key) { attempts.delete(key); },
    forget(key) { if (timers.has(key)) cancel(timers.get(key)); timers.delete(key); attempts.delete(key); deferred.delete(key); },
    stop() { stopped = true; for (const timer of timers.values()) cancel(timer); timers.clear(); deferred.clear(); },
    metrics() { return { pending: timers.size, active: active.size, max_attempts: maxAttempts, max_delay_ms: maxDelay }; },
  };
}
