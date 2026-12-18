import { hasPendingInput } from "./pending-input.mjs";
import { retryableSubmission } from "../tasks/recovery.mjs";

/** Durable work that must not be stranded by hibernation. Startup selection
 * will use this policy once waiting/outbox recovery has its own acceptance gate.
 */
export function sessionWorkReasons({ index, task, live, inbox, latestUserSubmission, pendingExecution = false }) {
  const reasons = [];
  if (live?.run || pendingExecution) reasons.push("execution");
  if (hasPendingInput(inbox?.items)) reasons.push("queued_input");
  if (index?.job_cancellations?.length || index?.cancellation_tasks?.length) reasons.push("cancellation");
  if (task?.state === "completing" && task.execution_recovery?.state !== "attention_required") reasons.push("finalization");
  if (task?.state === "active" && task.execution_recovery?.state !== "attention_required") reasons.push("continuation");
  if (task?.state === "waiting" && task.execution_recovery && task.execution_recovery.state !== "attention_required") reasons.push("input_recovery");
  if (!task && !index?.automatic_suppressed && !index?.ids?.length) {
    const recovery = index?.initial_recovery;
    const latest = latestUserSubmission;
    if (recovery && !recovery.exhausted && (recovery.next_retry_at || recovery.retry_submission_id)
      || latest?.status === "unanswered" && retryableSubmission(latest)
        && index?.resolved_initial_submission_id !== String(latest.id)
        && !(recovery?.submission_id === String(latest.id) && recovery.exhausted)) reasons.push("initial_recovery");
  }
  return reasons;
}
