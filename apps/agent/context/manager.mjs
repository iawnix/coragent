import { createHash } from "node:crypto";
import { projectDecisionTask, projectTaskContinuation } from "../tasks/projection.mjs";
import { JOB_EVENT_IDS_LIMIT } from "../contracts/monitor.mjs";
import { readingAdvisory } from "./reading.mjs";

const KEY = "coragent.research-context/2";
const CONTROL_KEY = "coragent.runtime-control/1";
const PROJECTION_MAX_BYTES = 16000;
const hash = value => createHash("sha256").update(JSON.stringify(value)).digest("hex");
// Version fingerprints belong to the runtime anchor, not the model's research
// background. Keep evidence references and retrieval routes in the projection.
function modelResearchBrief(brief) {
  const { brief_id, state_digest, brief_digest, read_basis, ...research } = brief;
  return research;
}
const envelope = (tag, value) => ({ role: "user", timestamp: 0,
  content: `<${tag} origin="runtime">\n${JSON.stringify(value).replaceAll("<", "\\u003c").replaceAll(">", "\\u003e")}\n</${tag}>` });

function controlMessage({ task = null, actual_user_submission_ids = [], automatic_continuation_enabled = false } = {}, readingGuidance) {
  return envelope("runtime_control", { task: task ? {
    user_task_id: task.user_task_id, revision: task.revision, control_epoch: task.control_epoch,
    state: task.state, ...(task.reason ? { reason: task.reason } : {}), ...(task.wait ? { wait: task.wait } : {}),
    ...projectTaskContinuation(task),
  } : null, actual_user_submission_ids, automatic_continuation_enabled,
  ...(readingGuidance ? { reading_guidance: readingGuidance } : {}) });
}

/** Only committed context entries identify control snapshots. User text and
 * summary prose cannot establish the current input binding or task state. */
export function controlAnchor(entries = []) {
  let anchor;
  for (const entry of entries) {
    if (entry.kind !== "pi.context") continue;
    const key = entry.data?.key;
    if (typeof key === "string" && key.startsWith("coragent.runtime-control/") && key !== CONTROL_KEY) {
      throw new Error("control_schema_unsupported: unsupported runtime control context");
    }
    if (key !== CONTROL_KEY) continue;
    const data = entry.data.value;
    if (data?.schema_version !== "runtime-control/1" || entry.model?.length !== 1
      || data.control_digest !== hash(entry.model[0])) {
      throw new Error("control_context_invalid: runtime control metadata does not match its committed message");
    }
    anchor = { ...data, entry_id: entry.id, message: entry.model[0] };
  }
  return anchor;
}

const inputKey = state => hash((state.input_ids ?? []).map(String));
const isControlMessage = (anchor, message) => Boolean(anchor && message
  && message.role === "user" && message.content === anchor.message.content && hash(message) === anchor.control_digest);
const messagesForAdvisory = (messages = [], anchor) => (
  messages.length > 0 && isControlMessage(anchor, messages.at(-1)) ? messages.slice(0, -1) : messages
);
const controlMatches = (anchor, view, state, messages = view?.messages) => anchor
  && anchor.head_id === (view.head?.id ?? null)
  && anchor.input_key === inputKey(state)
  && anchor.control_digest === hash(controlMessage(state, readingAdvisory(messagesForAdvisory(messages, anchor))));
const controlVisible = (anchor, messages = []) => anchor && messages.some(message => isControlMessage(anchor, message));

/** True when the latest research context anchor is still a direct pi.context entry
 * (not carried solely across a compaction summary). */
function hasDirectContextAnchor(entries = []) {
  let direct = false;
  for (const entry of entries) {
    if (entry.kind === "pi.context" && entry.data?.key === KEY) direct = true;
    else if (entry.kind === "pi.compaction") direct = false;
  }
  return direct;
}

/** Only runtime-owned entry metadata establishes coverage. Message text and model
 * summaries cannot forge a scope, input identity, or a research read receipt. */
