import shared from "./tool-schemas.json" with { type: "json" };

const TOOL_ROWS = [
  ["task_begin", "deterministic_runtime"],
  ["task_read", "deterministic_runtime"],
  ["task_update", "deterministic_runtime"],
  ["research_read", "deterministic_workspace"],
  ["research_search", "deterministic_workspace"],
  ["research_create", "deterministic_workspace"],
  ["research_update", "deterministic_workspace"],
  ["research_result", "deterministic_workspace"],
  ["job_start", "execution_runtime"],
  ["job_status", "execution_runtime"],
  ["job_logs", "execution_runtime"],
  ["job_collect", "execution_runtime"],
  ["job_cancel", "execution_runtime"],
  ["job_probe", "execution_runtime"],
  ["job_platforms", "execution_runtime"],
  ["job_resources", "execution_runtime"],
  ["job_reconcile", "execution_runtime"],
  ["artifact_register", "deterministic_artifact"],
  ["artifact_create", "deterministic_artifact"],
  ["artifact_read", "deterministic_artifact"],
];

// Semantic Harness names are the stable interface exposed to Agents. The
// Tool factories expose semantic names directly and are never duplicated in inventory.
export const PUBLIC_TOOL_NAMES = Object.freeze(TOOL_ROWS.map(([name]) => name));

export const PUBLIC_TOOL_EXECUTION = Object.freeze(Object.fromEntries(
  TOOL_ROWS.map(([name, execution]) => [name, execution]),
));

// Canonical Harness metadata. Tool implementations remain transport adapters;
// this registry is the shared authority/effect/replay contract used by Hosts,
// audits, and future transports.
export const PUBLIC_TOOL_METADATA = Object.freeze({
  task_begin: Object.freeze({ authority: "task_control", effect: "task_write", replay: "idempotent", phase: "advance" }),
  task_read: Object.freeze({ authority: "task_control", effect: "read", replay: "safe", phase: "orient" }),
  task_update: Object.freeze({ authority: "task_control", effect: "task_write", replay: "idempotent", phase: "advance" }),
  research_read: Object.freeze({ authority: "kernel_read", effect: "read", replay: "safe", phase: "orient" }),
  research_search: Object.freeze({ authority: "kernel_read", effect: "read", replay: "safe", phase: "orient" }),
  research_create: Object.freeze({ authority: "kernel_write", effect: "research_write", replay: "idempotent", phase: "advance" }),
  research_result: Object.freeze({ authority: "kernel_write", effect: "research_write", replay: "idempotent", phase: "interpret" }),
  research_update: Object.freeze({ authority: "kernel_write", effect: "research_write", replay: "idempotent", phase: "advance" }),
  job_start: Object.freeze({ authority: "execution_runtime", effect: "execution_control", replay: "never", phase: "execute" }),
  job_status: Object.freeze({ authority: "execution_runtime", effect: "read", replay: "safe", phase: "execute" }),
  job_logs: Object.freeze({ authority: "execution_runtime", effect: "read", replay: "safe", phase: "execute" }),
  job_collect: Object.freeze({ authority: "execution_runtime", effect: "result_collection", replay: "idempotent", phase: "interpret" }),
  job_cancel: Object.freeze({ authority: "execution_runtime", effect: "execution_control", replay: "idempotent", phase: "execute" }),
  job_platforms: Object.freeze({ authority: "execution_runtime", effect: "read", replay: "safe", phase: "prepare" }),
  job_resources: Object.freeze({ authority: "execution_runtime", effect: "read", replay: "safe", phase: "prepare" }),
  job_probe: Object.freeze({ authority: "execution_runtime", effect: "read", replay: "safe", phase: "prepare" }),
  job_reconcile: Object.freeze({ authority: "execution_runtime", effect: "execution_control", replay: "idempotent", phase: "execute" }),
  artifact_register: Object.freeze({ authority: "artifact_runtime", effect: "artifact_write", replay: "idempotent", phase: "prepare" }),
  artifact_create: Object.freeze({ authority: "artifact_runtime", effect: "artifact_write", replay: "idempotent", phase: "prepare" }),
  artifact_read: Object.freeze({ authority: "artifact_runtime", effect: "read", replay: "safe", phase: "interpret" }),
});

