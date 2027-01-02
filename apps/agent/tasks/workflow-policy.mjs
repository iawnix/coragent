// Research acceptance policy, separate from transaction, ownership and user-control
// invariants. Persisted tasks must declare the supported policy explicitly.
export const WORKFLOW_POLICY = "research-evidence/1";
const policy = Object.freeze({
  id: WORKFLOW_POLICY,
  assessmentSchema: "task-assessment/1",
  assessmentMaxBytes: 100000,
  assessmentMaxChecks: 64,
  executionAcceptance: "scientific_result",
});
const requirePolicy = (ok, code, message) => {
  if (!ok) throw Object.assign(new Error(message), { code });
};

export function workflowPolicy(task) {
  requirePolicy(task?.workflow_policy === WORKFLOW_POLICY,
    "task_workflow_policy_unsupported", "Task requires workflow_policy=research-evidence/1; old tasks are not migrated");
  return policy;
}

export function newExecutionAcceptance(task) {
  return { mode: workflowPolicy(task).executionAcceptance,
    reason: "Validate the scientific result before releasing dependent work." };
}

export function executionAcceptance(value) {
  requirePolicy(value && typeof value === "object" && !Array.isArray(value)
    && Object.keys(value).every(key => ["mode", "reason"].includes(key))
    && ["scientific_result", "artifact_integrity"].includes(value.mode)
    && typeof value.reason === "string" && value.reason.trim().length > 0,
  "execution_plan_invalid", "Execution acceptance needs a supported mode and a nonempty reason");
  return { mode: value.mode, reason: value.reason };
}

async function reviewResults(kernel, rejection, refs) {
  const candidates = new Set(refs.filter(ref => ref.startsWith("result_")));
  if (!rejection) return candidates;
  for (const ref of rejection.rejected_result_refs ?? []) candidates.delete(ref);
  if (rejection.review_sequence === undefined) return candidates; // Legacy timestamps checked on read.

  const fresh = new Set();
  let offset = 0;
  while (candidates.size && offset != null) {
    const page = await kernel.execute_command("research_search", {
      kind: "result", after_sequence: rejection.review_sequence, limit: 100, offset,
    });
    for (const { ref, sequence } of page.records) {
      if (sequence > rejection.review_sequence && candidates.delete(ref)) fresh.add(ref);
    }
    offset = page.next_offset;
  }
  return fresh;
}

function unsettledJobMessage(job) {
  if (!job || job.execution_conflict || job.state === "unknown")
    return "Check task_read and reconcile the missing, unknown or conflicting Job before retrying or assessing it.";
  if (["failed", "timed_out", "cancelled"].includes(job.state))
    return `Job ${job.job_id} is ${job.state}. Collect available diagnostics and inspect the failure. `
      + "Both complete_execution_item and reject_execution_item require a successful Job. "
      + "For an authorized retry keep the item and work_id, use a new request_id for changed inputs or repeat for identical work.";
  if (job.state === "succeeded")
    return `Job ${job.job_id} succeeded. Finish job_collect before assessment. Retry collection only if transfer failed.`;
  return `Job ${job.job_id} is ${job.state}. Wait for terminal status and collect outputs before assessment.`;
}

export async function verifyExecutionAcceptance({ kernel, task, item, job, params, verifyEvidence, ctx }) {
  workflowPolicy(task);
  const acceptance = executionAcceptance(item.acceptance);
  requirePolicy(job?.state === "succeeded" && job.collection_state === "complete" && !job.execution_conflict,
    "execution_item_unsettled", unsettledJobMessage(job));
  requirePolicy(Array.isArray(params.artifact_ids) && params.artifact_ids.length > 0
    && params.artifact_ids.every(id => job.artifact_refs.includes(id)),
  "execution_item_artifacts_invalid", "Handoff artifacts must come from the item's collected Job");
  requirePolicy(Array.isArray(params.evidence_refs) && params.evidence_refs.length > 0,
    "task_evidence_required", "Execution acceptance requires evidence references");
  if (params.action === "reject_execution_item") {
    requirePolicy(acceptance.mode === "scientific_result",
      "execution_item_rejection_invalid", "reject_execution_item requires scientific_result acceptance");
    requirePolicy(params.reason?.trim() && job.latest_result_receipt_ref,
      "execution_item_rejection_invalid", "Explain the negative assessment of a collected scientific result");
  }
  if (acceptance.mode === "scientific_result") {
    requirePolicy(params.evidence_refs.some(ref => ref.startsWith("result_")),
      "execution_item_validation_required", "Publish the scientific assessment as a Result before recording the decision");
    const cited = new Set();
    for (const ref of await reviewResults(kernel, item.rejection, params.evidence_refs)) {
      let offset = 0, text = "";
      do {
        const page = await kernel.execute_command("research_read", { ref, offset, limit: 32000 });
        text += page.text;
        offset = page.next_offset;
      } while (offset !== null);
      const result = JSON.parse(text);
      if (item.rejection && item.rejection.review_sequence === undefined
        && !(Date.parse(result.created_at) > Date.parse(item.rejection.at))) continue;
      for (const artifact of [...result.inputs, ...result.evidence_refs]) cited.add(artifact);
    }
    const missing = params.artifact_ids.filter(id => !cited.has(id));
    requirePolicy(!missing.length, "execution_item_validation_unrelated",
      "Validation Results published after any prior rejection must cite every handoff Artifact as input or evidence. "
      + `Missing from Result inputs or evidence_refs: ${missing.join(", ")}`);
  } else {
    requirePolicy(params.artifact_ids.every(id => params.evidence_refs.includes(id)),
      "execution_item_validation_unrelated", "Artifact integrity acceptance must cite every handoff Artifact");
  }
  // Both modes check readable, fixed artifacts as well as any supplied Results.
  // Result references record a scientific assessment; Core does not rerun it.
  const evidence_identities = await verifyEvidence([...new Set([...params.evidence_refs, ...params.artifact_ids])], ctx,
    { completion: true, current: true, userTaskId: task.user_task_id });
  return { ...acceptance, job_id: job.job_id, evidence_identities,
    ...(job.latest_result_receipt_ref ? { receipt_id: job.latest_result_receipt_ref } : {}) };
}
