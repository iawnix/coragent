import { integerPolicy } from "../platform/runtime-policy.mjs";

export function parseRetryAfterMs(header, now = Date.now) {
  if (typeof header !== "string" || !header.trim()) return null;
  const trimmed = header.trim();
  if (/^\d+(?:\.\d+)?$/u.test(trimmed)) return Math.max(0, Math.round(Number(trimmed) * 1000));
  const dateMs = Date.parse(trimmed);
  if (Number.isFinite(dateMs)) return Math.max(0, dateMs - now());
  return null;
}

export function isStandardRateLimitStatus(status) {
  return status === 429 || status === 503 || status === 529;
}

function abortError(reason) {
  if (reason instanceof Error) return reason;
  if (reason !== undefined) return Object.assign(new Error(String(reason)), { name: "AbortError", code: "aborted", cause: reason });
  return Object.assign(new Error("The operation was aborted"), { name: "AbortError", code: "aborted" });
}

/**
 * Host-owned global concurrency gate and per-provider rate-limit cooldown.
 * Prevents dozens of concurrent SessionWorkers from stampeding the same model
 * provider on wakeup or retry storms.
 */
export function createGlobalModelGate({
  maxConcurrent = integerPolicy(process.env, "CORAGENT_MAX_CONCURRENT_MODEL_TURNS", 4, 0),
  cooldownBaseMs = integerPolicy(process.env, "CORAGENT_PROVIDER_COOLDOWN_BASE_MS", 5_000, 100),
  cooldownMaxMs = integerPolicy(process.env, "CORAGENT_PROVIDER_COOLDOWN_MAX_MS", 120_000, 100),
  now = Date.now,
} = {}) {
  let nextLeaseId = 0;
  let stopped = false;
  const leases = new Map();
  const waiters = [];
  const providers = new Map();
  const cooldownTimers = new Map();

  const providerState = (provider) => {
    const key = String(provider || "default");
    let state = providers.get(key);
    if (!state) {
      state = { backoffLevel: 0, cooldownUntil: 0, rateLimitEpoch: 0 };
      providers.set(key, state);
    }
    return { key, state };
  };

  const clearCooldownTimer = (key) => {
    const existing = cooldownTimers.get(key);
    if (!existing) return;
    clearTimeout(existing);
    cooldownTimers.delete(key);
  };

  const scheduleCooldownWake = (key, until) => {
    clearCooldownTimer(key);
    if (stopped) return;
    const wait = until - now();
    if (wait <= 0) return;
    const timer = setTimeout(() => {
      cooldownTimers.delete(key);
      pump();
    }, Math.min(2_147_483_647, wait));
    timer.unref();
    cooldownTimers.set(key, timer);
  };

  const grant = (provider, model, sessionKey, state, acquireId = null) => {
    const leaseId = `lease_${++nextLeaseId}`;
    leases.set(leaseId, {
      leaseId,
      acquireId,
      provider,
      model,
      sessionKey,
      acquiredAt: now(),
      rateLimitEpoch: state.rateLimitEpoch,
    });
    return { lease_id: leaseId };
  };

  const pump = () => {
    if (stopped) return;
    const currentTime = now();
    let index = 0;
    while (index < waiters.length) {
      if (maxConcurrent > 0 && leases.size >= maxConcurrent) break;
      const waiter = waiters[index];
      const { key, state } = providerState(waiter.provider);
      if (state.cooldownUntil > currentTime) {
        scheduleCooldownWake(key, state.cooldownUntil);
        index += 1;
        continue;
      }
      waiters.splice(index, 1);
      waiter.cleanup?.();
      waiter.resolve(grant(key, waiter.model, waiter.sessionKey, state, waiter.acquireId));
    }
  };

  function acquire({ provider = "default", model = null, sessionKey = "unknown", acquireId = null, signal = null } = {}) {
    if (stopped) return Promise.reject(Object.assign(new Error("Model gate is closed"), { code: "model_gate_closed" }));
    if (signal?.aborted) return Promise.reject(abortError(signal.reason));
    const { key, state } = providerState(provider);
    const currentTime = now();
    if ((maxConcurrent === 0 || leases.size < maxConcurrent) && state.cooldownUntil <= currentTime) {
      return Promise.resolve(grant(key, model, sessionKey, state, acquireId));
    }
    if (state.cooldownUntil > currentTime) scheduleCooldownWake(key, state.cooldownUntil);
    return new Promise((resolve, reject) => {
      const waiter = { acquireId, provider: key, model, sessionKey, resolve, reject, cleanup: null };
      if (signal) {
        const onAbort = () => {
          const idx = waiters.indexOf(waiter);
          if (idx >= 0) waiters.splice(idx, 1);
          waiter.cleanup = null;
          reject(abortError(signal.reason));
        };
        signal.addEventListener("abort", onAbort, { once: true });
        waiter.cleanup = () => {
          signal.removeEventListener("abort", onAbort);
          waiter.cleanup = null;
        };
      }
      waiters.push(waiter);
    });
  }

  function cancel({ acquireId, sessionKey = null } = {}) {
    if (!acquireId) return { cancelled: false, released: false };
    const idx = waiters.findIndex(w => w.acquireId === acquireId && (sessionKey === null || w.sessionKey === sessionKey));
    if (idx >= 0) {
      const [removed] = waiters.splice(idx, 1);
      removed.cleanup?.();
      removed.reject(abortError());
      return { cancelled: true, released: false };
    }
    for (const [leaseId, lease] of leases.entries()) {
      if (lease.acquireId === acquireId && (sessionKey === null || lease.sessionKey === sessionKey)) {
        leases.delete(leaseId);
        pump();
        return { cancelled: true, released: true };
      }
    }
    return { cancelled: false, released: false };
  }

  function release({ leaseId, provider, rateLimited = false, retryAfterMs = null, succeeded = true } = {}) {
    const existing = leaseId ? leases.get(leaseId) : null;
    if (existing) leases.delete(leaseId);
    const providerKey = existing?.provider ?? (provider ? String(provider) : null);
    if (providerKey) {
      const { key, state } = providerState(providerKey);
      if (rateLimited) {
        state.rateLimitEpoch += 1;
        state.backoffLevel = Math.min(state.backoffLevel + 1, 10);
        const computed = Math.min(cooldownMaxMs, cooldownBaseMs * 2 ** (state.backoffLevel - 1));
        const waitMs = retryAfterMs !== null && Number.isFinite(retryAfterMs)
          ? Math.min(cooldownMaxMs, Math.max(cooldownBaseMs, retryAfterMs))
          : computed;
        state.cooldownUntil = Math.max(state.cooldownUntil, now() + waitMs);
        scheduleCooldownWake(key, state.cooldownUntil);
      } else if (existing && succeeded) {
        // Only a successful request issued after the latest rate-limit epoch
        // (and after any active cooldown expired) proves recovery.
        if (existing.rateLimitEpoch === state.rateLimitEpoch && state.cooldownUntil <= now()) {
          state.backoffLevel = 0;
          state.cooldownUntil = 0;
          clearCooldownTimer(key);
        }
      }
    }
    pump();
    return { released: Boolean(existing) };
  }

  function releaseSession(sessionKey) {
    let released = 0;
    for (const [leaseId, lease] of [...leases.entries()]) {
      if (lease.sessionKey === sessionKey) {
        leases.delete(leaseId);
        released += 1;
      }
    }
    for (let index = waiters.length - 1; index >= 0; index -= 1) {
      if (waiters[index].sessionKey === sessionKey) {
        const [removed] = waiters.splice(index, 1);
        removed.cleanup?.();
        removed.reject(Object.assign(new Error("Session worker closed while waiting for model gate"), { code: "worker_unavailable" }));
      }
    }
    pump();
    return released;
  }

  function metrics() {
    const currentTime = now();
    const activeCooldowns = {};
    for (const [key, state] of providers) {
      if (state.cooldownUntil > currentTime || state.backoffLevel > 0) {
        activeCooldowns[key] = {
          backoff_level: state.backoffLevel,
          cooldown_remaining_ms: Math.max(0, state.cooldownUntil - currentTime),
          cooldown_until: state.cooldownUntil > currentTime ? new Date(state.cooldownUntil).toISOString() : null,
        };
      }
    }
    return {
      max_concurrent: maxConcurrent,
      in_flight: leases.size,
      queued: waiters.length,
      providers: activeCooldowns,
    };
  }

  function close() {
    stopped = true;
    for (const timer of cooldownTimers.values()) clearTimeout(timer);
    cooldownTimers.clear();
    leases.clear();
    while (waiters.length) {
      const removed = waiters.shift();
      removed.cleanup?.();
      removed.reject(Object.assign(new Error("Model gate is closed"), { code: "model_gate_closed" }));
    }
  }

  return { acquire, cancel, release, releaseSession, metrics, close };
}

