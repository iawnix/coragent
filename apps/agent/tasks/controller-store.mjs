import { createHash } from "node:crypto";
import { defineDoc, defineDocFamily } from "@earendil-works/pi-durable";
import shared from "../tools/tool-schemas.json" with { type: "json" };
import { workflowPolicy, executionAcceptance } from "./workflow-policy.mjs";

export const UserTasks = defineDoc({
  kind: "coragent.user-tasks",
  version: 1,
  scope: "conversation",
  history: "latest",
  fork: "initial",
  checkpointWhen: () => false,
  initial: () => ({
    current: null,
    ids: [],
    cancellation_tasks: [],
    job_cancellations: [],
    automatic_suppressed: false,
    user_epoch: 0,
    latest_user_submission_id: null,
    resolved_initial_submission_id: null,
  }),
});

export const UserTask = defineDocFamily({
  kind: "coragent.user-task",
  version: 6,
  family: true,
  scope: "conversation",
  history: "latest",
  fork: "initial",
  checkpointWhen: () => false,
  initial: () => ({}),
});

export const ControlReceipt = defineDocFamily({
  kind: "coragent.task-control-receipt",
  version: 1,
  family: true,
  scope: "conversation",
  history: "latest",
  fork: "initial",
  checkpointWhen: () => false,
  initial: () => ({}),
});

// A block ends scheduling, but the run that recorded it must deliver its explanation.
export const BlockFinalization = defineDocFamily({
  kind: "coragent.task-block-finalization",
  version: 1,
  family: true,
  scope: "conversation",
  history: "latest",
  fork: "initial",
  checkpointWhen: () => false,
  initial: () => ({}),
});

// A user-directed stop disables scheduling immediately, but its consumed run
// may still verify cancellations and acknowledge the user's instruction.
export const UserControlFinalization = defineDocFamily({
  kind: "coragent.task-user-control-finalization",
  version: 1,
  family: true,
  scope: "conversation",
  history: "latest",
  fork: "initial",
  checkpointWhen: () => false,
  initial: () => ({}),
});

// Entering an explicit Job wait ends tool work for that run; the run that
// recorded the wait must finish its turn with a brief status reply so Monitor
// can wake the task on Job completion without busy-wait polling.
export const WaitFinalization = defineDocFamily({
  kind: "coragent.task-wait-finalization",
  version: 1,
  family: true,
  scope: "conversation",
  history: "latest",
  fork: "initial",
  checkpointWhen: () => false,
  initial: () => ({}),
});

// Link user-driven recovery to Pi's submission outcome. Merely asking a question
// must not restart automatic work; new task evidence and a successful run must agree.
export const UserRecoveryAttempt = defineDocFamily({
  kind: "coragent.task-user-recovery",
  version: 1,
  family: true,
  scope: "conversation",
  history: "latest",
  fork: "initial",
  checkpointWhen: () => false,
  initial: () => ({}),
});

export const terminal = new Set(["completed", "partial", "cancelled"]);
export const jobFinished = new Set(["succeeded", "failed", "timed_out", "cancelled", "collected", "unknown"]);
export const hash = value => createHash("sha256").update(JSON.stringify(value)).digest("hex");
export const copy = value => JSON.parse(JSON.stringify(value));

export function clearCompletion(task) {
  task.completion = null;
  task.completion_outcome = null;
  task.completion_stop_basis = null;
  delete task.completion_submission_id;
  delete task.completion_control_epoch;
}

export const taskError = (code, message) => Object.assign(new Error(message), { code });
export const requireValue = (ok, code, message) => { if (!ok) throw taskError(code, message); };
export const stamp = () => new Date().toISOString();
export const hasExecutionRequest = params => ["execution_target", "execution_intent", "execution_policy"].some(key => params[key] !== undefined);

const researchSchema = shared.tools.task_update.properties.research;
export const blockKinds = new Set(shared.tools.task_update.properties.block_kind.enum);

export const contextProjection = data => {
  requireValue(data?.schema_version === "research-context/1", "research_context_invalid", "Unsupported research context schema");
  requireValue(["complete", "incomplete"].includes(data.projection_status), "research_context_invalid", "Invalid context status");
  requireValue(["available", "unavailable"].includes(data.availability), "research_context_invalid", "Invalid context availability");
  for (const key of ["brief_id", "state_digest", "brief_digest"])
    requireValue(data[key] === null || typeof data[key] === "string", "research_context_invalid", `Invalid ${key}`);
  requireValue(data.availability === "unavailable" || (data.brief_id && data.state_digest && data.brief_digest),
    "research_context_invalid", "Available context requires identities");
  requireValue(["initial", "scope_changed", "facts_changed", "retry"].includes(data.refresh_reason),
    "research_context_invalid", "Invalid context refresh reason");
  return {
    brief_id: data.brief_id,
    state_digest: data.state_digest,
    brief_digest: data.brief_digest,
    availability: data.availability,
    projection_status: data.projection_status,
    refresh_reason: data.refresh_reason,
    updated_at: stamp(),
  };
};

