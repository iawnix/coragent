import { hasPendingInput } from "./pending-input.mjs";
import { retryableSubmission } from "../tasks/recovery.mjs";

/** Durable work shared by startup selection and idle hibernation. */
export function sessionWorkReasons({
  index, task, live, inbox, latestUserSubmission, userRecoveryAttempt, completionSubmission = null, pendingExecution = false,
  automaticContinuationEnabled = true,
}) {
  const reasons = [];
  if (live?.run || pendingExecution) reasons.push("execution");
  if (hasPendingInput(inbox?.items)) reasons.push("queued_input");
  if (index?.job_cancellations?.length || index?.cancellation_tasks?.length) reasons.push("cancellation");
  if (task?.state === "completing" && (completionSubmission?.status === "done"
    || (automaticContinuationEnabled && task.execution_recovery?.state !== "attention_required"))) {
    reasons.push("finalization");
  }
  if (automaticContinuationEnabled && task?.state === "active" && !index?.automatic_suppressed && task.execution_recovery?.state !== "attention_required") reasons.push("continuation");
  if (automaticContinuationEnabled && task?.state === "waiting" && task.execution_recovery && task.execution_recovery.state !== "attention_required") reasons.push("input_recovery");
  if (["active", "waiting", "completing"].includes(task?.state)) {
    if (task.continuation?.reservation) reasons.push("continuation_settlement");
    const failedSubmissionId = userRecoveryAttempt?.failed_submission_id ?? userRecoveryAttempt?.recovery_submission_id;
    if (userRecoveryAttempt?.submission_id && userRecoveryAttempt.control_epoch === task.control_epoch
      && failedSubmissionId === task.execution_recovery?.submission_id) reasons.push("input_settlement");
  }
  if (automaticContinuationEnabled && !task && !index?.automatic_suppressed && !index?.ids?.length) {
    const recovery = index?.initial_recovery;
    const latest = latestUserSubmission;
    if (recovery && !recovery.exhausted && (recovery.next_retry_at || recovery.retry_submission_id)
      || latest?.status === "unanswered" && retryableSubmission(latest)
        && index?.resolved_initial_submission_id !== String(latest.id)
        && !(recovery?.submission_id === String(latest.id) && recovery.exhausted)) reasons.push("initial_recovery");
  }
  return reasons;
}
