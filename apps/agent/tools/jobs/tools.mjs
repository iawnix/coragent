import { TOOL_CONTRACTS, formatToolJson, toolResult } from "../shared.mjs";
import { boundWorkspaceRoot } from "../context.mjs";
import { withJobQueryRecovery } from "./query-recovery.mjs";

const MAX_INLINE_COLLECT_ARTIFACTS = 64;

function relativeJobPath(sourcePath, jobId) {
  if (typeof sourcePath !== "string") return sourcePath ?? "";
  const prefix = jobId ? `runs/jobs/${jobId}/` : "";
  return prefix && sourcePath.startsWith(prefix) ? sourcePath.slice(prefix.length) : sourcePath;
}

/**
 * Single canonical compact text view for all job_collect responses.
 * Lists a bounded first page with the local root and searchable full index.
 * Full raw data remains intact in toolResult.details.result.
 */
export function formatJobCollectResult(result) {
  if (!result || typeof result !== "object" || !Array.isArray(result.artifacts)) {
    return formatToolJson(result);
  }
  const jobId = result.job_id ?? result.result_receipt?.job_id ?? null;
  const firstProv = result.artifacts.find(a => a?.provenance)?.provenance ?? {};
  const sharedProvenance = {
    job_id: jobId ?? firstProv.job_id ?? null,
    ...(firstProv.node_id !== undefined ? { node_id: firstProv.node_id } : {}),
    ...(firstProv.node_revision !== undefined ? { node_revision: firstProv.node_revision } : {}),
  };
  const sortedArtifacts = result.artifacts
    .map(art => {
      const path = relativeJobPath(art?.provenance?.source_path ?? art?.location ?? "", jobId);
      const depth = path ? path.split("/").length : 999;
      const prov = art?.provenance;
      const customProv = prov && (
        (prov.job_id ?? null) !== sharedProvenance.job_id
        || prov.node_id !== sharedProvenance.node_id
        || prov.node_revision !== sharedProvenance.node_revision
      ) ? prov : undefined;
      return {
        depth,
        row: {
          artifact_id: art.artifact_id,
          path,
          ...(art.size_bytes !== undefined ? { size_bytes: art.size_bytes } : {}),
          ...(customProv ? { provenance: customProv } : {}),
        },
      };
    })
    .sort((a, b) => a.depth - b.depth || (a.row.path < b.row.path ? -1 : a.row.path > b.row.path ? 1 : 0))
    .map(entry => entry.row);
  const inlineArtifacts = sortedArtifacts.slice(0, MAX_INLINE_COLLECT_ARTIFACTS);
  const omittedCount = Math.max(0, sortedArtifacts.length - inlineArtifacts.length);
  const missingOutputs = Array.isArray(result.outputs)
    ? result.outputs.filter(o => o && o.exists === false).map(o => ({ path: o.path, required: Boolean(o.required) }))
    : [];
  let compactReceipt = result.result_receipt;
  if (compactReceipt && typeof compactReceipt === "object") {
    const { schema_version: _schema, artifact_refs: _refs, ...restReceipt } = compactReceipt;
    compactReceipt = { ...restReceipt, artifact_count: sortedArtifacts.length };
  }
  const summary = {
    job_id: jobId,
    output_dir: result.output_dir,
    artifact_index: result.artifact_index,
    ...(result.status !== undefined ? { status: result.status } : {}),
    ...(result.output_validation !== undefined ? { output_validation: result.output_validation } : {}),
    ...(compactReceipt !== undefined ? { receipt_summary: compactReceipt } : {}),
    shared_provenance: sharedProvenance,
    artifact_location_template: "artifacts/<artifact_id>/payload",
    artifacts: inlineArtifacts,
    ...(omittedCount > 0 ? { omitted_artifact_count: omittedCount } : {}),
    ...(missingOutputs.length > 0 ? { missing_outputs: missingOutputs } : {}),
    ...(result.execution_conflict ? { execution_conflict: result.execution_conflict } : {}),
  };
  return JSON.stringify(summary);
}

const OMITTED_JOB_START_METADATA_KEYS = new Set([
  "resources_sha256",
  "execution_environment",
  "execution_binding",
  "module_paths",
  "python_binding",
  "program_resources",
  "external_request",
]);

/**
 * Compact model-facing text view for JobReceipt responses from job_start.
 * Retains the exact JobReceipt field layout (omitting bulky `command` argv and
 * static integrity metadata keys that remain persisted in spec.json and intact
 * in toolResult.details.result). Non-receipt variants (JobDuplicate,
 * JobAdmissionDeferred, JobStartUnknown) pass through unchanged.
 */
