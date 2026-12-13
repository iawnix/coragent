import { createHash } from "node:crypto";
import { ConversationBusy, defineDoc, defineDocFamily } from "@earendil-works/pi-durable";

export const INPUT_ADMISSION_SERVICE_ID = "coragent.input-admission";

// Immutable provenance complements Pi's submission. No input lifecycle state
// is stored here; acceptance, placement and completion remain Pi-owned.
export const InputProvenance = defineDocFamily({
  kind: "coragent.input-provenance", version: 1, family: true,
  scope: "conversation", history: "latest", fork: "initial", checkpointWhen: () => false, initial: () => ({}),
});
// An index into Pi-owned records, never a copy of their status.
export const InputHead = defineDoc({ kind: "coragent.input-head", version: 1,
  scope: "conversation", history: "latest", fork: "initial", checkpointWhen: () => false, initial: () => ({}) });

const queueModes = { steeringMode: "one-at-a-time", followUpMode: "one-at-a-time" };
const keyFor = requestId => createHash("sha256").update(requestId).digest("hex");
const INPUT_REASONS = Object.freeze({
  user: ["user_message"],
  job_manager: ["job_event"],
  task_controller: ["task_continue", "execution_retry", "final_response_retry", "initial_submission_retry"],
});
function inputReason(producer, reason = INPUT_REASONS[producer]?.[0]) {
  if (!Object.hasOwn(INPUT_REASONS, producer) || !INPUT_REASONS[producer].includes(reason)) {
    throw fail("invalid_producer", "Unsupported input producer or execution reason");
  }
  return reason;
}
export const RUNTIME_TASK_CONTINUATION_START = '<runtime_task_continuation origin="runtime">';
export const RUNTIME_TASK_CONTINUATION_END = "</runtime_task_continuation>";

/** Keep internal task wakes distinguishable from user messages on the Pi wire.
 * The model still receives a user-role message, but presentation clients can
 * render it as runtime status instead of a user card. */
export function markInternalInput(content, producer) {
  if (producer !== "task_controller" || typeof content !== "string") return content;
  if (content.startsWith(RUNTIME_TASK_CONTINUATION_START)) return content;
  return `${RUNTIME_TASK_CONTINUATION_START}\n${content}\n${RUNTIME_TASK_CONTINUATION_END}`;
}
/** Compaction writes can be flushed at the next idle boundary; only queued
 * user inputs make an internal wake unsafe to admit. */
export const hasPendingInput = items => Array.isArray(items) && items.some(item => item?.mode !== "write");
function fail(code, message) { return Object.assign(new Error(message), { code }); }
function requireRequestId(value) {
  if (typeof value !== "string" || !value || value.length > 512) {
    throw fail("invalid_request_id", "Input requires a stable business request ID of at most 512 characters");
  }
  return value;
}
function digest(value) {
  const stable = item => Array.isArray(item) ? item.map(stable) : item && typeof item === "object"
    ? Object.fromEntries(Object.keys(item).sort().map(key => [key, stable(item[key])])) : item;
  return createHash("sha256").update(JSON.stringify(stable(value))).digest("hex");
}

