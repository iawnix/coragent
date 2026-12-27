/** Execution recovery policy, independent of research methods and evidence counts. */
export function taskRecoveryPolicy(env = process.env) {
  const integer = (name, fallback, minimum) => {
    const value = env[name] === undefined ? fallback : Number(env[name]);
    if (!Number.isSafeInteger(value) || value < minimum || env[name] === "") throw new Error(`${name} must be an integer >= ${minimum}`);
    return value;
  };
  const policy = {
    // An outage is not a lifetime allowance. Only an explicit installation
    // policy limits transient recovery; null survives health JSON unchanged.
    maxRetries: env.CORAGENT_TASK_RECOVERY_MAX_RETRIES === undefined
      || env.CORAGENT_TASK_RECOVERY_MAX_RETRIES === "unlimited"
      ? null : integer("CORAGENT_TASK_RECOVERY_MAX_RETRIES", 0, 0),
    baseDelayMs: integer("CORAGENT_TASK_RECOVERY_BASE_DELAY_MS", 30000, 1),
    maxDelayMs: integer("CORAGENT_TASK_RECOVERY_MAX_DELAY_MS", 300000, 1),
  };
  if (policy.maxDelayMs < policy.baseDelayMs) throw new Error("Task recovery maximum delay must be >= base delay");
  return policy;
}

const providerQuotaPattern = /\b(?:DAILY_LIMIT_EXCEEDED|USAGE_LIMIT_EXCEEDED|insufficient_quota|quota_exceeded)\b|\b(?:daily|monthly|account|usage|billing|spending)[ _-](?:quota|limit)(?:[ _-](?:has been|is))?[ _-](?:exceeded|exhausted|reached)\b/iu;
const contextLimitPattern = /context.{0,20}(?:limit|overflow|length)|context_budget_exceeded/iu;

/**
 * Classify the owner of a failed Agent continuation. This is deliberately
 * separate from Task state: a model/provider failure can block a Task without
 * being a failed research Job or a controller bug.
 */
export function classifyExecutionFailure(record = {}) {
  const reason = typeof record.reason === "string" ? record.reason : "execution_failed";
  const detail = typeof record.detail === "string" ? record.detail : "";
  if (reason === "model_error") {
    if (/request_hook_failed/iu.test(detail)) return { failure_domain: "agent_runtime", failure_kind: "agent_fault" };
    if (contextLimitPattern.test(detail)) return { failure_domain: "agent_runtime", failure_kind: "context_limit" };
    return { failure_domain: "agent_runtime", failure_kind: providerQuotaPattern.test(detail) ? "provider_quota" : "provider_error" };
  }
  if (reason === "request_blocked") return { failure_domain: "agent_runtime", failure_kind: "runtime_blocked" };
  if (reason === "faulted") return { failure_domain: "agent_runtime", failure_kind: "agent_fault" };
  return { failure_domain: "agent_runtime", failure_kind: "runtime_error" };
}

export function isProviderQuotaRecovery(recovery, reason = "") {
  return recovery?.reason === "model_error"
    && classifyExecutionFailure(recovery).failure_kind === "provider_quota"
    && providerQuotaPattern.test(reason);
}

// Pi has already finished its request-level retries. Only recognizable transient
// provider failures qualify for a new run; hooks, aborts and uncertain faults do not.
export function retryableSubmission(record) {
  if (record.reason !== "model_error" || typeof record.detail !== "string") return false;
  if (classifyExecutionFailure(record).failure_kind === "provider_quota") return false;
  const message = record.detail;
  if (/request_hook_failed|\b(?:400|401|403|404)\b|unauthorized|invalid.?api.?key|context.{0,20}(?:limit|overflow|length)/i.test(message)) return false;
  return /\b(?:429|500|502|503|504|520|522|524|529)\b|rate.?limit|concurrency.?limit|too many requests|please (?:try again|retry) later|overloaded(?:_error)?|temporar(?:y|ily) unavailable|service unavailable|bad gateway|gateway timeout|server_error|internal_server_error|api_connection_error|timed?\s*out|timeout|ECONNRESET|ECONNREFUSED|ECONNABORTED|ETIMEDOUT|EAI_AGAIN|ENOTFOUND|EPIPE|UND_ERR_(?:SOCKET|CONNECT_TIMEOUT|HEADERS_TIMEOUT|BODY_TIMEOUT|CLOSED)|socket hang up|premature close|other side closed|fetch failed|connection (?:reset|closed|error)|network error|stream (?:closed|reset|aborted)|upstream HTTP\/2 stream failed|upstream response stream was interrupted/i.test(message);
}

export function recoveryAttemptsAvailable(failures, maxRetries = null) {
  return maxRetries === null || failures <= maxRetries;
}

export function recoveryReady(recovery, epoch, now, maxRetries = null) {
  return recovery?.state === "retrying" && recovery.control_epoch === epoch
    && recoveryAttemptsAvailable(recovery.failures ?? 0, maxRetries)
    && recovery.next_retry_at !== null && Date.parse(recovery.next_retry_at) <= now;
}

/**
 * `submission_id` identifies the failed request. This identity identifies the
 * run that is currently attempting recovery, so historical failures cannot be
 * reused as evidence for a new blocker. Arrays match Pi's batched run inputs.
 */
export function recoveryOwnsSubmission(recovery, submissionId) {
  const retryId = recovery?.retry_submission_id ?? recovery?.recovery_submission_id;
  const inputs = Array.isArray(submissionId) ? submissionId : [submissionId];
  return retryId !== undefined && retryId !== null
    && inputs.some(id => id !== undefined && String(retryId) === String(id));
}

/** A prior request failure can be stale evidence for a model-issued blocker. */
export function isHistoricalExecutionRecovery(recovery) {
  if (recovery?.reason === "request_blocked") return true;
  return recovery?.reason === "model_error"
    && classifyExecutionFailure(recovery).failure_kind !== "provider_quota";
}