export const taskRecord = task => {
  if (task) requireValue(task.schema_version === "coragent-user-task/7", "task_schema_unsupported", "User tasks require coragent-user-task/7");
  if (task) workflowPolicy(task);
  for (const item of task?.execution_plan?.items || []) executionAcceptance(item.acceptance);
  return task;
};

export const pendingJobEvents = (task, eventIds) => {
  const pending = new Set((task?.event_inputs || []).flatMap(input => input.event_ids));
  return pending.size && eventIds.some(id => !pending.has(id)) ? {
    code: "task_events_pending",
    message: "The task must consume its earlier Job events before admitting another batch",
  } : null;
};

export const resultIdentity = ref => `result:${ref}`;
export const artifactIdentity = artifact => {
  requireValue(typeof artifact.sha256 === "string" && /^(sha256:)?[a-f0-9]{64}$/.test(artifact.sha256),
    "task_evidence_invalid", "Artifact evidence must have a fixed content digest");
  return `artifact:${artifact.sha256.replace(/^sha256:/, "")}`;
};

export const jobIdentities = (job, observed) => {
  const status = observed.status || observed, identities = [], ref = job.job_id;
  if (observed.submitted_at || ["started", "submitted", "queued", "held", "running", "succeeded", "failed", "timed_out", "cancelled"].includes(status.state)) identities.push(`job:${ref}:accepted`);
  if (!observed.execution_conflict && !job.execution_conflict && ["succeeded", "failed", "timed_out", "cancelled"].includes(status.state)) identities.push(`job:${ref}:terminal`);
  if (!observed.execution_conflict && !job.execution_conflict && (observed.result_receipt?.collection_state === "complete"
    || job.collection_state === "complete" && job.latest_result_receipt_ref)) identities.push(`job:${ref}:collected`);
  return identities;
};

export const changed = (task, action, actor, reason, failure = {}) => {
  task.revision += 1;
  task.updated_at = stamp();
  task.audit.push({ action, actor, reason, revision: task.revision, at: task.updated_at, ...failure });
};

export const recordProgress = (task, identities) => {
  const previous = new Set(task.progress_identities);
  const novel = identities.filter(identity => !previous.has(identity));
  if (!novel.length) return false;
  task.progress_identities.push(...novel);
  task.progress_version += 1;
  task.continuation.no_progress = 0;
  return true;
};