export function formatJobStartResult(result) {
  if (!result || !Object.hasOwn(result, "metadata")) {
    return formatToolJson(result);
  }
  const { command: _command, metadata, ...receipt } = result;
  const compactMetadata = Object.fromEntries(
    Object.entries(metadata).filter(([key]) => !OMITTED_JOB_START_METADATA_KEYS.has(key)),
  );
  return JSON.stringify({ ...receipt, metadata: compactMetadata });
}

/**
 * Compact model-facing text view for job_logs responses.
 * Emits one compact metadata JSON line followed by verbatim log text so
 * newlines/quotes in stdout/stderr are not double-escaped by JSON stringification.
 * Full raw data remains intact in toolResult.details.result.
 */
export function formatJobLogsResult(result) {
  if (!result || typeof result !== "object" || typeof result.text !== "string") {
    return formatToolJson(result);
  }
  const { text, ...meta } = result;
  const header = JSON.stringify(meta);
  return text ? `${header}\n${text}` : header;
}

// Pi runs prepareArguments before validating the union of submission forms.
// Report the relevant branch without changing or replaying a write request.
function checkPreparedStart(args) {
  if (!args || typeof args !== "object" || Array.isArray(args)) return args;
  const has = key => Object.hasOwn(args, key);
  const file = has("request_file") || has("request_sha256");
  if (!file && !has("prepared_ref")) return args;
  const schema = TOOL_CONTRACTS.job_start.parameters;
  const selector = file ? "request_file" : "prepared_ref";
  const form = schema.allOf?.flatMap(rule => rule.oneOf ?? [])
    .find(branch => branch.required?.includes(selector));
  if (!form?.properties) return args; // Leave unfamiliar schema layouts to Pi's validator.
  const missing = [...schema.required, ...form.required].filter(key => !has(key));
  // A copied preparation summary can contain both direct-only fields and
  // fields the top-level schema does not accept in any submission form.
  const conflicts = Object.keys(args).filter(key => form.properties[key] === false
    || (schema.additionalProperties === false && !Object.hasOwn(schema.properties ?? {}, key)));
  if (missing.length || conflicts.length) {
    throw new Error([
      "job_start did not submit this call. Use node_id with either request_file + request_sha256 or prepared_ref.",
      missing.length && `Missing for the ${selector} form: ${missing.join(", ")}.`,
      conflicts.length && `Conflicting fields: ${conflicts.join(", ")}.`,
      "Keep summary fields out of job_start. Prepare a new request if execution settings must change.",
    ].filter(Boolean).join(" "));
  }
  return args;
}

export function createJobTools({ commandBridge, getTaskBinding = async () => null, getWaitedJobIds = async () => [] }) {
  // Advisory only: always query live execution state, never cache a running
  // result or change task scheduling in response to repeated reads.
  const observations = new Map();
  return [
    "job_start", "job_status", "job_logs", "job_collect",
    "job_cancel", "job_probe", "job_reconcile", "job_platforms", "job_resources",
  ].map((name) => ({
    ...TOOL_CONTRACTS[name],
    ...(name === "job_start" ? { prepareArguments: checkPreparedStart } : {}),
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
        const waitingIds = await getWaitedJobIds(context);
        const alreadyWaiting = waitingIds.includes(result.job_id);
        const polling = {
          unchanged_observations: count,
          recommended_interval_seconds: Math.min(60, 10 * 2 ** Math.min(count, 3)),
          guidance: alreadyWaiting
            ? "This task is already waiting on this Job. Do not call job_status or task_update(wait) again; finish the turn now so Monitor can wake the task on completion."
            : "Continue independent work. If none remains, use task_update action=wait with this job_id and a concrete next_action describing what to inspect after completion, then finish the turn; Monitor will wake the task. Repeated unchanged reads are not progress.",
        };
        const output = toolResult(result, formatToolJson({ ...result, polling }));
        output.details.polling = polling;
        return output;
      }
      if (name === "job_status") observations.delete(JSON.stringify([root, toolContext.session_id, result.job_id || params.job_id || params.event_id]));
      if (name === "job_collect") return toolResult(result, formatJobCollectResult(result));
      if (name === "job_start") return toolResult(result, formatJobStartResult(result));
      if (name === "job_logs") return toolResult(result, formatJobLogsResult(result));
      return toolResult(result);
    },
  }));
}
