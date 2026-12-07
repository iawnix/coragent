import { availableParallelism } from "node:os";

export function integerPolicy(env, name, fallback, minimum = 1, maximum = 2_147_483_647) {
  const raw = env[name];
  if (raw === undefined) return fallback;
  const text = typeof raw === "string" ? raw : String(raw);
  if (!/^(?:0|[1-9]\d*)$/u.test(text)) {
    throw new Error(`${name} must be an integer between ${minimum} and ${maximum}`);
  }
  const value = Number(text);
  if (!Number.isSafeInteger(value) || value < minimum || value > maximum) {
    throw new Error(`${name} must be an integer between ${minimum} and ${maximum}`);
  }
  return value;
}

export function jobPolicy(env = process.env) {
  const concurrency = integerPolicy(env, "CORAGENT_JOB_CONCURRENCY", Math.max(4, Math.min(32, availableParallelism())));
  return {
    concurrency,
    endpointConcurrency: integerPolicy(env, "CORAGENT_JOB_ENDPOINT_CONCURRENCY", concurrency),
    inventoryConcurrency: integerPolicy(env, "CORAGENT_JOB_INVENTORY_CONCURRENCY", 4),
    deliveryConcurrency: integerPolicy(env, "CORAGENT_JOB_DELIVERY_CONCURRENCY", 4),
    batchSize: integerPolicy(env, "CORAGENT_JOB_BATCH_SIZE", 64, 1, 256),
    observationTimeoutSeconds: integerPolicy(env, "CORAGENT_JOB_OBSERVATION_TIMEOUT_SECONDS", 0, 0, 2_147_478),
    backoffMaxMs: integerPolicy(env, "CORAGENT_JOB_BACKOFF_MAX_MS", 300_000),
  };
}
