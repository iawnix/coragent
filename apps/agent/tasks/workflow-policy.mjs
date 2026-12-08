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

export async function verifyExecutionAcceptance({ kernel, task, item, job, params, verifyEvidence, ctx }) {
  workflowPolicy(task);
  const acceptance = executionAcceptance(item.acceptance);
  requirePolicy(job?.state === "succeeded" && job.collection_state === "complete" && !job.execution_conflict,
    "execution_item_unsettled", "Collect a successfully completed Job before validating the item");
  requirePolicy(Array.isArray(params.artifact_ids) && params.artifact_ids.length > 0
    && params.artifact_ids.every(id => job.artifact_refs.includes(id)),
  "execution_item_artifacts_invalid", "Handoff artifacts must come from the item's collected Job");
  requirePolicy(Array.isArray(params.evidence_refs) && params.evidence_refs.length > 0,
    "task_evidence_required", "Execution acceptance requires evidence references");
  if (acceptance.mode === "scientific_result") {
    requirePolicy(params.evidence_refs.some(ref => ref.startsWith("result_")),
      "execution_item_validation_required", "Publish scientific validation as a Result before releasing dependencies");
    const cited = new Set();
    for (const ref of params.evidence_refs.filter(ref => ref.startsWith("result_"))) {
      let offset = 0, text = "";
      do {
        const page = await kernel.execute_command("research_read", { ref, offset, limit: 32000 });
        text += page.text;
        offset = page.next_offset;
      } while (offset !== null);
      const result = JSON.parse(text);
      for (const artifact of [...result.inputs, ...result.evidence_refs]) cited.add(artifact);
    }
    requirePolicy(params.artifact_ids.every(id => cited.has(id)), "execution_item_validation_unrelated",
      "Validation Results must cite every handoff Artifact as input or evidence");
  } else {
    requirePolicy(params.artifact_ids.every(id => params.evidence_refs.includes(id)),
      "execution_item_validation_unrelated", "Artifact integrity acceptance must cite every handoff Artifact");
  }
  // Both modes check readable, fixed artifacts as well as any supplied Results.
  // Result references record a scientific assessment; Core does not rerun it.
  const evidence_identities = await verifyEvidence([...new Set([...params.evidence_refs, ...params.artifact_ids])], ctx,
    { completion: true, current: true, userTaskId: task.user_task_id });
  return { ...acceptance, job_id: job.job_id, evidence_identities };
}