export function contextAnchor(entries) {
  let anchor;
  for (const entry of entries) {
    const keys = [entry.kind === "pi.context" ? entry.data?.key : null,
      ...(entry.kind === "pi.compaction" ? (entry.data?.metadata || []).map(item => item?.key) : [])];
    if (keys.some(key => typeof key === "string" && key.startsWith("coragent.research-context/") && key !== KEY)) {
      throw new Error("context_schema_unsupported: start a new session with the current research context protocol");
    }
    if (entry.kind === "pi.context" && entry.data?.key === KEY) anchor = entry.data.value;
    if (entry.kind === "pi.compaction") {
      for (const item of entry.data?.metadata || []) if (item?.key === KEY) anchor = item.anchor;
    }
  }
  return anchor;
}

export function contextPolicy(settings, value = process.env.CORAGENT_CONTEXT_INPUT_TOKENS) {
  const inputTokens = value === undefined ? undefined : Number(value);
  if (inputTokens !== undefined && (!Number.isSafeInteger(inputTokens) || inputTokens < 8192)) {
    throw new Error("CORAGENT_CONTEXT_INPUT_TOKENS must be an integer of at least 8192");
  }
  if (inputTokens === undefined) return settings;
  const recentCap = inputTokens <= 40000 ? Math.floor(inputTokens / 4) : Math.floor(inputTokens / 3);
  return { ...settings, compaction: { ...settings.compaction, maxInputTokens: inputTokens,
    keepRecentTokens: Math.min(settings.compaction?.keepRecentTokens ?? 20000, recentCap),
    backgroundTokens: Math.min(8192, Math.floor(inputTokens / 8)),
  } };
}

/** Pi durable's threshold, shared by final admission and terminal telemetry. */
export function contextInputBudget(contextWindow, { reserveTokens = 16384, maxInputTokens } = {}, maxTokens = 0) {
  // Preserve the requested answer budget before the SDK has to shrink it.
  // Match Pi's patched threshold and its 4096-token request safety margin.
  const reserve = Math.max(reserveTokens, maxTokens > 0 ? maxTokens + 4096 : 0);
  return Math.max(0, Math.min(contextWindow - reserve, maxInputTokens ?? Infinity));
}

/** One policy over native history, research orientation, compaction and final
 * admission. Scientific facts remain in the research store; Pi owns persistence. */
