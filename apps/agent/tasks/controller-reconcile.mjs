import { verifyAssessment } from "./assessment.mjs";
import { jobWaitDecision } from "./record.mjs";
import { retryableSubmission, recoveryReady, recoveryAttemptsAvailable, classifyExecutionFailure } from "./recovery.mjs";
import { hasPendingInput } from "../runtime/admission/input.mjs";
import {
  UserTasks,
  UserTask,
  ControlReceipt,
  BlockFinalization,
  UserControlFinalization,
  UserRecoveryAttempt,
  terminal,
  jobFinished,
  hash,
  clearCompletion,
  taskError,
  requireValue,
  stamp,
  pendingJobEvents,
  changed,
} from "./controller-store.mjs";

const TRANSIENT_COMPLETION_READ_CODES = new Set([
  "kernel_request_timeout",
  "request_timeout",
  "kernel_request_busy",
  "kernel_request_write_error",
  "kernel_stdin_error",
  "kernel_process_error",
  "kernel_process_exit",
  "kernel_recovery_exhausted",
  "transport_closed",
  "invalid_kernel_response",
  "invalid_kernel_protocol",
  "ETIMEDOUT",
  "ECONNRESET",
  "EPIPE",
  "EAGAIN",
  "EBUSY",
  "ABORT_ERR",
]);

function isTransientCompletionReadError(error, ctx) {
  if (!error) return false;
  if (ctx?.abortSignal?.aborted || error.name === "AbortError") return true;
  if (error.retryable === true || error.transient_read === true) return true;
  if (error.action_outcome === "unknown" || error.details?.action_outcome === "unknown") return true;
  return TRANSIENT_COMPLETION_READ_CODES.has(error.code);
}

