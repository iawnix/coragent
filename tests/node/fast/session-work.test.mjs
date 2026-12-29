import assert from "node:assert/strict";
import test from "node:test";
import { sessionWorkReasons } from "../../../apps/agent/runtime/session-work.mjs";

test("hibernation retains durable finalization and cancellation work regardless of task terminal state", () => {
  assert.deepEqual(sessionWorkReasons({ task: { state: "completing" } }), ["finalization"]);
  for (const state of ["completed", "partial", "cancelled", "paused", "blocked", "waiting"]) {
    assert.deepEqual(sessionWorkReasons({ task: { state }, index: { job_cancellations: ["request"] } }), ["cancellation"]);
    assert.deepEqual(sessionWorkReasons({ task: { state }, index: { cancellation_tasks: ["old-task"] } }), ["cancellation"]);
    assert.deepEqual(sessionWorkReasons({ task: { state } }), []);
  }
});

test("initial provider failure must recover even before an initial_recovery record exists", () => {
  const state = { index: { latest_user_submission_id: "4", ids: [] }, latestUserSubmission: { id: 4, status: "unanswered", reason: "model_error", detail: "503 service unavailable" } };
  assert.deepEqual(sessionWorkReasons(state), ["initial_recovery"]);
  assert.deepEqual(sessionWorkReasons({ ...state, index: { ...state.index, resolved_initial_submission_id: "4" } }), []);
  assert.deepEqual(sessionWorkReasons({ ...state, index: { ...state.index, automatic_suppressed: true } }), []);
  assert.deepEqual(sessionWorkReasons({ ...state, index: { ...state.index, initial_recovery: { submission_id: "4", exhausted: true } } }), []);
});

test("queued execution and waiting recovery cannot hibernate, attention required can", () => {
  assert.deepEqual(sessionWorkReasons({ inbox: { items: [{ mode: "followUp" }] } }), ["queued_input"]);
  assert.deepEqual(sessionWorkReasons({ inbox: { items: [{ mode: "write" }] } }), []);
  assert.deepEqual(sessionWorkReasons({ pendingExecution: true }), ["execution"]);
  assert.deepEqual(sessionWorkReasons({ task: { state: "waiting", execution_recovery: { state: "retrying" } } }), ["input_recovery"]);
  assert.deepEqual(sessionWorkReasons({ task: { state: "active", execution_recovery: { state: "attention_required" } } }), []);
  assert.deepEqual(sessionWorkReasons({
    task: { state: "completing", execution_recovery: { state: "attention_required" } },
    completionSubmission: { id: 9, status: "done" },
  }), ["finalization"]);
  assert.deepEqual(sessionWorkReasons({
    task: { state: "completing", execution_recovery: { state: "attention_required" }, continuation: { reservation: { request_id: "r1" } } },
  }), ["continuation_settlement"]);
});

test("disabled automatic continuation allows idle active tasks to hibernate while retaining queued, cancellation, and settlement work", () => {
  assert.deepEqual(sessionWorkReasons({
    task: { state: "active", execution_recovery: null, continuation: { reservation: null } },
    automaticContinuationEnabled: false,
  }), []);
  assert.deepEqual(sessionWorkReasons({
    task: { state: "active", execution_recovery: null, continuation: { reservation: null } },
    inbox: { items: [{ mode: "followUp" }] },
    automaticContinuationEnabled: false,
  }), ["queued_input"]);
  assert.deepEqual(sessionWorkReasons({
    task: { state: "active", execution_recovery: null, continuation: { reservation: null } },
    index: { job_cancellations: ["req_1"] },
    automaticContinuationEnabled: false,
  }), ["cancellation"]);
  assert.deepEqual(sessionWorkReasons({
    task: { state: "active", execution_recovery: null, continuation: { reservation: { request_id: "r1" } } },
    automaticContinuationEnabled: false,
  }), ["continuation_settlement"]);
  assert.deepEqual(sessionWorkReasons({
    task: { state: "active", control_epoch: 2, execution_recovery: { submission_id: 7, state: "retrying" }, continuation: { reservation: null } },
    userRecoveryAttempt: { submission_id: 9, control_epoch: 2, failed_submission_id: 7 },
    automaticContinuationEnabled: false,
  }), ["input_settlement"]);
});