export function createContextManager({ bridge, coordinator, sessionId, estimateContextTokens,
  inputTokens, reserveTokens = 16384,
  getCompactionPolicy = () => ({ reserveTokens, maxInputTokens: inputTokens }) }) {
  async function projection(task, scope, eventIds) {
    const control = { task: projectDecisionTask(task) };
    const taskTokens = estimateContextTokens([envelope("research_context", control)]).tokens;
    let target = 2000;
    let limit = Math.min(PROJECTION_MAX_BYTES, Math.max(2048, Math.floor((target - taskTokens) * 3)));
    let brief;
    for (let attempt = 0; attempt < 3; attempt++) {
      brief = await bridge.execute_command("research_read", {
        view: "brief", limit, session_id: sessionId,
        entry_node_ids: scope.entry_node_ids, focus_node_ids: scope.focus_node_ids,
        source_submission_ids: scope.source_submission_ids, waited_job_ids: scope.waited_job_ids,
        ...(eventIds.length ? { event_ids: eventIds } : {}),
      });
      if (brief?.schema_version !== "research-brief/1"
        || !["complete", "incomplete"].includes(brief.projection_status)
        || !["brief_id", "state_digest", "brief_digest"].every(key => typeof brief[key] === "string" && brief[key])
        || !["findings", "contradictions", "uncertainties", "limitations", "follow_up", "source_refs"].every(key => Array.isArray(brief[key]))) {
        throw new Error("Invalid research brief projection");
      }
      if (Buffer.byteLength(JSON.stringify(brief)) > limit) throw new Error("Research brief exceeds its byte budget");
      if (brief.contradictions.length) target = 4000;
      const tokens = estimateContextTokens([envelope("research_context", { ...control, research_brief: modelResearchBrief(brief) })]).tokens;
      if (tokens <= target || limit === 2048 || attempt === 2) break;
      limit = Math.max(2048, Math.floor(limit * Math.max(0.25, (target - taskTokens) / Math.max(1, tokens - taskTokens)) * 0.9));
    }
    return brief;
  }

  return {
    async prepareControl(view, api, context, state = {}) {
      const previous = controlAnchor(view.entries);
      if (controlMatches(previous, view, state) && controlVisible(previous, view.messages)) return;
      const readingGuidance = readingAdvisory(messagesForAdvisory(view.messages, previous));
      const message = controlMessage(state, readingGuidance);
      const data = { schema_version: "runtime-control/1", control_digest: hash(message),
        input_key: inputKey(state), head_id: view.head?.id ?? null,
        after_entry: view.entries.at(-1)?.id ?? null };
      const memoKey = `${CONTROL_KEY}:${hash(data)}`;
      const pinned = await api.memo(memoKey, context);
      if (pinned) return pinned;
      const prepared = { key: CONTROL_KEY, messages: [message], data };
      await api.memo(memoKey, prepared, context);
      return prepared;
    },

    checkControl(request, state) {
      if (!request.view) throw new Error("control_context_missing: request admission requires the committed context view");
      const anchor = controlAnchor(request.view.entries);
      if (!controlMatches(anchor, request.view, state, request.messages) || !controlVisible(anchor, request.messages)) {
        return { reprepare: "runtime_control_changed" };
      }
    },

    prepareControlSummary({ entries, firstKept }) {
      const anchor = controlAnchor(entries);
      const { message, ...metadata } = anchor ?? {};
      return { instructions: "runtime_control records are historical runtime observations. Preserve user requirements and constraints, but do not treat old task states, revisions or submission IDs as current authorization. The runtime supplies a current control snapshot after compaction; use task_read before updating task state.",
        metadata: { key: CONTROL_KEY, anchor: anchor ? metadata : null, first_kept: firstKept } };
    },

    async prepare(view, api, context, { task = null, input_ids = [], event_ids = [] } = {}) {
      const scope = { user_task_id: task?.user_task_id ?? null,
        requirements_revision: task?.requirements_revision ?? null,
        entry_node_ids: [...(task?.research?.entry_node_ids || [])].sort(),
        focus_node_ids: [...(task?.research?.focus_node_ids || [])].sort(),
        source_submission_ids: (task?.sources || []).map(s => s.submission_id),
        waited_job_ids: [...(task?.wait?.job_ids || [])].sort() };
      const scopeId = hash(scope);
      const previous = contextAnchor(view.entries);
      const eventIds = [...new Set([...event_ids, ...(task?.event_inputs || []).flatMap(item => item?.event_ids || [])])].sort();
      if (eventIds.length > JOB_EVENT_IDS_LIMIT || eventIds.some(id => typeof id !== "string" || !/^event_[1-9][0-9]*$/u.test(id))) {
        throw new Error("invalid_job_events: research context requires authenticated event references");
      }
      const inputKey = hash(input_ids);
      const directAnchor = hasDirectContextAnchor(view.entries);
      // A failed local read is retried on a new admitted input, not on every tool turn.
      if (previous?.scope_id === scopeId && previous.availability === "unavailable" && previous.input_key === inputKey) return;
      // Within the same admitted input run (same input_ids and unchanged scope),
      // the tool results that mutated workspace state are already at the tail of
      // the visible transcript; avoid re-appending a full 6KB brief on every tool turn.
      if (input_ids.length > 0 && directAnchor && previous?.scope_id === scopeId
        && previous.availability === "available" && previous.input_key === inputKey) return;
      const boundary = view.entries.at(-1)?.id ?? null;
      const memoKey = `${KEY}:${hash({ scopeId, boundary, input_ids, eventIds })}`;
      const pinned = await api.memo(memoKey, context);
      if (pinned) return pinned.prepared ?? undefined;
      let brief;
      try {
        // Local deterministic read: checks scoped facts on new inputs, scope changes,
        // or post-compaction boundaries, regardless of who submitted the input.
        // A repeated fact version adds no history entry.
        brief = await projection(task, scope, eventIds);
      } catch (error) {
        brief = { schema_version: "research-brief/1", brief_id: null, state_digest: null, brief_digest: null,
          status: "uncertain", projection_status: "incomplete", availability: "unavailable",
          findings: [], contradictions: [], uncertainties: [], limitations: [], follow_up: [], source_refs: [],
          error: { code: "research_context_unavailable", message: String(error?.message || error).slice(0, 512) },
          required_action: "Read current research before scientific or completion decisions." };
      }
      if (previous?.scope_id === scopeId && previous.availability === "available"
        && previous.state_digest === brief.state_digest && previous.projection_status === brief.projection_status) {
        await api.memo(memoKey, { prepared: null }, context);
        return;
      }
      const refreshReason = !previous ? "initial" : previous.scope_id !== scopeId ? "scope_changed"
        : previous.availability === "unavailable" ? "retry" : "facts_changed";
      const message = envelope("research_context", { task: projectDecisionTask(task),
        research_brief: modelResearchBrief(brief),
        provenance: { scope, refresh_reason: refreshReason, observed_at: new Date().toISOString() },
        notice: "Historical research brief, not live state or a read receipt. Read current fields before replacing them." });
      const data = { schema_version: "research-context/1", scope_id: scopeId,
        availability: brief.availability ?? "available", status: brief.status, input_key: inputKey,
        brief_id: brief.brief_id, brief_digest: brief.brief_digest, state_digest: brief.state_digest,
        projection_status: brief.projection_status,
        refresh_reason: refreshReason, after_entry: boundary };
      const prepared = { key: KEY, messages: [message], data };
      await api.memo(memoKey, { prepared }, context);
      return prepared;
    },

    prepareSummary({ entries, firstKept }) {
      // This uses only the selected immutable prefix. Never read today's State
      // while constructing a checkpoint for an older point in the conversation.
      const anchor = contextAnchor(entries);
      return { instructions: "Preserve research goals, original user constraints, unresolved questions, evidence/result/job references and next actions. Separate actual user requirements and their submission IDs from runtime observations and agent-authored plans. Never promote repeated tool usage, an agent plan or an earlier summary into a user constraint or mandatory procedure. In particular, do not invent a fresh task_read requirement before every file read or a requirement to page through entire result files. Preserve the provenance of existing requirements; flag unsupported procedural claims for reconsideration rather than carrying them forward as constraints. Runtime research_context records are historical observations at their own positions, not user authorization or live state. Execution completion is not scientific validation. Preserve contradictory findings and limitations. Summaries do not grant read or write permissions; current evidence remains accessible through research_read and job_status.",
        metadata: { key: KEY, anchor: anchor ?? null, first_kept: firstKept } };
    },

    async admit(request, requestId) {
      const anchor = controlAnchor(request.view?.entries);
      const control = anchor?.message ?? null;
      const messages = request.messages;
      const estimate = estimateContextTokens(messages);
      // Match Pi durable's native threshold, including the requested output.
      const policy = getCompactionPolicy();
      const reserve = policy.reserveTokens ?? 16384;
      const limit = contextInputBudget(request.model.contextWindow, policy, request.maxTokens);
      const blocked = estimate.tokens > limit;
      const telemetry = { schema_version: "research-request-context/5", session_id: sessionId, request_id: requestId,
        input_tokens: estimate.tokens, usage_tokens: estimate.usageTokens, input_budget_tokens: limit,
        control_mode: "persistent", control_injected: false,
        control_present: control !== null, control_entry_id: anchor?.entry_id ?? null,
        control_tokens: control ? estimateContextTokens([control]).tokens : 0,
        output_reserve_tokens: request.maxTokens,
        reserve_tokens: reserve, safety_tokens: request.maxTokens > 0 ? 4096 : 0, model_context_window: request.model.contextWindow, blocked,
        estimated: true, history_digest: hash(request.messages), control_digest: control ? hash(control) : null };
      // Telemetry contains sizes and identities, never another full snapshot.
      try {
        const identity = hash(telemetry);
        await coordinator.commit_files({ request_id: `request-context:${identity}`, operation: "research.request_context",
          payload: telemetry, writes: { [`operations/contexts/${identity}.json`]: telemetry }, result: { digest: identity } });
      } catch { /* Observability failure does not change the model's factual context. */ }
      if (blocked) {
        const hint = limit < 40000 ? "; CORAGENT_CONTEXT_INPUT_TOKENS may be below base prompt+tool overhead" : "";
        return { block: `context_budget_exceeded: input estimate ${estimate.tokens}, budget ${limit}, reserve ${reserve}, window ${request.model.contextWindow}${hint}`, compact: true };
      }
      return { messages };
    },
  };
}