export function createTaskReconciler({
  store,
  harness,
  conversation,
  admission,
  LiveDoc,
  InboxDoc,
  kernel,
  queryKernel,
  sessionId,
  context,
  intervalMs,
  enabled,
  recoveryPolicy,
  now,
  readTask,
  ensureRuntime = async () => {},
}) {
  const { currentTx, getCurrent, ownedJobs, verifyEvidence } = store;
  let stopped = false, started = false, timer, recoveryTimer, unsubscribe;
  let scheduled = false, running = false, dirty = false, lastError = null, lastCheckedAt = null;
  let activeReconcile = null;

  function recordExecutionFailure(task, record, phase, superseded = false) {
    const previous = task.execution_recovery;
    if (previous?.reason === "runtime_transport" && previous.control_epoch === task.control_epoch) return;
    if (previous?.submission_id === record.id) return;
    const failures = (previous?.control_epoch === task.control_epoch ? previous.failures : 0) + 1;
    const retry = !superseded && retryableSubmission(record)
      && recoveryAttemptsAvailable(failures, recoveryPolicy.maxRetries);
    const delay = Math.min(recoveryPolicy.maxDelayMs, recoveryPolicy.baseDelayMs * 2 ** Math.min(failures - 1, 30));
    task.execution_recovery = {
      state: retry ? "retrying" : "attention_required",
      phase,
      failures,
      submission_id: record.id,
      control_epoch: task.control_epoch,
      reason: record.reason || "execution_failed",
      detail: record.detail || null,
      ...classifyExecutionFailure(record),
      next_retry_at: retry ? new Date(now() + delay).toISOString() : null,
    };
    changed(task, "runtime_failure", "task_controller", retry
      ? "Agent execution failed; recovery with backoff is scheduled"
      : "Agent execution needs attention; research has not been marked blocked",
    { ...classifyExecutionFailure(record), submission_id: record.id });
  }

  async function settleCancellations(task, ctx) {
    if (task.cancel_jobs.discovery_pending) {
      let jobs, error;
      // Discover only after already-sent submissions settle on the execution
      // channel; an independent query could miss a Job still being committed.
      try { jobs = await ownedJobs(task.user_task_id, kernel); }
      catch (failure) { error = { code: failure.code || "job_cancellation_discovery_failed", message: failure.message }; }
      await conversation.commit(async tx => {
        const current = await tx.doc(UserTask, conversation.id, task.user_task_id, null);
        if (!current.cancel_jobs.discovery_pending) return;
        if (error) {
          current.cancel_jobs.errors.discovery = error;
          changed(current, "job_cancel_error", "runtime", error.code);
          return;
        }
        delete current.cancel_jobs.errors.discovery;
        current.cancel_jobs.discovery_pending = false;
        current.cancel_jobs.pending = [...new Set([...current.cancel_jobs.pending,
          ...jobs.filter(job => !jobFinished.has(job.state)).map(job => job.job_id)])];
        if (!current.cancel_jobs.pending.length && !current.cancel_jobs.uncertain.length) {
          const index = await tx.doc(UserTasks, conversation.id);
          index.cancellation_tasks = index.cancellation_tasks.filter(id => id !== task.user_task_id);
        }
        changed(current, "job_cancel_discovery", "runtime", "Owned Jobs selected after task cancellation was committed");
      }, ctx);
      if (error) return;
      task = await readTask({ user_task_id: task.user_task_id }, ctx);
    }
    for (const jobId of [...task.cancel_jobs.pending, ...task.cancel_jobs.uncertain]) {
      const observing = task.cancel_jobs.uncertain.includes(jobId);
      let acknowledged = (task.cancel_jobs.acknowledged || []).includes(jobId)
        || task.cancel_jobs.receipts?.[jobId]?.diagnostics?.cancellation_acknowledged === true;
      let result, error;
      let retryNeeded = false;
      try {
        result = await kernel.execute_command(observing ? "job_status" : "job_cancel", { job_id: jobId });
        if (result?.diagnostics?.cancellation_acknowledged === true) {
          acknowledged = true;
        } else if (!observing && result?.diagnostics?.cancellation_acknowledged !== false && result?.state !== "unknown") {
          acknowledged = true;
        }
        // If an unacknowledged uncertain Job is observed back in a live
        // non-terminal state after recovery, the earlier cancellation did not
        // take effect; issue an idempotent job_cancel retry immediately.
        if (observing && !acknowledged && !jobFinished.has(result.state) && result.state !== "unknown") {
          retryNeeded = true;
          result = await kernel.execute_command("job_cancel", { job_id: jobId });
          if (result?.diagnostics?.cancellation_acknowledged === true
            || (result?.diagnostics?.cancellation_acknowledged !== false && result?.state !== "unknown")) {
            acknowledged = true;
          }
        }
      } catch (failure) {
        error = { code: failure.code || "job_cancellation_failed", message: failure.message };
      }
      await conversation.commit(async tx => {
        const current = await tx.doc(UserTask, conversation.id, task.user_task_id, null);
        current.cancel_jobs.acknowledged ||= [];
        if (error) {
          current.cancel_jobs.errors[jobId] = error;
          if (retryNeeded) {
            current.cancel_jobs.uncertain = current.cancel_jobs.uncertain.filter(id => id !== jobId);
            if (!current.cancel_jobs.pending.includes(jobId)) current.cancel_jobs.pending.push(jobId);
          }
          changed(current, "job_cancel_error", "runtime", error.code);
          return;
        }
        delete current.cancel_jobs.errors[jobId];
        current.cancel_jobs.receipts[jobId] = result;
        if (acknowledged && !current.cancel_jobs.acknowledged.includes(jobId)) {
          current.cancel_jobs.acknowledged.push(jobId);
        }
        current.cancel_jobs.pending = current.cancel_jobs.pending.filter(id => id !== jobId);
        current.cancel_jobs.uncertain = current.cancel_jobs.uncertain.filter(id => id !== jobId);
        if (!jobFinished.has(result.state)) {
          if (!acknowledged && result.state !== "unknown") {
            current.cancel_jobs.pending.push(jobId);
          } else {
            current.cancel_jobs.uncertain.push(jobId);
          }
        }
        changed(current, "job_cancel_receipt", "runtime", result.state);
        if (!current.cancel_jobs.pending.length && !current.cancel_jobs.uncertain.length) {
          const index = await tx.doc(UserTasks, conversation.id);
          index.cancellation_tasks = index.cancellation_tasks.filter(id => id !== task.user_task_id);
        }
      }, ctx);
    }
  }

  async function settleJobCancellation(requestId, ctx) {
    const intent = await harness.snapshot(ControlReceipt, conversation.id, hash(requestId), ctx);
    if (intent.result) return intent.result;
    const result = { job: await kernel.execute_command("job_cancel", { job_id: intent.job_id }) };
    await conversation.commit(async tx => {
      const stored = await tx.doc(ControlReceipt, conversation.id, hash(requestId), null);
      stored.result = result;
      const index = await tx.doc(UserTasks, conversation.id);
      index.job_cancellations = index.job_cancellations.filter(id => id !== requestId);
    }, ctx);
    return result;
  }

  const policy = {
    async beforeAdmission(tx, { producer, identity, basis }) {
      const { index, task } = await currentTx(tx);
      if (producer === "user") {
        index.user_epoch += 1;
        index.initial_recovery = null;
        index.resolved_initial_submission_id = null;
        if (task && !terminal.has(task.state)) {
          task.control_epoch += 1;
          if (task.execution_recovery) {
            task.execution_recovery.state = "attention_required";
            task.execution_recovery.next_retry_at = null;
          }
          changed(task, "user_input", "user", "New user input supersedes pending automatic input");
        }
        return null;
      }
      requireValue(enabled && !index.automatic_suppressed, "task_paused", "Automatic input is suppressed");
      if (producer === "task_controller" && identity?.initial_submission_id) {
        requireValue(!task && !index.ids.length && index.user_epoch === basis.user_epoch
          && index.latest_user_submission_id === identity.initial_submission_id,
        "task_superseded", "Initial submission recovery basis changed");
        return { initial_submission_id: identity.initial_submission_id };
      }
      if (task?.execution_recovery) requireValue(producer === "task_controller"
        && recoveryReady(task.execution_recovery, task.control_epoch, now(), recoveryPolicy.maxRetries),
      "task_execution_recovery", "Execution recovery is pending or needs attention; inspect the recovery record before resuming");
      if (producer === "task_controller") {
        requireValue(task?.user_task_id === identity.user_task_id && ["active", "completing"].includes(task.state)
          && task.control_epoch === basis.control_epoch && task.revision === basis.revision,
        "task_superseded", "Task continuation basis changed");
      } else if (task) {
        if (task.state === "blocked") throw taskError("task_blocked", "Task is blocked and does not accept automatic events");
        requireValue(["active", "waiting"].includes(task.state), "task_paused", "Task does not accept automatic events");
        requireValue(task.revision === basis.task_revision && task.control_epoch === basis.control_epoch,
          "task_superseded", "Task event assessment changed before admission");
        const owners = basis.task_owners;
        requireValue(owners.every(owner => owner === task.user_task_id), "task_event_obsolete", "Events belong to a different user task");
        const deferred = pendingJobEvents(task, identity.event_ids);
        if (deferred) throw taskError(deferred.code, deferred.message);
        if (basis.wait_recoveries) rememberRecoveries(task, basis.wait_recoveries);
        task.state = "active";
        task.wait = null;
      }
      if (task?.continuation.reservation) {
        const previous = await tx.submissionByRequest(conversation.id, task.continuation.reservation.request_id);
        requireValue(["done", "unanswered"].includes(previous?.status), "busy", "An automatic continuation is already reserved");
      }
      return task ? { user_task_id: task.user_task_id, control_epoch: task.control_epoch } : null;
    },
    async afterAdmission(tx, { id, requestId, producer, identity, control }) {
      if (producer === "user") {
        const { index, task } = await currentTx(tx);
        index.latest_user_submission_id = String(id);
        if (["active", "waiting"].includes(task?.state) && task.execution_recovery?.phase === "research") {
          const [live, inbox] = await Promise.all([
            tx.doc(LiveDoc, conversation.id),
            tx.doc(InboxDoc, conversation.id),
          ]);
          const retryId = task.execution_recovery.retry_submission_id
            ?? task.execution_recovery.recovery_submission_id;
          const retryStillPending = retryId !== undefined
            && (live.run?.inputs?.some(input => String(input) === String(retryId))
              || inbox.items.some(item => String(item.id) === String(retryId)));
          if (!retryStillPending) task.execution_recovery.retry_submission_id = String(id);
          delete task.execution_recovery.recovery_submission_id;
          const attempt = await tx.doc(UserRecoveryAttempt, conversation.id, task.user_task_id, null);
          Object.assign(attempt, {
            submission_id: id,
            request_id: requestId,
            control_epoch: task.control_epoch,
            failed_submission_id: task.execution_recovery.submission_id,
            progress_version: task.progress_version,
            progressed: false,
          });
        }
        return;
      }
      if (!control) return;
      if (control.initial_submission_id) {
        const index = await tx.doc(UserTasks, conversation.id);
        if (index.initial_recovery?.submission_id === control.initial_submission_id) {
          index.initial_recovery.retry_submission_id = String(id);
          index.initial_recovery.next_retry_at = null;
        }
        return;
      }
      const task = await tx.doc(UserTask, conversation.id, control.user_task_id, null);
      // Consume the hint only when the automatic input is durably admitted.
      delete task.continuation.wait_hint;
      task.continuation.sequence += 1;
      task.continuation.reservation = {
        submission_id: id,
        request_id: requestId,
        control_epoch: control.control_epoch,
        progress_version: task.progress_version,
      };
      if (task.execution_recovery) {
        task.execution_recovery.state = "running";
        task.execution_recovery.next_retry_at = null;
        task.execution_recovery.retry_submission_id = String(id);
        delete task.execution_recovery.recovery_submission_id;
        if (task.state === "completing") {
          task.completion_submission_id = id;
          task.completion_control_epoch = task.control_epoch;
        }
      }
      if (producer === "job_manager") task.event_inputs.push({ submission_id: id, request_id: requestId, event_ids: identity.event_ids });
      // The Pi submission is referenced, never copied into a second lifecycle.
    },
  };

  async function recordUserRecoveryProgress(tx, task, { syncEpoch = false } = {}) {
    if (task.execution_recovery?.phase !== "research" || !["active", "waiting"].includes(task.state)) return;
    const attempt = await tx.doc(UserRecoveryAttempt, conversation.id, task.user_task_id, null);
    const live = await tx.doc(LiveDoc, conversation.id);
    const failedSubmissionId = attempt.failed_submission_id ?? attempt.recovery_submission_id;
    if (!attempt.submission_id || !live.run?.inputs.includes(attempt.submission_id)
      || failedSubmissionId !== task.execution_recovery.submission_id) return;
    if (syncEpoch) attempt.control_epoch = task.control_epoch;
    if (attempt.control_epoch === task.control_epoch) attempt.progressed = true;
  }

  async function settleInputRecovery(ctx) {
    await conversation.commit(async tx => {
      const { task } = await currentTx(tx);
      if (task?.event_inputs.length) {
        const pending = [];
        for (const input of task.event_inputs) {
          if (!await admission.isConsumed(tx, input.request_id)) pending.push(input);
        }
        task.event_inputs = pending;
      }
      if (!task?.execution_recovery || !["active", "waiting"].includes(task.state)) return;
      const attempt = await tx.doc(UserRecoveryAttempt, conversation.id, task.user_task_id, null);
      const failedSubmissionId = attempt.failed_submission_id ?? attempt.recovery_submission_id;
      if (!attempt.submission_id || attempt.control_epoch !== task.control_epoch
        || failedSubmissionId !== task.execution_recovery.submission_id) return;
      const live = await tx.doc(LiveDoc, conversation.id), inbox = await tx.doc(InboxDoc, conversation.id);
      if (live.run || hasPendingInput(inbox.items)) return;
      const record = await tx.submissionByRequest(conversation.id, attempt.request_id);
      if (!["done", "unanswered"].includes(record?.status)) return;
      delete attempt.submission_id;
      if (record.status === "unanswered") {
        recordExecutionFailure(task, record, "research", true);
      } else if (attempt.progressed && task.execution_recovery.reason !== "runtime_transport") {
        task.execution_recovery = null;
        changed(task, "user_execution_recovered", "runtime", "User execution completed with new task evidence");
      } else {
        task.execution_recovery.retry_submission_id = null;
      }
    }, ctx);
  }

  function rememberRecoveries(task, recoveries) {
    task.wait_recoveries = { ...task.wait_recoveries, ...recoveries };
  }

  async function checkWait(task) {
    // Job Manager owns remote observation. Waiting and event admission consume
    // the same durable Job records as Monitor, without another scheduler poll.
    const jobs = new Map((await ownedJobs(task.user_task_id)).map(job => [job.job_id, job]));
    return jobWaitDecision(task, jobs, now());
  }

  async function settleWait(ctx) {
    const basis = await getCurrent(ctx);
    if (basis?.state !== "waiting") return basis;
    let decision;
    try {
      decision = await checkWait(basis);
    } catch (error) {
      ctx?.abortSignal?.throwIfAborted();
      // A failed local observation must not advance the wait or block user controls.
      lastError = { code: error.code || "task_wait_observation_failed", message: error.message };
      return getCurrent(ctx);
    }
    if (!decision.ready) return basis;
    await conversation.commit(async tx => {
      const { task } = await currentTx(tx);
      if (task?.user_task_id !== basis.user_task_id || task.revision !== basis.revision
        || task.control_epoch !== basis.control_epoch || task.state !== "waiting") return;
      task.state = "active";
      task.wait = null;
      if (decision.recoveries) {
        rememberRecoveries(task, decision.recoveries);
        const job_ids = Object.keys(decision.recoveries);
        task.continuation.wait_hint = { control_epoch: task.control_epoch, job_ids };
        changed(task, "wait_reconcile", "runtime", "Job observation needs reconciliation", { job_ids });
      } else {
        delete task.continuation.wait_hint;
        changed(task, "wait_ready", "runtime", "The explicit Job wait has completed");
      }
    }, ctx);
    return getCurrent(ctx);
  }

  async function assertExecution(tx, record, origin) {
    const { index, task } = await currentTx(tx);
    let finalizingStop = false;
    if (task && ["paused", "cancelled"].includes(task.state) && origin.consumption) {
      const receiptDoc = await tx.doc(UserControlFinalization, conversation.id, task.user_task_id, null);
      const live = await tx.doc(LiveDoc, conversation.id);
      finalizingStop = receiptDoc.control_epoch === task.control_epoch && receiptDoc.submission_id === live.run?.inputs[0]
        && receiptDoc.submission_ids?.includes(record.id) && live.run?.inputs.includes(record.id)
        && origin.consumption.submission_id === record.id;
    }
    requireValue(enabled && (!index.automatic_suppressed || finalizingStop), "task_paused", "Automatic execution was paused");
    let finalizingBlock = false;
    if (task?.state === "blocked" && origin.consumption) {
      const receiptDoc = await tx.doc(BlockFinalization, conversation.id, task.user_task_id, null);
      const live = await tx.doc(LiveDoc, conversation.id);
      finalizingBlock = receiptDoc.control_epoch === task.control_epoch && receiptDoc.submission_id === live.run?.inputs[0]
        && origin.consumption.submission_id === record.id
        && receiptDoc.submission_ids?.includes(record.id) && live.run?.inputs.includes(record.id);
    }
    if (origin.producer === "task_controller") {
      if (origin.identity?.initial_submission_id) {
        if (!origin.consumption) {
          requireValue(!task && !index.ids.length && index.user_epoch === origin.admission_basis.user_epoch
            && index.latest_user_submission_id === origin.identity.initial_submission_id,
          "task_superseded", "New user input superseded this initial retry");
        } else if (task) {
          requireValue(finalizingBlock || finalizingStop || !["paused", "blocked", "cancelled", "completed", "partial"].includes(task.state),
            "task_superseded", "Task no longer permits automatic execution");
        }
      } else {
        requireValue(task?.user_task_id === origin.identity.user_task_id && (finalizingBlock || finalizingStop || !["paused", "blocked", "cancelled", "completed", "partial"].includes(task.state)),
          "task_superseded", "Task no longer permits automatic execution");
        if (!origin.consumption) requireValue(task.control_epoch === origin.admission_basis.control_epoch,
          "task_superseded", "New user input superseded this automatic continuation");
      }
    } else if (task) {
      requireValue(finalizingBlock || finalizingStop || !["paused", "blocked", "cancelled", "completed", "partial"].includes(task.state), "task_paused", "Task is not accepting automatic execution");
      if (!origin.consumption) requireValue(task.continuation.reservation?.submission_id === record.id
        && task.continuation.reservation.control_epoch === task.control_epoch,
      "task_superseded", "New user input superseded this automatic event");
    }
  }

  async function validateConsumption(record, origin, ctx, consumptionBasis = origin.admission_basis) {
    const inherited = origin.producer === "task_controller" ? origin.admission_basis.event_inputs : [];
    const inheritedEvents = [];
    for (const input of inherited || []) {
      const predecessorOrigin = input.request_id ? await admission.origin({ requestId: input.request_id }, ctx) : null;
      const expectedTokens = predecessorOrigin?.admission_basis?.events;
      for (const event_id of input.event_ids) {
        const assessed = await queryKernel.execute_command("job_manager_assess", { event_id, session_id: sessionId });
        requireValue(typeof assessed?.admitted === "boolean" && Boolean(assessed.delivery_token),
          "invalid_job_event_assessment", "Invalid Job Manager assessment");
        if (!assessed.obsolete && expectedTokens && expectedTokens[event_id] !== assessed.delivery_token) {
          throw taskError("job_event_identity_changed", "Inherited Job event delivery identity changed before successor consumption");
        }
        inheritedEvents.push(assessed);
      }
    }
    requireValue(inheritedEvents.every(event => event.obsolete || event.admitted), "job_events_paused", "Deferred event delivery is paused");
    const consumedIds = new Set([record.id, ...(inherited || []).map(input => input.submission_id)]);
    await admission.recordConsumption(record, consumptionBasis, ctx, async tx => {
      await assertExecution(tx, record, origin);
      const { task } = await currentTx(tx);
      if (task) task.event_inputs = task.event_inputs.filter(input => !consumedIds.has(input.submission_id));
    }, inherited || []);
  }

  async function completeJobEventConsumption(record, ctx) {
    await conversation.commit(async tx => {
      const { task } = await currentTx(tx);
      if (task) task.event_inputs = task.event_inputs.filter(input => input.submission_id !== record.id);
    }, ctx);
  }

  async function reconcileInitialSubmission(ctx) {
    if (!enabled) return;
    const index = await harness.snapshot(UserTasks, conversation.id, ctx);
    if (!index || index.automatic_suppressed || index.ids.length || !index.latest_user_submission_id) return;
    const [live, inbox] = await Promise.all([
      harness.snapshot(LiveDoc, conversation.id, ctx),
      harness.snapshot(InboxDoc, conversation.id, ctx),
    ]);
    if (live?.run || hasPendingInput(inbox?.items)) return;
    const userRecord = await (await harness.submission(Number(index.latest_user_submission_id), ctx)).status(ctx);
    if (!userRecord || userRecord.status !== "unanswered" || !retryableSubmission(userRecord)) return;
    if (index.resolved_initial_submission_id === String(userRecord.id)) return;
    let recovery = index.initial_recovery;
    if (recovery?.submission_id === String(userRecord.id) && recovery.retry_submission_id) {
      const retryRecord = await (await harness.submission(Number(recovery.retry_submission_id), ctx)).status(ctx);
      if (!["done", "unanswered"].includes(retryRecord?.status)) return;
      if (retryRecord.status === "done") {
        await conversation.commit(async tx => {
          const current = await tx.doc(UserTasks, conversation.id);
          if (current.initial_recovery?.retry_submission_id === recovery.retry_submission_id) {
            current.initial_recovery = null;
            current.resolved_initial_submission_id = String(userRecord.id);
          }
        }, ctx);
        return;
      }
      if (!retryableSubmission(retryRecord)) {
        await conversation.commit(async tx => {
          const current = await tx.doc(UserTasks, conversation.id);
          if (current.initial_recovery?.retry_submission_id === recovery.retry_submission_id) {
            current.initial_recovery = { ...current.initial_recovery, retry_submission_id: null, exhausted: true, next_retry_at: null, detail: retryRecord.detail || null };
          }
        }, ctx);
        return;
      }
    }
    if (recovery?.submission_id === String(userRecord.id) && recovery.exhausted) return;
    if (!recovery || recovery.submission_id !== String(userRecord.id) || recovery.retry_submission_id) {
      await conversation.commit(async tx => {
        const current = await tx.doc(UserTasks, conversation.id);
        if (current.ids.length || current.latest_user_submission_id !== String(userRecord.id)) return;
        const prior = current.initial_recovery?.submission_id === String(userRecord.id) ? current.initial_recovery : null;
        const failures = (prior?.failures ?? 0) + 1;
        if (!recoveryAttemptsAvailable(failures, recoveryPolicy.maxRetries)) {
          current.initial_recovery = { submission_id: String(userRecord.id), user_epoch: current.user_epoch, failures, retry_submission_id: null, exhausted: true, next_retry_at: null, detail: userRecord.detail || null };
          return;
        }
        const delay = Math.min(recoveryPolicy.maxDelayMs, recoveryPolicy.baseDelayMs * 2 ** Math.min(failures - 1, 30));
        current.initial_recovery = {
          submission_id: String(userRecord.id),
          user_epoch: current.user_epoch,
          failures,
          retry_submission_id: null,
          exhausted: false,
          next_retry_at: new Date(now() + delay).toISOString(),
          detail: userRecord.detail || null,
        };
      }, ctx);
      const refreshed = await harness.snapshot(UserTasks, conversation.id, ctx);
      recovery = refreshed?.initial_recovery;
    }
    if (!recovery || recovery.exhausted || !recovery.next_retry_at) return;
    const remaining = Date.parse(recovery.next_retry_at) - now();
    if (remaining > 0) {
      clearTimeout(recoveryTimer);
      if (started) {
        recoveryTimer = setTimeout(schedule, Math.max(1, Math.min(2147483647, remaining)));
        recoveryTimer.unref();
      }
      return;
    }
    try { await ensureRuntime(ctx); }
    catch { return; }
    const requestId = `initial-retry:${recovery.submission_id}:${recovery.failures}`;
    try {
      await admission.submitInternal({
        requestId,
        producer: "task_controller",
        whenBusy: "reject",
        reason: "initial_submission_retry",
        identity: { initial_submission_id: recovery.submission_id, attempt: recovery.failures },
        basis: { user_epoch: recovery.user_epoch },
        content: "The previous initial response failed due to a transient model/provider error before completing. Process the user's original request now; inspect existing workspace state first and do not repeat any already-committed actions.",
      }, ctx);
    } catch (error) {
      if (!["busy", "task_superseded", "task_paused"].includes(error.code)) throw error;
    }
  }

  async function reconcile(ctx = context) {
    const index = await harness.snapshot(UserTasks, conversation.id, ctx);
    for (const requestId of index?.job_cancellations || []) {
      try { await settleJobCancellation(requestId, ctx); }
      catch (error) { lastError = { code: error.code || "job_cancellation_failed", message: error.message }; }
    }
    for (const id of index?.cancellation_tasks || []) await settleCancellations(await readTask({ user_task_id: id }, ctx), ctx);
    let task = await settleWait(ctx);
    if (!task) {
      await reconcileInitialSubmission(ctx);
      return;
    }
    if (!["active", "waiting", "completing"].includes(task.state)) return;
    const [live, inbox] = await Promise.all([harness.snapshot(LiveDoc, conversation.id, ctx), harness.snapshot(InboxDoc, conversation.id, ctx)]);
    // A queued compaction write is safe to flush at the next boundary. Only
    // queued user/steering inputs should hold back internal task recovery.
    if (live?.run || hasPendingInput(inbox?.items)) return;
    try { await ensureRuntime(ctx); }
    catch { return; } // The independent task store already holds the failure.
    await settleInputRecovery(ctx);
    task = await getCurrent(ctx);
    if (task.execution_recovery?.reason === "runtime_transport") return;
    if (task.state === "completing") {
      const delivery = await (await harness.submission(task.completion_submission_id, ctx)).status(ctx);
      if (!["done", "unanswered"].includes(delivery.status)) return;
      let assessmentError = null;
      if (delivery.status === "done") {
        try {
          const stop = task.completion_stop_basis;
          if (stop?.kind === "search_exhausted" && stop.evidence_identities) {
            const identities = await verifyEvidence(stop.evidence_refs, ctx,
              { completion: true, current: true, userTaskId: task.user_task_id });
            requireValue(JSON.stringify(identities) === JSON.stringify(stop.evidence_identities),
              "task_evidence_changed", "Search review evidence changed after the completion proposal");
          }
          for (const item of task.completion) {
            const checked = await verifyAssessment(kernel, task, item, verifyEvidence, ctx);
            requireValue(JSON.stringify(checked.evidence_identities) === JSON.stringify(item.evidence_identities),
              "task_evidence_changed", "Fixed acceptance evidence changed after the completion proposal");
          }
        } catch (error) {
          if (isTransientCompletionReadError(error, ctx)) {
            lastError = { code: error.code || "completion_verification_transient_error", message: error.message };
            return;
          }
          assessmentError = error;
        }
        if (!assessmentError) {
          let jobs;
          try {
            jobs = await ownedJobs(task.user_task_id);
          } catch (error) {
            lastError = { code: error.code || "job_list_failed", message: error.message };
            return;
          }
          try {
            requireValue(jobs.every(job => ["succeeded", "failed", "timed_out", "cancelled"].includes(job.state)),
              "task_jobs_unsettled", "Reconcile outstanding Jobs before closing the task");
            requireValue(jobs.every(job => !job.execution_conflict),
              "task_jobs_unsettled", "Reconcile conflicted Jobs before closing the task");
          } catch (error) { assessmentError = error; }
        }
      }
      await conversation.commit(async tx => {
        const { task: current } = await currentTx(tx);
        if (current.revision !== task.revision || current.state !== "completing") return;
        if (assessmentError) {
          current.state = "active";
          current.reason = "Completion evidence requires reassessment: " + assessmentError.message;
          clearCompletion(current);
          current.next_action = "Reassess the changed or unavailable acceptance evidence; retain existing delivery receipts and do not repeat external delivery.";
          changed(current, "completion_invalidated", "task_controller", current.reason);
        } else if (delivery.status === "done") {
          current.state = current.completion_outcome === "partial" ? "partial" : "completed";
          current.execution_recovery = null;
          current.reason = current.state === "partial"
            ? "Partial delivery recorded; unmet criteria retained"
            : "All criterion assessments met and final response recorded";
          changed(current, current.state, "task_controller", current.reason);
        } else {
          recordExecutionFailure(current, delivery, "delivery",
            current.completion_control_epoch !== undefined && current.completion_control_epoch !== current.control_epoch);
        }
        if (current.continuation.reservation?.submission_id === delivery.id) current.continuation.reservation = null;
      }, ctx);
    } else {
      if (task.continuation.reservation) {
        await conversation.commit(async tx => {
          const { task: current } = await currentTx(tx);
          if (current.revision !== task.revision || !["active", "waiting"].includes(current.state)) return;
          const reservation = current.continuation.reservation;
          if (!reservation) return;
          const record = await tx.submissionByRequest(conversation.id, reservation.request_id);
          if (!["done", "unanswered"].includes(record?.status)) return;
          if (reservation.control_epoch === current.control_epoch) {
            if (record.status === "unanswered") recordExecutionFailure(current, record, "research");
            else {
              current.execution_recovery = null;
              if (reservation.progress_version === current.progress_version) current.continuation.no_progress += 1;
            }
          }
          current.continuation.reservation = null;
          changed(current, "reconcile", "task_controller", current.reason);
        }, ctx);
      }
      if (task.state === "waiting") return;
    }
    task = await getCurrent(ctx);
    if (!enabled) return;
    if (!["active", "completing"].includes(task.state)) return;
    if (task.execution_recovery?.state === "running") {
      await conversation.commit(async tx => {
        const { task: current } = await currentTx(tx);
        if (!current || current.revision !== task.revision || current.execution_recovery?.state !== "running") return;
        const [liveNow, inboxNow] = await Promise.all([tx.doc(LiveDoc, conversation.id), tx.doc(InboxDoc, conversation.id)]);
        if (liveNow.run || hasPendingInput(inboxNow.items)) return;
        const rec = current.execution_recovery;
        rec.retry_submission_id = null;
        const failures = (rec.control_epoch === current.control_epoch ? rec.failures : 0) + 1;
        const retry = rec.control_epoch === current.control_epoch
          && retryableSubmission({ reason: rec.reason, detail: rec.detail })
          && recoveryAttemptsAvailable(failures, recoveryPolicy.maxRetries);
        const delay = Math.min(recoveryPolicy.maxDelayMs, recoveryPolicy.baseDelayMs * 2 ** Math.min(failures - 1, 30));
        rec.state = retry ? "retrying" : "attention_required";
        rec.failures = failures;
        rec.next_retry_at = retry ? new Date(now() + delay).toISOString() : null;
        changed(current, "runtime_failure", "task_controller", retry
          ? "Orphaned execution recovery rescheduled with backoff"
          : "Orphaned execution recovery requires attention");
      }, ctx);
      task = await getCurrent(ctx);
    }
    if (task.execution_recovery?.state === "retrying"
      && !recoveryAttemptsAvailable(task.execution_recovery.failures, recoveryPolicy.maxRetries)) {
      await conversation.commit(async tx => {
        const { task: current } = await currentTx(tx);
        if (current.revision !== task.revision) return;
        current.execution_recovery.state = "attention_required";
        current.execution_recovery.next_retry_at = null;
        current.execution_recovery.retry_submission_id = null;
        changed(current, "recovery_budget", "task_controller", "The configured execution recovery budget is exhausted");
      }, ctx);
      return;
    }
    if (task.execution_recovery && !recoveryReady(task.execution_recovery, task.control_epoch, now(), recoveryPolicy.maxRetries)) {
      clearTimeout(recoveryTimer);
      if (started && task.execution_recovery.state === "retrying" && task.execution_recovery.control_epoch === task.control_epoch) {
        recoveryTimer = setTimeout(schedule, Math.max(1, Math.min(2147483647, Date.parse(task.execution_recovery.next_retry_at) - now())));
        recoveryTimer.unref();
      }
      return;
    }
    const requestId = `task:${task.user_task_id}:continue:${task.continuation.sequence + 1}`;
    const pending = task.continuation.wait_hint;
    const waitHint = pending?.control_epoch === task.control_epoch
      ? `Job status is uncertain for ${pending.job_ids.join(", ")}. Reconcile the original dispatch before proceeding. Do not assume completion or resubmit. `
      : "";
    try {
      await admission.submitInternal({
        requestId,
        producer: "task_controller",
        whenBusy: "reject",
        reason: task.state === "completing" ? "final_response_retry" : task.execution_recovery ? "execution_retry" : "task_continue",
        identity: { user_task_id: task.user_task_id, request_id: requestId },
        basis: { control_epoch: task.control_epoch, revision: task.revision, event_inputs: task.event_inputs },
        content: task.state === "completing"
          ? "Recover only the final response for the existing completion proposal. Read the retained evidence if needed and deliver the final explanation. Do not repeat scientific calculations, writes, emails or other external deliveries. The runtime will complete the task after this response is recorded."
          : "Continue the existing authorized user task using the runtime task snapshot. This is an internal continuation, not new user authorization. Work until verified completion, a concrete Job wait, or an explicit blocker. "
          + waitHint
          + "User-directed stops must be persisted with task_update action=apply_user_control when consuming the actual user instruction; this internal input is not control authorization. Job cancellation and Node status alone do not stop the task. "
          + (task.continuation.no_progress > 0 ? "Recent runs recorded no new evidence. Reassess the approach and remaining independent work; this count does not establish a research blocker. " : "")
          + (task.execution_recovery ? "The previous execution failed. Inspect existing tool and Job receipts before continuing; do not replay completed or uncertain external actions." : ""),
      }, ctx);
    } catch (error) {
      if (!["busy", "task_superseded", "task_paused", "task_execution_recovery"].includes(error.code)) throw error;
    }
  }

  function schedule() {
    if (!started || stopped) return;
    if (running) { dirty = true; return; }
    if (scheduled) return;
    scheduled = true;
    setImmediate(() => {
      scheduled = false;
      if (stopped || running) return;
      running = true;
      dirty = false;
      activeReconcile = (async () => {
        try { lastError = null; await reconcile(); }
        catch (error) { lastError = { code: error.code || "task_reconcile_failed", message: error.message }; }
        finally {
          running = false;
          activeReconcile = null;
          lastCheckedAt = stamp();
          if (dirty && !stopped) { dirty = false; schedule(); }
        }
      })();
    });
  }

  return {
    policy,
    checkWait,
    settleWait,
    settleCancellations,
    settleJobCancellation,
    recordUserRecoveryProgress,
    assertExecution,
    validateConsumption,
    completeJobEventConsumption,
    reconcile,
    schedule,
    health: () => ({
      automatic_continuation_enabled: enabled,
      error: lastError,
      checking: running,
      last_checked_at: lastCheckedAt,
      check_interval_ms: intervalMs,
      recovery_policy: { ...recoveryPolicy },
    }),
    start() {
      started = true;
      unsubscribe = harness.subscribeCommits(() => schedule());
      timer = setInterval(schedule, intervalMs);
      timer.unref();
      schedule();
    },
    async close() {
      stopped = true;
      clearInterval(timer);
      clearTimeout(recoveryTimer);
      unsubscribe?.();
      if (activeReconcile) await activeReconcile;
    },
  };
}
