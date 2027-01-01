import {
  resolveTaskExecution,
  resolveExecutionPlan,
  executionItemContext,
  executionLimits,
  pendingExecutionWork,
  validateExecutionLimits,
} from "./execution-plan.mjs";
import { Value } from "../runtime/typebox.mjs";
import shared from "../tools/tool-schemas.json" with { type: "json" };
import { verifyAssessment, checkCompletion } from "./assessment.mjs";
import { WORKFLOW_POLICY, verifyExecutionAcceptance } from "./workflow-policy.mjs";
import { classifyExecutionFailure, isHistoricalExecutionRecovery, isProviderQuotaRecovery, recoveryOwnsSubmission } from "./recovery.mjs";
import {
  UserTask,
  BlockFinalization,
  UserControlFinalization,
  WaitFinalization,
  UserRecoveryAttempt,
  terminal,
  copy,
  clearCompletion,
  taskError,
  requireValue,
  stamp,
  hasExecutionRequest,
  blockKinds,
  resultIdentity,
  artifactIdentity,
  jobIdentities,
  changed,
  recordProgress,
} from "./controller-store.mjs";

// The domain agent judges scientific plausibility. Core checks the declared
// alternatives and binds each finding to already verified stopping evidence.
function checkSearchReview(review, refs) {
  requireValue(review && Value.Check(shared.tools.task_update.properties.search_review, review),
    "task_search_review_required", "Review independent hypotheses, findings, alternatives, remaining budget and viable_routes");
  requireValue(review.attempts.every(attempt => refs.includes(attempt.evidence_ref)),
    "task_search_review_invalid", "Cite each reviewed hypothesis in the stopping evidence_refs");
  // Preserve case, charge signs and grouping that can distinguish scientific labels.
  const normalize = text => text.replace(/^[\s.,!?;:。，、！？；：…"'“”‘’「」『』]+|[\s.,!?;:。，、！？；：…"'“”‘’「」『』]+$/gu, "")
    .replace(/\s+/gu, " ");
  const hypotheses = new Set(), findings = new Set();
  for (const attempt of review.attempts) {
    const hypothesis = normalize(attempt.hypothesis);
    const observation = normalize(attempt.finding);
    requireValue(hypothesis && observation, "task_search_review_invalid",
      "A hypothesis and its finding must contain more than punctuation");
    const finding = JSON.stringify([attempt.evidence_ref, observation]);
    requireValue(!hypotheses.has(hypothesis) && !findings.has(finding), "task_search_review_invalid",
      "Group retries under one hypothesis. Do not count the same finding and evidence as independent searches");
    hypotheses.add(hypothesis);
    findings.add(finding);
  }
  requireValue(!review.viable_routes.length, "task_replan_required",
    "An authorized alternative remains feasible within budget. Revise the plan and test it before declaring exhaustion");
}

const settledExecutionStates = new Set(["succeeded", "failed", "timed_out"]);
function hasSettledManagedJob(jobs) {
  return jobs.some(job => {
    if (!settledExecutionStates.has(job?.state) || job.execution_conflict) return false;
    if (job.collection_state === "complete") return true;
    if (job.state === "succeeded" || job.collection_state !== "partial") return false;
    const errors = Array.isArray(job.output_validation?.errors) ? job.output_validation.errors : [];
    return !errors.some(error => ["permission", "transport"].includes(error?.error));
  });
}

export function createTaskMutations({
  store,
  harness,
  conversation,
  LiveDoc,
  kernel,
  workspaceId,
  sessionId,
  now,
  readTask,
  toolRestriction,
  settleCancellations,
  recordUserRecoveryProgress,
  schedule,
}) {
  const { currentTx, getCurrent, ownedJobs, sourceRecords, verifyResearch, verifyEvidence, receipt, readReceipt } = store;

  async function begin(params, requestId, ctx) {
    const restricted = await toolRestriction(ctx, "task_begin");
    requireValue(!restricted, "task_not_active", restricted || "This run may only finalize the current task state");
    const replayed = await readReceipt(requestId, params, ctx);
    if (replayed !== null) return replayed;
    const sources = await sourceRecords(params.source_submission_ids, ctx);
    const execution = hasExecutionRequest(params) ? await resolveTaskExecution(kernel, params, sources) : null;
    requireValue(new Set(params.criteria.map(c => c.id)).size === params.criteria.length, "task_criteria_invalid", "Criterion IDs must be unique");
    const existingBefore = await getCurrent(ctx);
    requireValue(!existingBefore || terminal.has(existingBefore.state), "task_already_exists", "This conversation already has a nonterminal user task; update it");
    // Allocate the idempotent task identifier before opening the Pi SQLite commit
    // so cross-process Python IPC never runs inside a durable transaction.
    const { identifier: id } = await kernel.execute_command("research_allocate_task", { session_id: sessionId, request_id: requestId });
    return conversation.commit(tx => receipt(tx, requestId, params, async () => {
      const { index, task: existing } = await currentTx(tx);
      requireValue(!existing || terminal.has(existing.state), "task_already_exists", "This conversation already has a nonterminal user task; update it");
      const task = await tx.doc(UserTask, conversation.id, id, null);
      Object.assign(task, {
        schema_version: "coragent-user-task/7",
        workflow_policy: WORKFLOW_POLICY,
        user_task_id: id,
        workspace_id: workspaceId,
        session_id: sessionId,
        conversation_id: conversation.id,
        title: params.title,
        objective: params.objective,
        sources,
        criteria: params.criteria,
        execution_target: execution?.selection.target ?? null,
        execution_selection: execution?.selection ?? null,
        execution_policy: execution?.policy ?? null,
        execution_plan: null,
        active_execution_item: null,
        requirements_revision: 1,
        next_action: params.next_action || "Read the current requirements and perform the first concrete evidence-producing action.",
        state: "active",
        reason: null,
        revision: 1,
        control_epoch: 1,
        wait: null,
        progress: null,
        progress_version: 0,
        completion: null,
        completion_outcome: null,
        completion_stop_basis: null,
        execution_recovery: null,
        block_details: null,
        research: { entry_node_ids: [], focus_node_ids: [] },
        research_context: null,
        progress_identities: [],
        event_inputs: [],
        continuation: { sequence: 0, reservation: null, no_progress: 0 },
        audit: [],
        created_at: stamp(),
        updated_at: stamp(),
      });
      index.current = id;
      index.ids.push(id);
      index.automatic_suppressed = false;
      return copy(task);
    }), ctx);
  }

  async function control({ user_task_id, action, request_id, expected_revision, jobs }, ctx, userInstruction = null) {
    requireValue(["pause", "resume", "cancel"].includes(action), "task_action_invalid", "Unknown task control action");
    if (action === "cancel") requireValue(["keep", "cancel"].includes(jobs), "task_cancel_policy_required", "Specify jobs=keep or jobs=cancel");
    else requireValue(jobs === undefined, "task_cancel_policy_invalid", "Job policy belongs only to cancellation");
    const result = await conversation.commit(tx => receipt(tx, request_id,
      userInstruction?.payload || { user_task_id, action, expected_revision, jobs }, async () => {
        const { index, task } = await currentTx(tx);
        requireValue(task?.user_task_id === user_task_id && (!terminal.has(task.state) || task.state === "partial" && action === "resume"), "task_not_active", "Task is not the current nonterminal task");
        requireValue(task.revision === expected_revision, "task_revision_conflict", "Read the current task revision before controlling it");
        const live = await tx.doc(LiveDoc, conversation.id);
        if (userInstruction) {
          requireValue(task.control_epoch === userInstruction.control_epoch, "task_superseded", "Task control changed during source verification");
          requireValue(userInstruction.sources.some(source => source.submission_id === index.latest_user_submission_id)
            && userInstruction.sources.every(source => live.run?.inputs.includes(Number(source.submission_id))),
          "task_control_source_invalid", "Cite the latest actual user instruction consumed by this run; automatic inputs and historical instructions cannot control a task");
          task.sources.push(...userInstruction.sources.filter(source => !task.sources.some(previous => previous.submission_id === source.submission_id)));
        }
        if (task.state === "partial" && action === "resume") {
          task.completion_history = [...(task.completion_history || []), {
            completion: copy(task.completion),
            outcome: task.completion_outcome,
            stop_basis: copy(task.completion_stop_basis),
            closed_at: task.updated_at,
          }];
          clearCompletion(task);
        }
        task.control_epoch += 1;
        task.state = action === "resume" ? "active" : action === "pause" ? "paused" : "cancelled";
        task.reason = action === "resume" ? null : `User requested ${action}`;
        task.block_details = null;
        index.automatic_suppressed = action !== "resume";
        if (action !== "resume") {
          task.wait = null;
          task.execution_recovery = null;
          if (userInstruction) {
            const finalization = await tx.doc(UserControlFinalization, conversation.id, task.user_task_id, null);
            Object.assign(finalization, {
              control_epoch: task.control_epoch,
              submission_id: live.run.inputs[0],
              submission_ids: [...live.run.inputs],
            });
          }
        }
        if (action === "resume") {
          task.continuation.no_progress = 0;
          task.wait = null;
          task.execution_recovery = null;
          if (task.completion && task.completion_submission_id !== undefined) {
            task.state = "completing";
            task.completion_control_epoch = task.control_epoch;
            task.execution_recovery = {
              state: "retrying",
              phase: "delivery",
              failures: 0,
              submission_id: task.completion_submission_id,
              control_epoch: task.control_epoch,
              reason: "user_resume",
              detail: null,
              next_retry_at: new Date(now()).toISOString(),
            };
          }
        }
        if (action === "cancel") {
          task.cancel_jobs = { policy: jobs, discovery_pending: jobs === "cancel", pending: [], receipts: {}, uncertain: [], acknowledged: [], errors: {} };
          if (jobs === "cancel") index.cancellation_tasks.push(task.user_task_id);
          if (live.run && !userInstruction) {
            const runTask = await tx.task(live.run.taskId);
            if (runTask && runTask.state.status !== "terminal") tx.setTask({ ...runTask, abortRequested: true });
          }
        }
        changed(task, action, "user", task.reason);
        return { task: copy(task), jobs_policy: jobs || null };
      }), ctx);
    if (action === "cancel" && jobs === "cancel") {
      await settleCancellations(await readTask({ user_task_id }, ctx), ctx);
      result.task = await readTask({ user_task_id }, ctx);
      result.job_cancellations = Object.values(result.task.cancel_jobs.receipts);
    }
    harness.resume();
    schedule();
    return result;
  }

  async function update(params, requestId, ctx) {
    const replayed = await readReceipt(requestId, params, ctx);
    if (replayed !== null) return replayed;
    const basis = await getCurrent(ctx);
    if (params.action === "apply_user_control") {
      const sources = await sourceRecords(params.source_submission_ids, ctx);
      requireValue(basis, "task_not_active", "No current task exists");
      return control({
        user_task_id: basis.user_task_id,
        action: params.control,
        request_id: requestId,
        expected_revision: params.expected_revision,
        jobs: params.jobs,
      }, ctx, { sources, payload: params, control_epoch: basis.control_epoch });
    }
    const deadEnd = params.action === "block" && params.block_kind === "scientific_dead_end";
    const exhausted = params.action === "propose_completion" && params.completion_outcome === "partial"
      && params.stop_basis?.kind === "search_exhausted";
    requireValue(deadEnd || exhausted || params.search_review === undefined,
      "task_search_review_invalid", "Only scientific_dead_end and search_exhausted take search_review");
    const settingLimits = params.action === "set_execution_limits";
    const sources = params.action === "refine" || settingLimits ? await sourceRecords(params.source_submission_ids, ctx) : null;
    requireValue(basis && !terminal.has(basis.state), "task_not_active", "No nonterminal task exists");
    const limits = settingLimits ? validateExecutionLimits(params.execution_limits) : null;
    if (settingLimits) {
      requireValue(basis.execution_selection, "execution_selection_required", "Bind execution before adjusting its limits");
      requireValue(typeof params.reason === "string" && params.reason.trim(), "task_reason_required", "Explain the user-directed limit adjustment");
    }
    requireValue(params.action === "set_research" || params.research === undefined, "task_research_invalid", "Research bindings use set_research");
    const bindingExecution = params.action === "bind_execution" || params.action === "set_execution_plan" && !basis.execution_selection;
    requireValue(params.action !== "bind_execution" || !basis.execution_selection, "execution_already_bound",
      "The task already has a calculation destination; use refine with a new user instruction to change it");
    const changingTarget = hasExecutionRequest(params);
    requireValue(bindingExecution || ["refine", "correct_execution"].includes(params.action) || !changingTarget,
      "task_constraint_invalid", "Execution target changes require refine and a new user source");
    requireValue(!changingTarget || !basis.execution_plan, "execution_policy_pinned", "An existing plan pins its placement policy");
    if (params.action === "correct_execution") requireValue(basis.execution_selection,
      "execution_selection_required", "Use bind_execution to choose the first calculation destination");
    const execution = bindingExecution || changingTarget
      ? await resolveTaskExecution(kernel, params, params.action === "refine" ? sources : basis.sources, basis) : null;
    const selection = execution?.selection ?? null, policy = execution?.policy ?? null;
    if (params.action === "correct_execution") requireValue(params.reason?.trim() && selection
      && selection.selection_mode === "explicit", "execution_correction_invalid", "Correction needs the original explicit instruction and an audit reason");
    const rejecting = params.action === "reject_execution_item";
    const assessingItem = rejecting || params.action === "complete_execution_item";
    const planJobs = assessingItem || ["set_execution_plan", "select_execution_item"].includes(params.action)
      ? await ownedJobs(basis.user_task_id) : [];
    const blockJobs = deadEnd && basis.execution_plan
      ? await ownedJobs(basis.user_task_id) : [];
    const executionPlan = params.action === "set_execution_plan"
      ? await resolveExecutionPlan(kernel, params.execution_plan, policy || basis.execution_policy, basis.execution_plan, planJobs, basis) : null;
    if (params.action === "select_execution_item") executionItemContext(basis, params.execution_item_id);
    let withdrawal;
    if (executionPlan) {
      const details = params.execution_plan.withdrawal;
      requireValue(params.execution_plan.items.length || details, "execution_plan_invalid",
        "An empty revision needs a documented withdrawal of unsubmitted work");
      if (details !== undefined) {
        const remaining = new Set(executionPlan.items.map(item => item.id));
        const removed = (basis.execution_plan?.items || []).filter(item => !remaining.has(item.id));
        requireValue(removed.length && Value.Check(shared.tools.task_update.properties.execution_plan.properties.withdrawal, details),
          "execution_plan_invalid", "Omit the invalid unsubmitted items and cite a preflight Result or Artifact with a reason");
        const identities = await verifyEvidence([details.evidence_ref], ctx,
          { completion: true, current: true, userTaskId: basis.user_task_id });
        withdrawal = { ...details, item_ids: removed.map(item => item.id), evidence_identities: identities };
      }
    }
    let itemAcceptance = null, rejection = null;
    if (assessingItem) {
      requireValue(basis.execution_plan,
        "execution_plan_invalid", "Create an execution plan before assessing an execution item");
      executionItemContext(basis, params.execution_item_id);
      const job = planJobs.findLast(row => row.execution_item?.id === params.execution_item_id);
      const item = basis.execution_plan.items.find(row => row.id === params.execution_item_id);
      itemAcceptance = await verifyExecutionAcceptance({ kernel, task: basis, item, job, params, verifyEvidence, ctx });
      if (rejecting) {
        // The journal orders publications even when the host clocks differ or timestamps coincide.
        const { index_sequence } = await kernel.execute_command("research_search", { kind: "result", limit: 1 });
        requireValue(Number.isSafeInteger(index_sequence) && index_sequence >= 0,
          "execution_item_rejection_invalid", "Cannot establish the research journal position for this review");
        rejection = { job_id: job.job_id, receipt_id: job.latest_result_receipt_ref, reason: params.reason,
          review_sequence: index_sequence,
          artifact_ids: params.artifact_ids, evidence_refs: params.evidence_refs,
          evidence_identities: itemAcceptance.evidence_identities };
      }
    }
    if (params.criteria) requireValue(new Set(params.criteria.map(c => c.id)).size === params.criteria.length,
      "task_criteria_invalid", "Criterion IDs must be unique");
    if (params.action === "set_research") await verifyResearch(params.research);
    const identities = params.action === "progress" ? await verifyEvidence(params.evidence_refs, ctx, { userTaskId: basis?.user_task_id }) : [];
    if (params.action === "block") {
      requireValue(typeof params.reason === "string" && params.reason.trim(), "task_reason_required", "A blocker needs an explanation");
      requireValue(blockKinds.has(params.block_kind), "task_block_invalid", "A blocker needs a supported block_kind");
      requireValue(typeof params.resume_when === "string" && params.resume_when.trim(), "task_block_invalid", "A blocker needs a concrete resume_when condition");
      const pendingBlockers = deadEnd ? pendingExecutionWork(basis, blockJobs) : [];
      const pendingBlockerSummary = pendingBlockers
        .map(item => `${item.item_id} (${item.job_id || "unsubmitted"}: ${item.reason}; ${item.action})`).join("; ");
      requireValue(!pendingBlockers.length, "task_replan_required",
        `The execution plan still has pending work. Blocked items: ${pendingBlockerSummary}. Resolve pending work or revise invalid drafts before declaring a scientific dead end`);
      const requiresEvidence = params.block_kind !== "missing_user_input";
      requireValue(!requiresEvidence || Array.isArray(params.evidence_refs) && params.evidence_refs.length > 0,
        "task_block_evidence_required", "This blocker kind requires evidence_refs");
      const blockEvidence = params.evidence_refs
        ? await verifyEvidence(params.evidence_refs, ctx, { current: deadEnd, userTaskId: basis?.user_task_id }) : [];
      requireValue(!requiresEvidence || blockEvidence.length > 0,
        "task_block_evidence_required", "A blocker needs verified Result, Artifact or owned Job evidence; plans and notes alone are insufficient");
      if (deadEnd) checkSearchReview(params.search_review, params.evidence_refs);
    }
    let assessed = null, stopIdentities;
    if (params.action === "propose_completion") {
      checkCompletion(basis, params);
      for (const item of params.completion) await verifyEvidence(item.evidence_refs, ctx, { completion: true, userTaskId: basis.user_task_id });
      assessed = await Promise.all(params.completion.map(item => verifyAssessment(kernel, basis, item, verifyEvidence, ctx)));
      const jobs = await ownedJobs(basis.user_task_id);
      requireValue(jobs.every(job => ["succeeded", "failed", "timed_out", "cancelled"].includes(job.state)),
        "task_jobs_unsettled", "Reconcile outstanding Jobs before closing the task");
      if (params.completion_outcome === "partial") {
        const stop = params.stop_basis;
        if (stop.kind === "user_requested") {
          const userSources = await sourceRecords(stop.source_submission_ids, ctx);
          requireValue(userSources.some(source => source.text.includes(stop.source_text || "\0")),
            "task_source_invalid", "Partial closure must quote the user's stopping instruction");
        } else {
          if (exhausted) {
            const pendingBlockers = pendingExecutionWork(basis, jobs);
            const pendingBlockerSummary = pendingBlockers
              .map(item => `${item.item_id} (${item.job_id || "unsubmitted"}: ${item.reason}; ${item.action})`).join("; ");
            requireValue(!pendingBlockers.length, "task_replan_required",
              `The execution plan still has pending work. Blocked items: ${pendingBlockerSummary}. Resolve pending work or revise invalid drafts before partial closure`);
          }
          stopIdentities = await verifyEvidence(stop.evidence_refs, ctx, { completion: true, current: exhausted, userTaskId: basis.user_task_id });
          if (exhausted) {
            const assessments = new Set(params.completion.map(item => item.assessment_ref));
            checkSearchReview(params.search_review, stop.evidence_refs.filter(ref => !assessments.has(ref)));
          }
        }
        if (exhausted) {
          requireValue(hasSettledManagedJob(jobs),
            "task_search_without_execution",
            "Search exhaustion needs at least one executed and collected managed Job. Run a deterministic preflight or calculation as a managed Job before closing the task");
        }
      }
      requireValue(jobs.every(job => !job.execution_conflict),
        "task_jobs_unsettled", "Reconcile conflicted Jobs before closing the task");
    }
    if (params.action === "wait") {
      requireValue(typeof params.next_action === "string" && params.next_action.trim(),
        "task_wait_invalid", "Wait must state the next action after the cited Jobs finish");
      const task = await getCurrent(ctx);
      const jobs = await ownedJobs(task?.user_task_id);
      requireValue(params.wait?.job_ids?.length && params.wait.job_ids.every(id => jobs.some(job => job.job_id === id)),
        "task_wait_invalid", "Wait must cite Jobs owned by the current user task");
    }
    return conversation.commit(tx => receipt(tx, requestId, params, async () => {
      const { task } = await currentTx(tx);
      requireValue(task && !terminal.has(task.state), "task_not_active", "No nonterminal task exists");
      requireValue(task.revision === params.expected_revision, "task_revision_conflict", "Read current task before updating it");
      requireValue(task.user_task_id === basis?.user_task_id && task.control_epoch === basis.control_epoch,
        "task_superseded", "Task control changed while references were being verified");
      requireValue(task.state !== "paused", "task_paused", "Only the user may resume a paused task");
      requireValue(task.state !== "blocked" || ["refine", "correct_execution", "progress", "set_research", "block", "set_execution_limits"].includes(params.action),
        "task_blocked", "Resolve the blocker with refine and the new user submission ID before continuing work");
      let auditDetails = {};
      if (settingLimits) {
        requireValue(sources.some(source => !task.sources.some(previous => previous.submission_id === source.submission_id)),
          "task_source_required", "Adjusting execution limits requires a new user instruction");
        const before = executionLimits(task.execution_policy);
        task.execution_policy = { ...task.execution_policy, ...limits };
        auditDetails = {
          execution_limits_before: before,
          execution_limits_after: executionLimits(task.execution_policy),
          source_submission_ids: sources.map(source => source.submission_id),
        };
        task.sources.push(...sources);
        task.control_epoch += 1;
        if (task.state === "blocked" && task.block_details?.kind === "budget_exhausted") {
          task.state = "active";
          task.reason = null;
          task.wait = null;
          task.block_details = null;
          task.execution_recovery = null;
          task.continuation.no_progress = 0;
        }
        if (task.state === "completing") {
          task.state = "active";
          clearCompletion(task);
        }
        if (params.next_action !== undefined) task.next_action = params.next_action;
      } else if (params.action === "refine") {
        if (params.objective !== undefined || params.criteria !== undefined || changingTarget) {
          requireValue(sources.some(source => !task.sources.some(previous => previous.submission_id === source.submission_id)),
            "task_source_required", "Changing the agreed scope requires a new user instruction; partial evidence does not reduce delivery criteria");
        }
        if (task.state === "blocked" || task.execution_recovery) {
          requireValue(sources.some(source => !task.sources.some(previous => previous.submission_id === source.submission_id)),
            "task_source_required", "Resuming blocked research or failed execution requires a new user instruction resolving the issue");
          task.state = "active";
          task.reason = null;
          task.wait = null;
          task.continuation.no_progress = 0;
        }
        if (params.objective !== undefined) task.objective = params.objective;
        if (params.criteria !== undefined) task.criteria = params.criteria;
        if (selection) {
          task.execution_target = selection.target;
          task.execution_selection = selection;
        }
        if (policy) {
          requireValue(!task.execution_plan, "execution_policy_pinned", "An existing plan pins its placement policy");
          task.execution_policy = policy;
        }
        if (params.objective !== undefined || params.criteria !== undefined) task.requirements_revision += 1;
        task.execution_recovery = null;
        task.block_details = null;
        clearCompletion(task);
        if (task.state === "completing") task.state = "active";
        task.sources.push(...sources);
        task.control_epoch += 1;
        if (params.next_action !== undefined) task.next_action = params.next_action;
      } else if (params.action === "correct_execution") {
        requireValue(JSON.stringify(selection.target) !== JSON.stringify(task.execution_target), "execution_correction_invalid", "Correction must fix a different target, not silently accept changed routing");
        task.execution_target = selection.target;
        task.execution_selection = selection;
        task.execution_policy = policy;
        task.control_epoch += 1;
        clearCompletion(task);
        if (task.state === "completing") task.state = "active";
      } else if (params.action === "bind_execution") {
        task.execution_target = selection.target;
        task.execution_selection = selection;
        task.execution_policy = policy;
        task.control_epoch += 1;
      } else if (params.action === "set_execution_plan") {
        const previousIds = new Set((task.execution_plan?.items || []).map(row => row.id));
        const addedItems = executionPlan.items.some(row => !previousIds.has(row.id));
        if (execution) {
          task.execution_target = selection.target;
          task.execution_selection = selection;
          task.execution_policy = policy;
        }
        if (withdrawal) auditDetails.withdrawal = withdrawal;
        task.execution_plan = executionPlan;
        task.active_execution_item = null;
        task.control_epoch += 1;
        if (addedItems) await recordUserRecoveryProgress(tx, task, { syncEpoch: true });
      } else if (params.action === "select_execution_item") {
        task.active_execution_item = params.execution_item_id;
      } else if (assessingItem) {
        const item = task.execution_plan.items.find(row => row.id === params.execution_item_id);
        auditDetails = { execution_item_id: item.id, job_id: itemAcceptance.job_id,
          receipt_id: itemAcceptance.receipt_id ?? null, artifact_ids: params.artifact_ids, evidence_refs: params.evidence_refs };
        if (item.rejection && item.rejection.review_sequence === undefined) {
          // Older decisions only kept their evidence on the live plan item.
          auditDetails.previous_rejection = item.rejection;
        }
        if (rejection) {
          auditDetails.review_sequence = rejection.review_sequence;
          item.rejection = { ...rejection, at: stamp() };
        } else {
          delete item.rejection;
          item.completion = { artifact_ids: params.artifact_ids, evidence_refs: params.evidence_refs,
            acceptance: itemAcceptance, at: stamp() };
        }
        if (task.active_execution_item === item.id) task.active_execution_item = null;
        await recordUserRecoveryProgress(tx, task);
      } else if (params.action === "progress") {
        if (recordProgress(task, identities)) await recordUserRecoveryProgress(tx, task);
        task.progress = { summary: params.reason ?? null, evidence_refs: params.evidence_refs, at: stamp() };
        if (params.next_action !== undefined) task.next_action = params.next_action;
      } else if (params.action === "set_research") {
        task.research = copy(params.research);
      } else if (params.action === "wait") {
        const nextAction = params.next_action.trim();
        const sameWait = task.state === "waiting"
          && task.wait?.mode === params.wait.mode
          && JSON.stringify([...(task.wait?.job_ids || [])].sort()) === JSON.stringify([...params.wait.job_ids].sort())
          && task.next_action === nextAction;
        if (sameWait) {
          throw Object.assign(taskError(
            "task_already_waiting",
            "The task is already waiting on these Jobs with the same next_action. End this turn with a brief status reply; Monitor will wake the task automatically.",
          ), { failure_class: "conflict" });
        }
        const live = await tx.doc(LiveDoc, conversation.id);
        if (live.run?.inputs?.length) {
          const finalization = await tx.doc(WaitFinalization, conversation.id, task.user_task_id, null);
          Object.assign(finalization, {
            submission_id: live.run.inputs[0],
            submission_ids: [...live.run.inputs],
            control_epoch: task.control_epoch,
          });
        }
        task.state = "waiting";
        task.wait = params.wait;
        task.next_action = nextAction;
        task.block_details = null;
      } else if (params.action === "block") {
        requireValue(params.reason, "task_reason_required", "A blocker needs an explanation");
        const live = await tx.doc(LiveDoc, conversation.id);
        const attempt = await tx.doc(UserRecoveryAttempt, conversation.id, task.user_task_id, null);
        const recoveryRun = recoveryOwnsSubmission(task.execution_recovery, live.run?.inputs || [])
          || Boolean(attempt.submission_id && live.run?.inputs?.includes(attempt.submission_id));
        const quotaOutage = isProviderQuotaRecovery(task.execution_recovery, params.reason);
        if (quotaOutage && params.block_kind === "execution_failure") {
          throw taskError("task_block_kind_invalid", "Provider quota outages require block_kind='resource_unavailable', not 'execution_failure'");
        }
        if (recoveryRun && isHistoricalExecutionRecovery(task.execution_recovery)
          && (params.block_kind === "execution_failure"
            || (params.block_kind === "resource_unavailable" && !quotaOutage))) {
          const reservation = task.continuation.reservation;
          const automaticBaseline = reservation && live.run.inputs.includes(reservation.submission_id)
            ? reservation.progress_version : null;
          const userBaseline = attempt.submission_id && live.run.inputs.includes(attempt.submission_id)
            ? attempt.progress_version : null;
          const baseline = automaticBaseline ?? userBaseline ?? task.progress_version;
          requireValue(task.progress_version > baseline, "task_recovery_active",
            "This run is recovering a previous model request; record new evidence before declaring an execution failure");
        }
        const finalization = await tx.doc(BlockFinalization, conversation.id, task.user_task_id, null);
        const failureDetails = quotaOutage && params.block_kind === "resource_unavailable"
          ? { ...classifyExecutionFailure(task.execution_recovery), submission_id: task.execution_recovery.submission_id } : {};
        // Generation task IDs change after tools; Pi input IDs identify the continuing run.
        Object.assign(finalization, {
          submission_id: live.run?.inputs[0] ?? null,
          submission_ids: live.run?.inputs ?? [],
          control_epoch: task.control_epoch,
        });
        task.state = "blocked";
        task.reason = params.reason;
        task.wait = null;
        task.block_details = { kind: params.block_kind, resume_when: params.resume_when, evidence_refs: params.evidence_refs ?? [],
          ...(deadEnd ? { search_review: copy(params.search_review) } : {}), ...failureDetails };
        task.execution_recovery = null;
        clearCompletion(task);
      } else if (params.action === "propose_completion") {
        const live = await tx.doc(LiveDoc, conversation.id);
        requireValue(live.run?.inputs.length, "task_completion_run_required", "Completion must be delivered in an active model run");
        task.state = "completing";
        task.wait = null;
        task.completion = assessed;
        task.completion_outcome = params.completion_outcome;
        task.completion_stop_basis = exhausted
          ? { ...params.stop_basis, search_review: copy(params.search_review), evidence_identities: stopIdentities } : params.stop_basis || null;
        task.completion_submission_id = live.run.inputs[0];
        task.completion_control_epoch = task.control_epoch;
        task.execution_recovery = null;
      } else throw taskError("task_action_invalid", "Unknown task update action");
      changed(task, params.action, "agent", params.reason || null, auditDetails);
      return copy(task);
    }), ctx);
  }

  async function observeToolResults(entries, ctx) {
    const basis = await getCurrent(ctx);
    if (!basis || !["active", "waiting"].includes(basis.state)) return;
    const substantive = new Set(["research_result", "artifact_create", "artifact_register", "job_start", "job_status", "job_collect", "job_reconcile", "job_cancel"]);
    const observations = [], refs = [], identities = [];
    for (const entry of entries) for (const message of entry.model || []) {
      if (message.role !== "toolResult" || message.isError || !substantive.has(message.toolName)) continue;
      const result = message.details.result;
      if (message.toolName === "research_result") {
        refs.push(result.result.id);
        identities.push(resultIdentity(result.result.id));
      } else if (message.toolName.startsWith("artifact_")) {
        refs.push(result.artifact_id);
        identities.push(artifactIdentity(result));
      } else if (result.accepted !== false) observations.push(result);
    }
    // Successful tool receipts already attest immutable products. Only Job
    // ownership needs a read; queries of historical Jobs remain valid tools.
    const jobs = observations.length ? await ownedJobs(basis.user_task_id) : [];
    for (const observed of observations) {
      const job = jobs.find(item => item.job_id === observed.job_id);
      if (job) {
        refs.push(job.job_id);
        identities.push(...jobIdentities(job, observed));
      }
    }
    if (!refs.length) return;
    await conversation.commit(async tx => {
      const { task } = await currentTx(tx);
      if (task?.user_task_id !== basis.user_task_id || task.control_epoch !== basis.control_epoch || !["active", "waiting"].includes(task.state)) return;
      if (!recordProgress(task, [...new Set(identities)])) return;
      await recordUserRecoveryProgress(tx, task);
      task.progress = {
        summary: "Recorded new research evidence or execution milestone",
        evidence_refs: [...new Set(refs)],
        at: stamp(),
      };
      changed(task, "tool_progress", "runtime", task.progress.summary);
    }, ctx);
  }

  return { begin, update, observeToolResults, control };
}