const TOOL_NAME_PATTERN = /^[a-z][a-z0-9_]*$/u;
const METADATA_FIELDS = Object.freeze(["authority", "effect", "replay", "phase"]);
const METADATA_VALUES = Object.freeze({
  authority: new Set([
    "host_read", "kernel_read", "kernel_write", "runtime_read", "advisory_runtime",
    "execution_runtime", "research_write", "artifact_runtime", "external_side_effect", "task_control",
  ]),
  effect: new Set([
    "read", "research_write", "result_collection",
    "artifact_write", "execution_control", "external_write", "task_write",
  ]),
  replay: new Set(["safe", "idempotent", "never"]),
  phase: new Set(["orient", "advance", "prepare", "execute", "interpret"]),
});

/** Validate one executable tool at the Harness admission boundary. */
export function validateHarnessToolDefinition(tool, { source = "tool", requireCanonical = true } = {}) {
  if (!tool || typeof tool !== "object" || Array.isArray(tool)) {
    throw new TypeError(`${source} must be an object`);
  }
  if (typeof tool.name !== "string" || !TOOL_NAME_PATTERN.test(tool.name)) {
    throw new TypeError(`${source} has an invalid tool name`);
  }
  if (typeof tool.label !== "string" || !tool.label.trim()) {
    throw new TypeError(`${source} ${tool.name} has no label`);
  }
  if (typeof tool.description !== "string" || !tool.description.trim()) {
    throw new TypeError(`${source} ${tool.name} has no description`);
  }
  if (!tool.parameters || typeof tool.parameters !== "object" || Array.isArray(tool.parameters)) {
    throw new TypeError(`${source} ${tool.name} has no parameter schema`);
  }
  if (typeof tool.execute !== "function") {
    throw new TypeError(`${source} ${tool.name} has no execute function`);
  }
  const metadata = tool.metadata;
  if (!metadata || typeof metadata !== "object" || Array.isArray(metadata)) {
    throw new TypeError(`${source} ${tool.name} has no Harness metadata`);
  }
  const keys = Object.keys(metadata).sort();
  const expectedKeys = [...METADATA_FIELDS].sort();
  if (keys.length !== expectedKeys.length || keys.some((key, index) => key !== expectedKeys[index])) {
    throw new TypeError(`${source} ${tool.name} has invalid Harness metadata fields`);
  }
  for (const field of METADATA_FIELDS) {
    if (typeof metadata[field] !== "string" || !METADATA_VALUES[field].has(metadata[field])) {
      throw new TypeError(`${source} ${tool.name} has invalid Harness metadata ${field}`);
    }
  }
  const canonical = PUBLIC_TOOL_METADATA[tool.name];
  if (requireCanonical && canonical && METADATA_FIELDS.some((field) => metadata[field] !== canonical[field])) {
    throw new TypeError(`${source} ${tool.name} metadata does not match the canonical Harness contract`);
  }
  return tool;
}