/** The Worker supplies trusted producer identity and prepared State evidence. */
export function createInputAdmission({ harness, conversation, LiveDoc, InboxDoc, admitSubmission }) {
  let policy;
  async function status(requestId, context) {
    requireRequestId(requestId);
    const record = await conversation.commit(tx => tx.submissionByRequest(conversation.id, requestId), context);
    return record ?? null;
  }

  async function origin(record, context) {
    return record?.requestId
      ? await harness.snapshot(InputProvenance, conversation.id, keyFor(record.requestId), context) ?? null
      : null;
  }

  async function submit({ requestId, content, whenBusy = "followUp", producer, reason, identity, basis = null, idleOnly = false }, context) {
    requireRequestId(requestId);
    reason = inputReason(producer, reason);
    if (!["reject", "steer", "followUp"].includes(whenBusy)) throw fail("invalid_input", "Unsupported input queue policy");
    if (typeof content !== "string" && !Array.isArray(content)) throw fail("invalid_message", "Input content is required");
    const fingerprint = digest({ producer, reason, whenBusy, identity: identity ?? content });
    const admitted = await conversation.commit(async tx => {
      const existing = await tx.submissionByRequest(conversation.id, requestId);
      const provenance = await tx.doc(InputProvenance, conversation.id, keyFor(requestId), null);
      if (existing) {
        if (!provenance.fingerprint) throw fail("input_origin_unavailable", "Input has no verified provenance; create a new session");
        if (existing.type !== "input" || provenance.fingerprint !== fingerprint) {
          throw fail("request_id_reused", "The business input ID already belongs to different content or a different producer");
        }
        return { id: existing.id, duplicate: true };
      }
      if (idleOnly) {
        const [live, inbox] = await Promise.all([tx.doc(LiveDoc, conversation.id), tx.doc(InboxDoc, conversation.id)]);
        if (live.run || hasPendingInput(inbox.items)) throw fail("busy", "Internal events wait for an idle session");
      }
      const head = await tx.doc(InputHead, conversation.id);
      const control = await policy?.beforeAdmission(tx, { producer, identity, basis });
      // Only Pi reads/writes occur inside this commit. Domain assessment and
      // Python I/O happen before it and are revalidated before consumption.
      const { id } = await admitSubmission(tx, conversation.id, {
        type: "input", requestId, content: markInternalInput(content, producer), whenBusy,
      }, Date.now(), queueModes);
      Object.assign(provenance, { producer, reason, fingerprint, identity: identity ?? null, admission_basis: basis });
      head.id = id;
      await policy?.afterAdmission(tx, { id, requestId, producer, identity, basis, control });
      return { id, duplicate: false };
    }, context);
    harness.resume();
    return admitted;
  }

  return {
    setPolicy(value) { policy = value; },
    status, origin,
    async isConsumed(tx, requestId) {
      const provenance = await tx.doc(InputProvenance, conversation.id, keyFor(requestId), null);
      return Boolean(provenance.consumption || provenance.successor_consumption);
    },
    async checkRecovery(context) {
      const pending = (await harness.inspect(context)).submissions.filter(record => record.conversationId === conversation.id && record.type === "input");
      for (const record of pending) {
      const provenance = await origin(record, context);
      if (!provenance?.reason || !INPUT_REASONS[provenance.producer]?.includes(provenance.reason)) {
          throw fail("input_origin_unavailable", "Pending inputs have no verified provenance; create a new session");
        }
      }
    },
    async recordConsumption(record, basis, context, guard, predecessors = []) {
      return conversation.commit(async tx => {
        await guard?.(tx);
        const provenance = await tx.doc(InputProvenance, conversation.id, keyFor(record.requestId), null);
        if (!provenance.fingerprint) throw fail("input_origin_unavailable", "Input has no verified provenance");
        // Append an evidence fact once. Generation tasks change between tool
        // rounds, but this consumed input remains owned by the same Pi run.
        provenance.consumption ??= { submission_id: record.id, basis };
        for (const predecessor of predecessors) {
          const previous = await tx.doc(InputProvenance, conversation.id, keyFor(predecessor.request_id), null);
          if (!previous.fingerprint) throw fail("input_origin_unavailable", "Input has no verified provenance");
          previous.successor_consumption ??= { submission_id: record.id, basis: { event_ids: predecessor.event_ids } };
        }
        return provenance.consumption;
      }, context);
    },
    async latest(context) {
      const head = await harness.snapshot(InputHead, conversation.id, context);
      return head?.id ? (await harness.submission(head.id, context))?.status(context) ?? null : null;
    },
    async recoverInternal(requestId, producer, identity, context) {
      const record = await status(requestId, context);
      if (!record) return null;
      const provenance = await origin(record, context);
      if (!provenance?.fingerprint) throw fail("input_origin_unavailable", "Input has no verified provenance; create a new session");
      if (provenance.fingerprint !== digest({ producer, reason: inputReason(producer), whenBusy: "reject", identity })) {
        throw fail("request_id_reused", "The business input ID already belongs to different content or a different producer");
      }
      return record;
    },
    submitUser: (draft, context) => submit({ requestId: draft.requestId, content: draft.content,
      whenBusy: draft.whenBusy, producer: "user" }, context),
    // Kept on the Worker object, never directly published as a client service.
    submitInternal: (prepared, context) => submit({ ...prepared, idleOnly: true }, context),
  };
}

// Keep specific admission errors on the Worker/Host wire.
export function createInputService(admission) {
  const call = async action => {
    try { return { result: await action(), error: null }; }
    catch (error) { return { result: null, error: { code: error instanceof ConversationBusy ? "busy" : error.code || "input_admission_failed", message: error.message } }; }
  };
  return {
    submit: (draft, context) => call(() => admission.submitUser(draft, context)),
    status: ({ requestId }, context) => call(() => admission.status(requestId, context)),
    latest: context => call(() => admission.latest(context)),
  };
}

/** All user submissions and pause requests share the Host admission boundary. */
export function bindUserInputConversation(conversation, admission, harness, sessionAdmission) {
  return new Proxy(conversation, {
    get(target, property) {
      if (property === "abort" && sessionAdmission) return context => sessionAdmission.abort(context);
      if (property === "submit") return async (draft, context) => {
        if (draft.type !== "input") return target.submit(draft, context);
        const result = await admission.submitUser(draft, context);
        return harness.submission(result.id, context);
      };
      const value = Reflect.get(target, property, target);
      return typeof value === "function" ? value.bind(target) : value;
    },
  });
}
