import assert from "node:assert/strict";
import test from "node:test";
import { classifyExecutionFailure, isHistoricalExecutionRecovery, isProviderQuotaRecovery, taskRecoveryPolicy, retryableSubmission, recoveryReady, recoveryOwnsSubmission } from "../../apps/agent/tasks/recovery.mjs";

test("execution recovery keeps provider quota failures in the Agent runtime domain", () => {
  assert.deepEqual(classifyExecutionFailure({ reason: "model_error", detail: "429 DAILY_LIMIT_EXCEEDED" }), {
    failure_domain: "agent_runtime", failure_kind: "provider_quota",
  });
  assert.deepEqual(classifyExecutionFailure({ reason: "model_error", detail: "503 Service Unavailable" }), {
    failure_domain: "agent_runtime", failure_kind: "provider_error",
  });
  assert.deepEqual(classifyExecutionFailure({ reason: "faulted", detail: "Worker crashed" }), {
    failure_domain: "agent_runtime", failure_kind: "agent_fault",
  });
  const recovery = { reason: "model_error", detail: "429 DAILY_LIMIT_EXCEEDED" };
  assert.equal(isProviderQuotaRecovery(recovery, "429 DAILY_LIMIT_EXCEEDED"), true);
  assert.equal(isProviderQuotaRecovery(recovery, "Gaussian did not converge"), false);
  assert.equal(isProviderQuotaRecovery({ failure_domain: "agent_runtime", failure_kind: "provider_error" }), false);
});

test("daily quotas require attention while ordinary 429s remain retryable", () => {
  for (const detail of ["429 DAILY_LIMIT_EXCEEDED", '429 {"code":"USAGE_LIMIT_EXCEEDED"}',
    "429 insufficient_quota", "Daily limit exceeded"]) {
    assert.equal(classifyExecutionFailure({ reason: "model_error", detail }).failure_kind, "provider_quota");
    assert.equal(retryableSubmission({ reason: "model_error", detail }), false);
  }
  for (const detail of ["429 rate limit exceeded", "429 provider rate limit", "500 Service unavailable"]) {
    assert.equal(classifyExecutionFailure({ reason: "model_error", detail }).failure_kind, "provider_error");
    assert.equal(retryableSubmission({ reason: "model_error", detail }), true);
  }
  assert.equal(classifyExecutionFailure({ reason: "model_error", detail: "Context length limit exceeded" }).failure_kind, "context_limit");
  assert.equal(classifyExecutionFailure({ reason: "model_error", detail: "request_hook_failed: DAILY_LIMIT_EXCEEDED" }).failure_kind, "agent_fault");
  assert.equal(classifyExecutionFailure({ reason: "faulted", detail: "429 DAILY_LIMIT_EXCEEDED" }).failure_kind, "agent_fault");
  assert.equal(classifyExecutionFailure({ reason: "request_blocked", detail: "429 DAILY_LIMIT_EXCEEDED" }).failure_kind, "runtime_blocked");
});

test("execution recovery classifies provider failures conservatively", () => {
  for (const detail of ["503 Service Unavailable", "429 rate limit", "529 Overloaded", "520 Origin Error",
    "522 Connection timed out", "524 A Timeout Occurred", "socket hang up", "EPIPE", "UND_ERR_SOCKET",
    "Premature close", "overloaded_error", "Concurrency limit exceeded for user, please retry later",
    "Too many requests, please try again later", "fetch failed", "ECONNRESET", "Request timed out",
    "Upstream response stream was interrupted", "Compaction failed: Summarization failed: Upstream HTTP/2 stream failed"]) {
    assert.equal(retryableSubmission({ reason: "model_error", detail }), true);
  }
  for (const record of [
    { reason: "aborted", detail: "503" }, { reason: "faulted", detail: "network error" },
    { reason: "no_model" }, { reason: "model_error", detail: "401 Unauthorized" },
    { reason: "model_error", detail: "request_hook_failed: 503 unavailable" },
    { reason: "model_error", detail: "Context length limit exceeded" },
    { reason: "model_error", detail: "Unclassified error" },
    { reason: "aborted", detail: "Upstream response stream was interrupted" },
    { reason: "model_error", detail: "request_hook_failed: Upstream HTTP/2 stream failed" },
    { reason: "model_error", detail: "DAILY_LIMIT_EXCEEDED: Upstream HTTP/2 stream failed" },
  ]) assert.equal(retryableSubmission(record), false);
});

test("recovery budget and delay are configurable, and disabled means zero successor runs", () => {
  assert.deepEqual(taskRecoveryPolicy({ CORAGENT_TASK_RECOVERY_MAX_RETRIES: "0",
    CORAGENT_TASK_RECOVERY_BASE_DELAY_MS: "10", CORAGENT_TASK_RECOVERY_MAX_DELAY_MS: "40" }),
  { maxRetries: 0, baseDelayMs: 10, maxDelayMs: 40 });
  for (const env of [{ CORAGENT_TASK_RECOVERY_MAX_RETRIES: "-1" }, { CORAGENT_TASK_RECOVERY_MAX_RETRIES: "NaN" },
    { CORAGENT_TASK_RECOVERY_BASE_DELAY_MS: "0" }, { CORAGENT_TASK_RECOVERY_MAX_DELAY_MS: "1" }]) assert.throws(() => taskRecoveryPolicy(env));
  const recovery = { state: "retrying", control_epoch: 4, next_retry_at: new Date(1000).toISOString() };
  assert.equal(recoveryReady(recovery, 4, 999), false);
  assert.equal(recoveryReady(recovery, 4, 1000), true);
  assert.equal(recoveryReady(recovery, 5, 1000), false);
  assert.equal(recoveryReady({ ...recovery, failures: 1 }, 4, 1000, 0), false);
  assert.equal(recoveryReady({ ...recovery, state: "attention_required" }, 4, 1000), false);
});

test("recovery submission identity distinguishes the failed request from its active retry", () => {
  const recovery = { submission_id: 41, retry_submission_id: 42 };
  assert.equal(recoveryOwnsSubmission(recovery, 42), true);
  assert.equal(recoveryOwnsSubmission(recovery, "42"), true);
  assert.equal(recoveryOwnsSubmission(recovery, 41), false);
  assert.equal(recoveryOwnsSubmission({ submission_id: 41 }, 42), false);
  assert.equal(recoveryOwnsSubmission({ submission_id: 41, recovery_submission_id: 42 }, [7, 42]), true);
});

test("historical execution recovery includes CPA model errors but excludes provider quotas", () => {
  assert.equal(isHistoricalExecutionRecovery({ reason: "request_blocked" }), true);
  assert.equal(isHistoricalExecutionRecovery({ reason: "model_error", detail: "400 Request blocked" }), true);
  assert.equal(isHistoricalExecutionRecovery({ reason: "model_error", detail: "Context length limit exceeded" }), true);
  assert.equal(isHistoricalExecutionRecovery({ reason: "model_error", detail: "429 DAILY_LIMIT_EXCEEDED" }), false);
});


test("Monitor exposes the recovery reason and explicit resume action", async () => {
  const { formatTask } = await import("../../apps/agent/terminal/commands/monitor.mjs");
  const text = formatTask({ user_task_id: "task_1", title: "Research", state: "completing", objective: "Report", criteria: [],
    execution_recovery: { state: "attention_required", phase: "delivery", reason: "model_error", detail: "401 Unauthorized", next_retry_at: null } });
  assert.match(text, /Preparing delivery/);
  assert.match(text, /401 Unauthorized/);
  assert.match(text, /monitor task resume task_1/);
});
