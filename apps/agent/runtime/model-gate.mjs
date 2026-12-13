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
      state = { backoffLevel: 0, cooldownUntil: 0 };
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

  const grant = (provider, model, sessionKey) => {
    const leaseId = `lease_${++nextLeaseId}`;
    leases.set(leaseId, { leaseId, provider, model, sessionKey, acquiredAt: now() });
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
      waiter.resolve(grant(key, waiter.model, waiter.sessionKey));
    }
  };

  function acquire({ provider = "default", model = null, sessionKey = "unknown" } = {}) {
    if (stopped) return Promise.reject(Object.assign(new Error("Model gate is closed"), { code: "model_gate_closed" }));
    const { key, state } = providerState(provider);
    const currentTime = now();
    if ((maxConcurrent === 0 || leases.size < maxConcurrent) && state.cooldownUntil <= currentTime) {
      return Promise.resolve(grant(key, model, sessionKey));
    }
    if (state.cooldownUntil > currentTime) scheduleCooldownWake(key, state.cooldownUntil);
    return new Promise((resolve, reject) => {
      waiters.push({ provider: key, model, sessionKey, resolve, reject });
    });
  }

  function release({ leaseId, provider, rateLimited = false, retryAfterMs = null } = {}) {
    const existing = leaseId ? leases.get(leaseId) : null;
    if (existing) leases.delete(leaseId);
    const providerKey = existing?.provider ?? (provider ? String(provider) : null);
    if (providerKey) {
      const { key, state } = providerState(providerKey);
      if (rateLimited) {
        state.backoffLevel = Math.min(state.backoffLevel + 1, 10);
        const computed = Math.min(cooldownMaxMs, cooldownBaseMs * 2 ** (state.backoffLevel - 1));
        const waitMs = retryAfterMs !== null && Number.isFinite(retryAfterMs)
          ? Math.min(cooldownMaxMs, Math.max(cooldownBaseMs, retryAfterMs))
          : computed;
        state.cooldownUntil = Math.max(state.cooldownUntil, now() + waitMs);
        scheduleCooldownWake(key, state.cooldownUntil);
      } else if (existing) {
        state.backoffLevel = 0;
        state.cooldownUntil = 0;
        clearCooldownTimer(key);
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
      waiters.shift().reject(Object.assign(new Error("Model gate is closed"), { code: "model_gate_closed" }));
    }
  }

  return { acquire, release, releaseSession, metrics, close };
}

/**
 * Wrap a Pi ModelRuntime so every outbound HTTP model call acquires a lease
 * from the Host's global model gate and reports rate-limit signals on release.
 */
export function wrapModelRuntimeWithGate(models, gate) {
  if (!gate) return models;
  function gatedStream(model, context, options = {}) {
    const baseFetch = options.fetch ?? globalThis.fetch;
    return models.streamSimple(model, context, {
      ...options,
      async fetch(url, init) {
        const { lease_id: leaseId } = await gate.acquire({ provider: model.provider, model: model.id });
        let released = false;
        const releaseOnce = (rateLimited = false, retryAfterMs = null) => {
          if (released) return;
          released = true;
          void gate.release({ leaseId, provider: model.provider, rateLimited, retryAfterMs }).catch(() => {});
        };
        if (init?.signal?.aborted) {
          releaseOnce(false, null);
          throw init.signal.reason ?? new Error("aborted");
        }
        let response;
        try {
          response = await baseFetch(url, init);
        } catch (error) {
          releaseOnce(false, null);
          throw error;
        }
        const retryAfterMs = parseRetryAfterMs(response.headers?.get?.("retry-after") ?? null);
        if (!response.ok) {
          releaseOnce(isStandardRateLimitStatus(response.status), retryAfterMs);
          return response;
        }
        if (!response.body) {
          releaseOnce(false, null);
          return response;
        }
        const reader = response.body.getReader();
        const body = new ReadableStream({
          async pull(controller) {
            try {
              const { done, value } = await reader.read();
              if (done) {
                releaseOnce(false, null);
                controller.close();
                reader.releaseLock();
              } else {
                controller.enqueue(value);
              }
            } catch (error) {
              releaseOnce(false, null);
              controller.error(error);
            }
          },
          async cancel(reason) {
            releaseOnce(false, null);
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