/**
 * Wrap a Pi ModelRuntime so every outbound HTTP model call acquires a lease
 * from the Host's global model gate and reports rate-limit signals on release.
 */
export function wrapModelRuntimeWithGate(models, gate) {
  if (!gate) return models;
  let nextAcquireSeq = 0;
  function gatedStream(model, context, options = {}) {
    const baseFetch = options.fetch ?? globalThis.fetch;
    return models.streamSimple(model, context, {
      ...options,
      async fetch(url, init) {
        const signal = init?.signal;
        if (signal?.aborted) throw abortError(signal.reason);
        const acquireId = `acq_${++nextAcquireSeq}_${Math.random().toString(36).slice(2, 10)}`;
        const acquirePromise = Promise.resolve(gate.acquire({ provider: model.provider, model: model.id, acquireId }));
        let leaseId;
        if (signal) {
          let settled = false;
          let abortedWhileWaiting = false;
          leaseId = await new Promise((resolve, reject) => {
            const onAbort = () => {
              if (settled) return;
              settled = true;
              abortedWhileWaiting = true;
              void Promise.resolve(gate.cancel?.({ acquireId })).catch(() => {});
              reject(abortError(signal.reason));
            };
            signal.addEventListener("abort", onAbort, { once: true });
            acquirePromise.then(
              result => {
                signal.removeEventListener("abort", onAbort);
                if (settled || abortedWhileWaiting) {
                  if (result?.lease_id) {
                    void Promise.resolve(gate.release({
                      leaseId: result.lease_id,
                      provider: model.provider,
                      rateLimited: false,
                      succeeded: false,
                    })).catch(() => {});
                  }
                  return;
                }
                settled = true;
                resolve(result.lease_id);
              },
              error => {
                signal.removeEventListener("abort", onAbort);
                if (settled) return;
                settled = true;
                reject(error);
              },
            );
          });
        } else {
          ({ lease_id: leaseId } = await acquirePromise);
        }
        let released = false;
        const releaseOnce = (rateLimited = false, retryAfterMs = null, succeeded = true) => {
          if (released) return;
          released = true;
          void Promise.resolve(gate.release({
            leaseId,
            provider: model.provider,
            rateLimited,
            retryAfterMs,
            succeeded,
          })).catch(() => {});
        };
        if (signal?.aborted) {
          releaseOnce(false, null, false);
          throw abortError(signal.reason);
        }
        let response;
        try {
          response = await baseFetch(url, init);
        } catch (error) {
          releaseOnce(false, null, false);
          throw error;
        }
        const retryAfterMs = parseRetryAfterMs(response.headers?.get?.("retry-after") ?? null);
        if (!response.ok) {
          releaseOnce(isStandardRateLimitStatus(response.status), retryAfterMs, false);
          return response;
        }
        if (!response.body) {
          releaseOnce(false, null, true);
          return response;
        }
        const reader = response.body.getReader();
        const body = new ReadableStream({
          async pull(controller) {
            try {
              const { done, value } = await reader.read();
              if (done) {
                releaseOnce(false, null, true);
                controller.close();
                reader.releaseLock();
              } else {
                controller.enqueue(value);
              }
            } catch (error) {
              releaseOnce(false, null, false);
              controller.error(error);
            }
          },
          async cancel(reason) {
            releaseOnce(false, null, false);
            await reader.cancel(reason);
          },
        });
        return new Response(body, { status: response.status, statusText: response.statusText, headers: response.headers });
      },
    });
  }
  return new Proxy(models, {
    get(target, key) {
      if (key === "streamSimple") return (model, context, options) => gatedStream(model, context, options);
      if (key === "completeSimple") return (model, context, options) => gatedStream(model, context, options).result();
      const value = Reflect.get(target, key, target);
      return typeof value === "function" ? value.bind(target) : value;
    },
  });
}
