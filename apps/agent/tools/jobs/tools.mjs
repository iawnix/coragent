import { TOOL_CONTRACTS, formatToolJson, toolResult } from "../shared.mjs";
import { boundWorkspaceRoot } from "../context.mjs";
import { withJobQueryRecovery } from "./query-recovery.mjs";

const COMPACT_COLLECT_THRESHOLD = 8;

function relativeJobPath(sourcePath, jobId) {
  if (typeof sourcePath !== "string") return sourcePath ?? "";
  const prefix = jobId ? `runs/jobs/${jobId}/` : "";
  return prefix && sourcePath.startsWith(prefix) ? sourcePath.slice(prefix.length) : sourcePath;
}

/**
 * Domain-agnostic compact text view for large job_collect responses.
 * Preserves every artifact_id, relative path, size, validation, and receipt
 * while eliminating repeated absolute paths and duplicate provenance blocks.
 * Full raw data remains intact in toolResult.details.result.
 */
export function formatJobCollectResult(result) {
  if (!result || typeof result !== "object" || !Array.isArray(result.artifacts) || result.artifacts.length <= COMPACT_COLLECT_THRESHOLD) {
    return formatToolJson(result);
  }
  const jobId = result.job_id ?? result.result_receipt?.job_id ?? null;
  const firstProv = result.artifacts.find(a => a?.provenance)?.provenance ?? {};
  const sharedProvenance = {
    job_id: jobId ?? firstProv.job_id ?? null,
    ...(firstProv.node_id !== undefined ? { node_id: firstProv.node_id } : {}),
    ...(firstProv.node_revision !== undefined ? { node_revision: firstProv.node_revision } : {}),
  };
  const compactArtifacts = result.artifacts
    .map(art => {
      const path = relativeJobPath(art?.provenance?.source_path ?? art?.location ?? "", jobId);
      const depth = path ? path.split("/").length : 999;
      return {
        depth,
        row: {
          artifact_id: art.artifact_id,
          path,
          ...(art.size_bytes !== undefined ? { bytes: art.size_bytes } : {}),
        },
      };
    })
    .sort((a, b) => a.depth - b.depth || a.row.path.localeCompare(b.row.path))
    .map(entry => entry.row);
  const missingOutputs = Array.isArray(result.outputs)
    ? result.outputs.filter(o => o && o.exists === false).map(o => ({ path: o.path, required: Boolean(o.required) }))
    : [];
  let compactReceipt = result.result_receipt;
  if (compactReceipt && typeof compactReceipt === "object") {
    const { artifact_refs: _refs, ...restReceipt } = compactReceipt;
    compactReceipt = { ...restReceipt, artifact_count: compactArtifacts.length };
  }
  const summary = {
    job_id: jobId,
    ...(result.status !== undefined ? { status: result.status } : {}),
    ...(result.output_validation !== undefined ? { output_validation: result.output_validation } : {}),
    ...(compactReceipt !== undefined ? { result_receipt: compactReceipt } : {}),
    shared_provenance: sharedProvenance,
    artifact_location_template: "artifacts/<artifact_id>/payload",
    artifacts: compactArtifacts,
    ...(missingOutputs.length > 0 ? { missing_outputs: missingOutputs } : {}),
    ...(result.execution_conflict ? { execution_conflict: result.execution_conflict } : {}),
  };
  return JSON.stringify(summary);
}

export function createJobTools({ commandBridge, getTaskBinding = async () => null }) {
  // Advisory only: always query live execution state, never cache a running
  // result or change task scheduling in response to repeated reads.
  const observations = new Map();
  return [
    "job_start", "job_status", "job_logs", "job_collect",
    "job_cancel", "job_probe", "job_reconcile", "job_platforms", "job_resources",
  ].map((name) => ({
    ...TOOL_CONTRACTS[name],
    async execute(params, api, context) {
      context?.abortSignal?.throwIfAborted();
      const toolContext = api.coragent;
      const root = boundWorkspaceRoot(params, toolContext);
      const { root: _root, ...request } = params;
      const taskBinding = name === "job_start" ? await getTaskBinding(context) : null;
      const invoke = () => commandBridge.execute_command(name, name === "job_start" ? {
        ...request,
        ...(!params.prepared_ref && !params.request_file ? { request_id: params.request_id || `${toolContext.operation_id}:${api.callId}` } : {}),
        session_id: toolContext.session_id,
        ...(taskBinding === null ? {} : { user_task_id: taskBinding.user_task_id }),
        ...(taskBinding ? { execution_context: taskBinding.execution_context } : {}),
      } : request);
      const result = await (["job_status", "job_logs", "job_collect", "job_reconcile"].includes(name)
        ? withJobQueryRecovery(root, name, params, invoke) : invoke());
      if (name === "job_status" && ["running", "queued", "held", "submitted", "started", "created"].includes(result.state)) {
        const key = JSON.stringify([root, toolContext.session_id, result.job_id || params.job_id || params.event_id]);
        const previous = observations.get(key);
        const count = previous?.state === result.state ? previous.count + 1 : 0;
        observations.delete(key);
        observations.set(key, { state: result.state, count });
        if (observations.size > 256) observations.delete(observations.keys().next().value);
        const polling = { unchanged_observations: count, recommended_interval_seconds: Math.min(60, 10 * 2 ** Math.min(count, 3)),
          guidance: "Continue independent work. If none remains, use task_update action=wait with this job_id and a concrete next_action describing what to inspect after completion, then finish the turn; Monitor will wake the task. Repeated unchanged reads are not progress." };
        const output = toolResult(result, formatToolJson({ ...result, polling }));
        output.details.polling = polling;
        return output;
      }
      if (name === "job_status") observations.delete(JSON.stringify([root, toolContext.session_id, result.job_id || params.job_id || params.event_id]));
      if (name === "job_collect") return toolResult(result, formatJobCollectResult(result));
      return toolResult(result);
    },
  }));
}