export function createPublicToolContracts(Type) {
  const contracts = {
    task_begin: contract("task_begin", "Begin task", "Register a sustained task with actual user submission IDs, delivery criteria, and next_action. Bind execution only when requested; read research-workflow first.", Type.Unsafe(shared.tools.task_begin)),
    task_read: contract("task_read", "Read task", "Read current task requirements, revision, execution selection, and next_action. Use field/offset/expected_digest to page omitted read_more fields.", Type.Unsafe(shared.tools.task_read), { executionMode: "parallel" }),
    task_update: contract("task_update", "Update task", "Update the current task with expected_revision and action-specific fields. Submitted/completed execution_plan items cannot be modified (omitted committed items are retained automatically); check.evidence_refs must cite fixed art_*/result_* in completion[].evidence_refs (not assessment_ref).", Type.Unsafe(shared.tools.task_update)),
    research_read: contract("research_read", "Research memory", "Read a research overview or exact Node/Result/record ref. Page omitted fields; returns Node work_dir.", Type.Unsafe(shared.tools.research_read), { executionMode: "parallel" }),
    research_search: contract("research_search", "Search research", "Search Nodes, Results, and records by literal substring. Omit query to list recent entries; read returned refs for full details.", Type.Unsafe(shared.tools.research_search), { executionMode: "parallel" }),
    research_create: contract("research_create", "Create research Node", "Create a persistent research question Node (requires goal; plan holds strategy). First Node auto-binds task focus if unbound.", Type.Unsafe(shared.tools.research_create), {executionMode: "sequential"}),
    research_update: contract("research_update", "Update research Node", "Record a note with references, update plan/status/relations, or set as_assessment=true to save and select current judgment atomically.", Type.Unsafe(shared.tools.research_update), {executionMode: "sequential"}),
    research_result: contract("research_result", "Publish research Result", "Publish an immutable citable Node Result with observations, limitations, and verified evidence/inputs/files; as_assessment=true selects it atomically.", Type.Unsafe(shared.tools.research_result), {executionMode: "sequential"}),
    job_start: contract("job_start", "Start Job", "Submit a durable Job bound to node_id via prepared request_file+request_sha256, prepared_ref, or direct command. Do not mix prepared and direct fields; reconcile uncertain responses before resubmitting.", Type.Unsafe(shared.tools.job_start), { executionMode: "parallel", replay: "never" }),
    job_status: contract("job_status", "Job Status", "Observe an existing Job by job_id or event_id. Optional wait_seconds (0-30) waits briefly for fast local Jobs; for longer Jobs use task_update wait.", Type.Unsafe(shared.tools.job_status), { executionMode: "parallel" }),
    job_logs: contract("job_logs", "Job Logs", "Read bounded stdout/stderr/scheduler logs for an existing Job. Omit offset to tail; pass returned offset+identity to page.", Type.Unsafe(shared.tools.job_logs), { executionMode: "parallel" }),
    job_collect: contract("job_collect", "Collect Job", "Collect available outputs and logs even on failure. Check output_validation and receipt_summary.collection_state. Inspect listed paths under output_dir with read/grep or bash. Page or search artifact_index for all files. Cite fixed Artifact IDs.", Type.Unsafe(shared.tools.job_collect), { executionMode: "sequential" }),
    job_cancel: contract("job_cancel", "Cancel Job", "Request cancellation of an existing Job without deleting history; verify terminal state via job_status.", Type.Unsafe(shared.tools.job_cancel), { executionMode: "sequential" }),
    job_platforms: contract("job_platforms", "Execution platforms", "List configured platforms, scheduler entries, and software bindings.", Type.Unsafe(shared.tools.job_platforms), { executionMode: "parallel" }),
    job_resources: contract("job_resources", "Execution resources", "Query current queue/platform resource capacity and usage.", Type.Unsafe(shared.tools.job_resources), { executionMode: "parallel" }),
    job_probe: contract("job_probe", "Probe Job", "Check target infrastructure, input paths, and connectivity without running scientific software.", Type.Unsafe(shared.tools.job_probe), { executionMode: "sequential" }),
    job_reconcile: contract("job_reconcile", "Reconcile Job", "Recover existing Job receipt/status after uncertain dispatch or interrupted observation without resubmitting.", Type.Unsafe(shared.tools.job_reconcile), { executionMode: "sequential" }),
    artifact_register: contract("artifact_register", "Register Artifact", "Import an existing workspace file as a fixed Artifact (use job_collect for raw Job outputs).", Type.Unsafe(shared.tools.artifact_register), { executionMode: "sequential" }),
    artifact_create: contract("artifact_create", "Create Artifact", "Store supplied UTF-8 text as a fixed Artifact.", Type.Unsafe(shared.tools.artifact_create), { executionMode: "sequential" }),
    artifact_read: contract("artifact_read", "Read Artifact", "Read bounded Artifact content and metadata by exact art_<n> ID; page with byte offset.", Type.Unsafe(shared.tools.artifact_read), { executionMode: "parallel" }),

  };
  if (Object.keys(contracts).length !== PUBLIC_TOOL_NAMES.length
      || Object.keys(shared.tools).length !== PUBLIC_TOOL_NAMES.length
      || PUBLIC_TOOL_NAMES.some(name => contracts[name]?.name !== name || !Object.hasOwn(shared.tools, name))) {
    throw new Error("model tool inventory does not match its canonical schemas");
  }
  return Object.freeze(Object.fromEntries(PUBLIC_TOOL_NAMES.map(
    key => [key, Object.freeze(contracts[key])],
  )));
}

function contract(key, label, description, parameters, extra = {}) {
  const metadata = PUBLIC_TOOL_METADATA[key];
  if (!metadata) throw new Error(`missing Harness metadata for ${key}`);
  return {
    name: key,
    label,
    description,
    parameters,
    metadata,
    ...extra,
  };
}