export function createTaskStore({ harness, conversation, admission, kernel, queryKernel, sessionId }) {
  const currentTx = async tx => {
    const index = await tx.doc(UserTasks, conversation.id);
    return { index, task: taskRecord(index.current ? await tx.doc(UserTask, conversation.id, index.current, null) : null) };
  };
  const getCurrent = async ctx => {
    const index = await harness.snapshot(UserTasks, conversation.id, ctx);
    return taskRecord(index?.current ? await harness.snapshot(UserTask, conversation.id, index.current, ctx) : null);
  };
  async function ownedJobs(userTaskId, reader = queryKernel) {
    const jobs = [];
    let cursor;
    do {
      const page = await reader.execute_command("job_list", {
        session_id: sessionId,
        user_task_id: userTaskId,
        limit: 100,
        ...(cursor ? { cursor } : {}),
      });
      jobs.push(...page.jobs);
      cursor = page.next_cursor;
    } while (cursor);
    return jobs;
  }
  const sourceRecords = async (ids, ctx) => {
    requireValue(Array.isArray(ids) && ids.length > 0, "task_source_required", "Cite the actual user submission IDs");
    return Promise.all([...new Set(ids)].map(async id => {
      const record = await (await harness.submission(Number(id), ctx))?.status(ctx);
      requireValue(record?.conversationId === conversation.id && (await admission.origin(record, ctx))?.producer === "user",
        "task_source_invalid", "Task requirements must cite actual user submissions in this conversation");
      const entry = await conversation.commit(tx => tx.entry(record.entry), ctx);
      const text = (entry.model || []).filter(message => message.role === "user").map(message =>
        typeof message.content === "string" ? message.content : message.content.filter(part => part.type === "text").map(part => part.text).join("\n")).join("\n");
      return { submission_id: String(record.id), entry_id: record.entry, text };
    }));
  };
  const verifyResearch = async research => {
    requireValue(research && Object.keys(research).length === researchSchema.required.length,
      "task_research_invalid", "Supply the complete entry_node_ids and focus_node_ids lists");
    for (const [key, schema] of Object.entries(researchSchema.properties)) {
      const ids = research[key];
      requireValue(Array.isArray(ids) && ids.length <= schema.maxItems && new Set(ids).size === ids.length
        && ids.every(id => typeof id === "string" && new RegExp(schema.items.pattern).test(id)),
      "task_research_invalid", `${key} requires unique Node references, at most ${schema.maxItems}`);
    }
    // The workspace-bound Memory reader validates each Node against its manifest.
    await Promise.all([...new Set([...research.entry_node_ids, ...research.focus_node_ids])].map(async ref => {
      const read = await kernel.execute_command("research_read", { ref, field: "status", limit: 1024 });
      requireValue(read.node_id === ref, "task_research_invalid", "Research reference must resolve to a Node in this workspace");
    }));
  };
  const verifyEvidence = async (refs, ctx, { completion = false, current = false, userTaskId } = {}) => {
    requireValue(Array.isArray(refs) && refs.length > 0, "task_evidence_required", "Completion and progress require evidence references");
    requireValue(!refs.some(ref => ref.startsWith("job_result_")), "task_evidence_invalid",
      "Job result receipts are not task evidence references; cite the owning job_id or collected Artifact/Result references");
    const jobs = refs.some(ref => ref.startsWith("job_")) ? await ownedJobs(userTaskId) : [];
    const identities = await Promise.all([...new Set(refs)].map(async ref => {
      ctx?.abortSignal?.throwIfAborted();
      if (/^art_[1-9][0-9]*$/.test(ref)) {
        const artifact = await kernel.execute_command("artifact_read", { artifact_id: ref, limit: 1 });
        return [artifactIdentity(artifact)];
      }
      if (ref.startsWith("job_")) {
        const job = jobs.find(item => item.job_id === ref);
        requireValue(job, "task_evidence_invalid", "Job evidence must belong to this task");
        return jobIdentities(job, await kernel.execute_command("job_status", { job_id: ref }));
      }
      const read = await kernel.execute_command("research_read", { ref, limit: 1 });
      requireValue(read.ref === ref, "task_evidence_invalid", "Evidence reference did not resolve");
      if (ref.startsWith("result_")) {
        requireValue(!current || !(read.review_notice_count || read.review_notices?.length),
          "task_evidence_stale", "A met criterion cannot rely on a Result requiring review; publish a current assessment with current evidence");
        return [resultIdentity(ref)];
      }
      return [];
    }));
    const fixed = [...new Set(identities.flat())];
    requireValue(!completion || fixed.some(identity => identity.startsWith("result:") || identity.startsWith("artifact:")),
      "task_completion_evidence_invalid", "Each criterion requires immutable Results or Artifacts; Node, note or execution activity alone is insufficient");
    return fixed;
  };
  async function receipt(tx, requestId, payload, action) {
    requireValue(typeof requestId === "string" && requestId.length > 0, "request_id_required", "Task mutation requires a stable request_id");
    const stored = await tx.doc(ControlReceipt, conversation.id, hash(requestId), null);
    const fingerprint = hash(payload);
    if (stored.fingerprint) {
      requireValue(stored.fingerprint === fingerprint, "request_id_reused", "Task request identity belongs to another operation");
      return copy(stored.result);
    }
    const result = await action();
    Object.assign(stored, { fingerprint, result: copy(result) });
    return result;
  }
  async function readReceipt(requestId, payload, ctx) {
    requireValue(typeof requestId === "string" && requestId.length > 0, "request_id_required", "Task mutation requires a stable request_id");
    const stored = await harness.snapshot(ControlReceipt, conversation.id, hash(requestId), ctx);
    if (!stored?.fingerprint) return null;
    requireValue(stored.fingerprint === hash(payload), "request_id_reused", "Task request identity belongs to another operation");
    return copy(stored.result);
  }
  async function pauseInTransaction(tx, reason) {
    const { index, task } = await currentTx(tx);
    index.automatic_suppressed = true;
    if (task && !terminal.has(task.state)) {
      task.state = "paused";
      task.reason = reason;
      task.control_epoch += 1;
      changed(task, "pause", "user", reason);
    }
  }
  return {
    currentTx,
    getCurrent,
    ownedJobs,
    sourceRecords,
    verifyResearch,
    verifyEvidence,
    receipt,
    readReceipt,
    pauseInTransaction,
  };
}
