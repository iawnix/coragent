import { executionItemContext, projectExecutionPlan, projectExecutionUsage } from "./execution-plan.mjs";
import { taskRecoveryPolicy } from "./recovery.mjs";
import {
  UserTasks,
  UserTask,
  ControlReceipt,
  UserControlFinalization,
  WaitFinalization,
  terminal,
  hash,
  copy,
  taskError,
  requireValue,
  stamp,
  changed,
  contextProjection,
  taskRecord,
  pendingJobEvents,
  createTaskStore,
} from "./controller-store.mjs";
import { createTaskReconciler } from "./controller-reconcile.mjs";
import { createTaskMutations } from "./controller-mutations.mjs";

export { UserTasks, UserTask, taskError };

/** Policy only: Pi owns all execution, submissions, transactions and recovery. */
export function createTaskController({
  harness,
  conversation,
  admission,
  LiveDoc,
  InboxDoc,
  kernel,
  queryKernel,
  workspaceId,
  sessionId,
  context,
  intervalMs = 30000,
  enabled = true,
  recoveryPolicy = taskRecoveryPolicy(),
  now = Date.now,
}) {
  const store = createTaskStore({ harness, conversation, admission, kernel, queryKernel, sessionId });
  const { currentTx, getCurrent, ownedJobs, pauseInTransaction } = store;

  async function ensureRuntime(ctx) {
    try {
      await kernel.ensureReady?.();
      if (queryKernel !== kernel) await queryKernel.ensureReady?.();
    } catch (error) {
      if (error?.code === "transport_closed" || ctx?.abortSignal?.aborted) throw error;
      // Pi owns this record. Recording an infrastructure failure must not need
      // the failed Python backend (as a task_update block would).
      await conversation.commit(async tx => {
        const { task } = await currentTx(tx);
        if (!task || !["active", "waiting", "completing"].includes(task.state)) return;
        if (task.execution_recovery?.reason === "runtime_transport"
          && task.execution_recovery.control_epoch === task.control_epoch) return;
        const live = await tx.doc(LiveDoc, conversation.id);
        task.execution_recovery = {
          state: "attention_required", phase: task.state === "completing" ? "delivery" : "research",
          failures: 1, submission_id: live?.run?.inputs?.[0] ?? null,
          control_epoch: task.control_epoch, reason: "runtime_transport",
          detail: String(error.message || error), failure_domain: "agent_runtime",
          failure_kind: "runtime_error", next_retry_at: null,
        };
        changed(task, "runtime_failure", "runtime", "Python backend recovery failed; automatic continuation is stopped");
      }, ctx);
      throw error;
    }
  }

  async function read({ user_task_id }, ctx) {
    const task = await harness.snapshot(UserTask, conversation.id, user_task_id, ctx);
    requireValue(task?.user_task_id, "task_not_found", "User task does not exist in this conversation");
    let jobs = [];
    try { if (task.execution_selection) jobs = await ownedJobs(task.user_task_id); }
    catch {
      ctx?.abortSignal?.throwIfAborted();
      return { ...taskRecord(task), execution_progress: null, execution_usage: null, execution_usage_error: "execution_usage_unavailable" };
    }
    return {
      ...taskRecord(task),
      execution_progress: projectExecutionPlan(task, jobs),
      ...(task.execution_selection ? { execution_usage: projectExecutionUsage(task, jobs) } : {}),
    };
  }

  async function toolRestriction(ctx, toolName, { effect } = {}) {
    const task = await getCurrent(ctx);
    const live = await harness.snapshot(LiveDoc, conversation.id, ctx);
    if (task && ["paused", "cancelled"].includes(task.state)) {
      const receipt = await harness.snapshot(UserControlFinalization, conversation.id, task.user_task_id, ctx);
      if (receipt?.control_epoch === task.control_epoch && receipt.submission_id === live?.run?.inputs[0]) {
        if (toolName === "job_cancel" || effect === "read") return null;
        return "The user stopped this task. Only read-only checks, Job cancellation and the final acknowledgement are permitted; do not launch work or create a replacement task.";
      }
    }
    if (task?.state === "waiting" && live?.run?.inputs?.length) {
      const receipt = await harness.snapshot(WaitFinalization, conversation.id, task.user_task_id, ctx);
      if (receipt?.control_epoch === task.control_epoch
        && receipt.submission_id === live.run.inputs[0]
        && live.run.inputs.every(id => receipt.submission_ids?.includes(id))) {
        return "The task is already waiting for owned Jobs to finish. Do not poll job_status or repeat task_update(wait); end this turn with a brief status reply so Monitor can wake the task automatically.";
      }
    }
    if (task?.execution_recovery?.phase !== "delivery") return null;
    if (live?.run?.inputs[0] !== task.completion_submission_id) return null;
    const record = await (await harness.submission(task.completion_submission_id, ctx)).status(ctx);
    if ((await admission.origin(record, ctx))?.producer !== "task_controller") return null;
    if (effect === "read") return null;
    return "Delivery recovery permits read-only tools and the final response. Existing completion evidence is retained; do not repeat calculations, writes or external delivery.";
  }

  const reconciler = createTaskReconciler({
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
    readTask: read,
    ensureRuntime,
  });
  admission.setPolicy(reconciler.policy);

  const mutations = createTaskMutations({
    store,
    harness,
    conversation,
    LiveDoc,
    kernel,
    workspaceId,
    sessionId,
    now,
    readTask: read,
    toolRestriction,
    settleCancellations: reconciler.settleCancellations,
    recordUserRecoveryProgress: reconciler.recordUserRecoveryProgress,
    schedule: reconciler.schedule,
  });

  const controller = {
    ensureRuntime,
    inputOrigin: (record, ctx) => admission.origin(record, ctx),
    toolRestriction,
    async cancelJob({ job_id, request_id }, ctx) {
      requireValue(typeof request_id === "string" && request_id.length > 0, "request_id_required", "Job cancellation requires a stable request_id");
      await conversation.commit(async tx => {
        const stored = await tx.doc(ControlReceipt, conversation.id, hash(request_id), null);
        const fingerprint = hash({ action: "cancel_job", job_id });
        if (stored.fingerprint) {
          requireValue(stored.fingerprint === fingerprint, "request_id_reused", "Cancellation identity belongs to another operation");
          return;
        }
        Object.assign(stored, { fingerprint, job_id });
        const index = await tx.doc(UserTasks, conversation.id);
        index.job_cancellations.push(request_id);
      }, ctx);
      return reconciler.settleJobCancellation(request_id, ctx);
    },
    assertExecutionAllowed: (record, origin, ctx) => conversation.commit(tx => reconciler.assertExecution(tx, record, origin), ctx),
    async prepareJobEvents(events, ctx) {
      const task = await getCurrent(ctx);
      const eligible = events.filter(event => task && !terminal.has(task.state)
        ? event.event.user_task_id === task.user_task_id
        : !task && !event.event.user_task_id);
      if (!eligible.length) return { events: [], basis: {} };
      const deferred = pendingJobEvents(task, eligible.map(event => event.event_id));
      if (deferred) return { events: [], basis: {}, deferred };
      const basis = task ? { task_revision: task.revision, control_epoch: task.control_epoch } : {};
      if (task?.state === "waiting") {
        const decision = await reconciler.checkWait(task);
        if (!decision.ready) return {
          events: [],
          basis: {},
          deferred: {
            code: "task_waiting",
            message: "The task's explicit Job wait has not completed; events remain pending",
            job_ids: task.wait.job_ids,
            mode: task.wait.mode,
          },
        };
        if (decision.recoveries) basis.wait_recoveries = decision.recoveries;
      }
      return { events: eligible, basis };
    },
    async current(ctx, { includeExecution = true } = {}) {
      const task = await getCurrent(ctx);
      if (!includeExecution || !task?.execution_selection) return task;
      let jobs;
      try { jobs = await ownedJobs(task.user_task_id); }
      catch {
        ctx?.abortSignal?.throwIfAborted();
        return { ...task, execution_progress: null, execution_usage: null, execution_usage_error: "execution_usage_unavailable" };
      }
      return { ...task, execution_progress: projectExecutionPlan(task, jobs), execution_usage: projectExecutionUsage(task, jobs) };
    },
    pauseInTransaction,
    async binding(ctx) {
      const restricted = await toolRestriction(ctx, "job_start");
      requireValue(!restricted, "task_not_active", restricted || "This run may only finalize the current task state");
      const task = await reconciler.settleWait(ctx);
      if (!task || terminal.has(task.state)) return null;
      requireValue(task.state === "active", "task_not_active", "Only an active user task may start new Jobs");
      return {
        user_task_id: task.user_task_id,
        execution_context: executionItemContext(task, task.active_execution_item),
      };
    },
    read,
    /** Bind the first research Node to an otherwise unbound active task.
     * This is a derived runtime convenience: it deliberately does not advance
     * the user-task revision, so a task_update using the task_begin revision
     * remains valid in the same model turn. Explicit set_research remains the
     * authority once a task already has a research scope. */
    async bindResearchNode(nodeId, ctx, expectedTaskId) {
      requireValue(typeof nodeId === "string" && /^node_[1-9][0-9]*$/.test(nodeId),
        "task_research_invalid", "Research binding requires an existing Node reference");
      return conversation.commit(async tx => {
        const { task } = await currentTx(tx);
        if (!task || !["active", "waiting"].includes(task.state)) return null;
        if (task.user_task_id !== expectedTaskId) return null;
        if (task.research.entry_node_ids.length || task.research.focus_node_ids.length) return null;
        if (task.audit.some(item => ["set_research", "research_bind"].includes(item.action))) return null;
        task.research = { entry_node_ids: [nodeId], focus_node_ids: [nodeId] };
        task.audit.push({ action: "research_bind", actor: "runtime", reason: "First Node bound as the task research focus", revision: task.revision, at: stamp() });
        task.updated_at = stamp();
        return { user_task_id: task.user_task_id, research: copy(task.research), auto_bound: true };
      }, ctx);
    },
    /** Persist only the derived Review pointer used by Monitor. Review facts
     * remain in the research store and do not advance the user-task revision. */
    async recordResearchContext(data, ctx, expectedTaskId = null) {
      const pointer = contextProjection(data);
      return conversation.commit(async tx => {
        const { task } = await currentTx(tx);
        if (!task || terminal.has(task.state) || expectedTaskId && task.user_task_id !== expectedTaskId) return null;
        const previous = task.research_context;
        const same = previous && ["brief_id", "state_digest", "brief_digest", "availability", "projection_status", "refresh_reason"]
          .every(key => previous[key] === pointer[key]);
        if (!same) task.research_context = pointer;
        return copy(task);
      }, ctx);
    },
    async list(ctx, { limit = 25, cursor, includeExecution = true } = {}) {
      const index = await harness.snapshot(UserTasks, conversation.id, ctx);
      const offset = cursor === undefined ? 0 : Number(cursor);
      requireValue(Number.isSafeInteger(offset) && offset >= 0, "invalid_cursor", "Task cursor must be a nonnegative integer");
      const ids = [...(index?.ids || [])].reverse();
      return {
        items: await Promise.all(ids.slice(offset, offset + limit).map(id => (
          includeExecution ? read({ user_task_id: id }, ctx)
            : harness.snapshot(UserTask, conversation.id, id, ctx).then(value => {
                requireValue(value?.user_task_id, "task_not_found", "User task does not exist in this conversation");
                return copy(taskRecord(value));
              })
        ))),
        next_cursor: offset + limit < ids.length ? String(offset + limit) : null,
      };
    },
    begin: mutations.begin,
    update: mutations.update,
    observeToolResults: mutations.observeToolResults,
    control: mutations.control,
    validateConsumption: reconciler.validateConsumption,
    completeJobEventConsumption: reconciler.completeJobEventConsumption,
    reconcile: reconciler.reconcile,
    async snapshot(ctx) { return { task: await getCurrent(ctx), automatic_continuation_enabled: enabled }; },
    health: reconciler.health,
    start: reconciler.start,
    close: reconciler.close,
  };
  return controller;
}
