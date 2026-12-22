import { validateMessagePage } from "../runtime/message-page.mjs";
import { timingSafeEqual } from "node:crypto";
import { protocolError, MAX_FRAME_BYTES } from "../transport/host-client.mjs";
import { validateId, validateFields, cleanRequest } from "./validation.mjs";
import { JOB_EVENT_IDS_LIMIT } from "../contracts/monitor.mjs";
import { createViewStream } from "../transport/view-stream.mjs";

const SESSION_EVENT_HISTORY_LIMIT = 256;
const SESSION_EVENT_HISTORY_BYTES = MAX_FRAME_BYTES / 4;
const SESSION_WRITE_FIELDS = new Map([
  ["session/create", ["model", "presentation"]], ["session/resume", ["model", "presentation"]],
  ["session/remove", []], ["session/compact", ["instructions"]], ["session/configure", ["thinking_level"]],
  ["session/reload", []], ["session/pause", []], ["session/retry", ["task_id"]],
  ["input/send", ["client_message_id", "text", "source", "mode"]],
  ["turn/interrupt", ["turn_id"]], ["model/select", ["model"]],
]);
const JOB_EVENT_ID = /^event_[1-9][0-9]*$/u;

export function createHostSessions({ sessionBackend, workspace, deduplicate, clients, epoch, jobToken, onMonitorChange = () => {} }) {
  const live = new Map();
  const messageSizes = new WeakMap();
  // Sequence identity survives reconnecting the same backend within a Host epoch.
  const sessionSequences = new Map();
  const keyFor = (workspaceId, sessionId) => `${workspaceId}/${sessionId}`;
  function liveSummary(record) {
    const { client: _client, ...session } = record.session || {};
    return { ...session, online: true, is_streaming: record.snapshot.is_streaming === true, turn_id: record.snapshot.turn_id ?? null, model: record.snapshot.model ?? null, updated_at: record.updatedAt };
  }

  async function listSessions(workspaceId) {
    return sessionBackend.listSessions(workspaceId);
  }

  async function readSession(workspaceId, sessionId) {
    return sessionBackend.readSession(workspaceId, sessionId);
  }

  const eventConsumers = new Map();

  function addEventConsumer(sessionKey, client) {
    let consumers = eventConsumers.get(sessionKey);
    if (!consumers) {
      consumers = new Set();
      eventConsumers.set(sessionKey, consumers);
    }
    consumers.add(client);
  }

  function removeEventConsumer(sessionKey, client) {
    const consumers = eventConsumers.get(sessionKey);
    if (consumers) {
      consumers.delete(client);
      if (consumers.size === 0) eventConsumers.delete(sessionKey);
    }
    if (!eventConsumers.has(sessionKey) && !hasEventSubscribers(sessionKey)) {
      const record = live.get(sessionKey);
      if (record) {
        record.history = [];
        record.historyBytes = 0;
      }
    }
  }

  function onClientClose(client) {
    for (const [sessionKey, consumers] of [...eventConsumers.entries()]) {
      if (consumers.has(client)) removeEventConsumer(sessionKey, client);
    }
    for (const sessionKey of client.subscriptions) {
      if (!eventConsumers.has(sessionKey) && !hasEventSubscribers(sessionKey)) {
        const record = live.get(sessionKey);
        if (record) {
          record.history = [];
          record.historyBytes = 0;
        }
      }
    }
  }

  function hasEventSubscribers(sessionKey) {
    for (const client of clients) if (client.subscriptions.has(sessionKey)) return true;
    return false;
  }

  function emitSession(record, event = null, type = "event") {
    record.sequence += 1;
    const sessionKey = keyFor(record.session.workspace_id, record.session.session_id);
    sessionSequences.set(sessionKey, record.sequence);
    record.updatedAt = new Date().toISOString();
    const subscribed = hasEventSubscribers(sessionKey);
    const view_frame = record.view ? (record.viewStream ??= createViewStream()).next(record.view, record.sequence, true) : undefined;
    if ((eventConsumers.has(sessionKey) || subscribed) && record.snapshot) {
      const params = { workspace_id: record.session.workspace_id, session_id: record.session.session_id, cursor: { epoch, sequence: record.sequence }, type, view_frame, snapshot: { ...record.snapshot, online: true, can_prompt: true }, session: liveSummary(record), event };
      record.history ??= [];
      const item = Object.freeze({
        cursor: params.cursor,
        view_frame: params.view_frame,
        type: params.type,
        snapshot: params.snapshot,
        session: params.session,
        event: params.event,
      });
      const messages = params.snapshot.messages;
      let messageBytes = messageSizes.get(messages);
      if (messageBytes === undefined) {
        messageBytes = Buffer.byteLength(JSON.stringify(messages)); messageSizes.set(messages, messageBytes);
      }
      // Historical messages are immutable and shared across token updates.
      const bytes = Buffer.byteLength(JSON.stringify({ ...item, snapshot: { ...item.snapshot, messages: [] } })) - 2 + messageBytes;
      record.history.push({ item, bytes });
      record.historyBytes = (record.historyBytes || 0) + bytes;
      while (record.history.length > SESSION_EVENT_HISTORY_LIMIT || record.historyBytes > SESSION_EVENT_HISTORY_BYTES) {
        record.historyBytes -= record.history.shift().bytes;
      }
      if (subscribed) for (const client of clients) if (client.subscriptions.has(sessionKey)) {
        try { client.peer.notify("session/event", params); } catch { client.peer.close(); }
      }
    }
  }

  function acceptBackendEvent(value) {
    if (!value || typeof value !== "object") return;
    const workspaceId = value.workspace_id;
    const sessionId = value.session_id;
    if (typeof workspaceId !== "string" || typeof sessionId !== "string") return;
    const key = keyFor(workspaceId, sessionId);
    let record = live.get(key);
    const wantsSnapshot = Boolean(eventConsumers.has(key) || hasEventSubscribers(key) || value.snapshot !== undefined);
    const snapshot = wantsSnapshot
      ? sanitizeSnapshot(value.snapshot !== undefined ? value.snapshot : value.getSnapshot?.())
      : null;
    const previousStreaming = record?.session?.is_streaming === true;
    const previousOnline = record?.session?.online === true;
    if (!record) {
      record = {
        peer: { isClosed: () => false },
        sequence: sessionSequences.get(key) || 0,
        updatedAt: new Date().toISOString(),
        history: [],
        snapshot,
        session: { ...(value.session || {}), workspace_id: workspaceId, session_id: sessionId, online: true },
      };
      live.set(key, record);
    } else {
      if (snapshot !== null) record.snapshot = snapshot;
      record.session = { ...record.session, ...(value.session || {}), workspace_id: workspaceId, session_id: sessionId, online: true };
    }
    const nextStreaming = value.session?.is_streaming ?? snapshot?.is_streaming ?? previousStreaming;
    record.session.is_streaming = nextStreaming;
    if (!previousOnline || previousStreaming !== nextStreaming) {
      onMonitorChange(workspaceId, {
        kind: "session",
        session_id: sessionId,
        state: nextStreaming ? "running" : "idle",
      });
    }
    const failure = "failure" in value ? (value.failure ?? null) : (record.snapshot?.runtime_error ?? null);
    if (value.view) record.view = { ...value.view, failure };
    else if (record.view) record.view = { ...record.view, failure };
    emitSession(record, value.event ?? null, value.event === null ? "snapshot" : "event");
  }

  sessionBackend.setEventHandler(acceptBackendEvent);

  async function handle(client, method, params) {
    const writeFields = SESSION_WRITE_FIELDS.get(method);
    if (writeFields) {
      if (["session/create", "session/resume", "model/select"].includes(method)) validateModel(params, method === "model/select");
      validateFields(params, ["workspace_id", "session_id", "request_id", ...writeFields]);
      if (params.presentation !== undefined && params.presentation !== "terminal") throw protocolError("invalid_params", "Unknown presentation");
      if (method !== "session/create" || params.session_id !== undefined) validateId(params.session_id, "session_id");
    }
    if (["session/query", "session/compact", "session/configure", "session/reload", "session/pause", "session/retry"].includes(method)) {
      await workspace(params.workspace_id);
      validateId(params.session_id, "session_id");
      if (method === "session/query") {
        const query = params.query;
        if (query === "messages") { validateMessagePage(params.args); return sessionBackend.query(params); }
        const noArgsQuery = ["view", "telemetry", "systemPrompt", "runtime", "plugins", "usage"].includes(query);
        const validResearch = query === "research"
          && (params.args === undefined || (typeof params.args === "string" && params.args.length <= 16_384));
        const validCompaction = query === "compaction"
          && typeof params.args === "string" && /^[1-9]\d*$/u.test(params.args) && Number.isSafeInteger(Number(params.args));
        if (!(noArgsQuery && params.args === undefined) && !validResearch && !validCompaction) {
          throw protocolError("invalid_query", "Invalid session query");
        }
        return sessionBackend.query(params);
      }
      if (method === "session/compact" && params.instructions !== undefined
        && (typeof params.instructions !== "string" || params.instructions.length > 16_384)) {
        throw protocolError("invalid_input", "Compaction instructions must be text within the size limit");
      }
      if (method === "session/configure" && !["off", "minimal", "low", "medium", "high", "xhigh"].includes(params.thinking_level)) {
        throw protocolError("invalid_input", "Unknown thinking level");
      }
      if (method === "session/retry" && (typeof params.task_id !== "string" || !/^[1-9]\d*$/u.test(params.task_id)
        || !Number.isSafeInteger(Number(params.task_id)))) throw protocolError("invalid_task", "Invalid runtime task ID");
      const action = { "session/compact": "compact", "session/configure": "configure", "session/reload": "reload", "session/pause": "pause", "session/retry": "retry" }[method];
      return deduplicate(method, params.request_id, cleanRequest(params), () => sessionBackend[action](params));
    }
    if (method === "session/list") return { sessions: (await listSessions(params.workspace_id)).map((session) => stripSessionClient(session)) };
    if (method === "session/read" || method === "session/attach") {
      if (Object.hasOwn(params, "view_stream")) throw protocolError("invalid_input", "Use the unified session/attach contract");
      await workspace(params.workspace_id);
      validateId(params.session_id, "session_id");
      const requestedCursor = parseSessionCursor(params, epoch);
      if (method === "session/attach") validateFields(params, ["workspace_id", "session_id", "after_cursor", "presentation"]);
      const sameEpoch = requestedCursor?.epoch === epoch;
      const afterSequence = sameEpoch ? requestedCursor.sequence : 0;
      const result = await readSession(params.workspace_id, params.session_id);
      const sessionKey = keyFor(params.workspace_id, params.session_id);
      if (method === "session/read" && result.session.online === false) {
        const cursorSequence = live.get(sessionKey)?.sequence ?? sessionSequences.get(sessionKey) ?? 0;
        const { view, ...publicResult } = result;
        return sanitizeClientResult({
          ...publicResult,
          ...(view ? { view_frame: { sequence: cursorSequence, view } } : {}),
          cursor: { epoch, sequence: cursorSequence },
        }, params.presentation === "terminal");
      }
      if (method === "session/attach") {
        addEventConsumer(sessionKey, client);
        client.subscriptions.add(sessionKey);
      }
      let liveRecord = live.get(sessionKey);
      if (!liveRecord) {
        liveRecord = { session: result.session, snapshot: result.snapshot, sequence: sessionSequences.get(sessionKey) || 0,
          updatedAt: new Date().toISOString(), history: [], historyBytes: 0 };
        live.set(sessionKey, liveRecord);
      }
      // An offline read has no Worker publication to refresh this record. Use
      // the durable view and clear pre-hibernation history so attach never
      // replays stale online: true frames alongside an offline snapshot.
      if ((!liveRecord.view || result.session.online === false) && result.view) {
        if (result.session.online === false) {
          liveRecord.history = [];
          liveRecord.historyBytes = 0;
        }
        liveRecord.session = result.session;
        liveRecord.snapshot = result.snapshot;
        liveRecord.view = result.view;
        liveRecord.viewStream = createViewStream();
        liveRecord.viewStream.next(result.view, liveRecord.sequence);
      }
      const { view: _view, ...publicResult } = result;
      const replay = sameEpoch ? (liveRecord?.history || []).map(row => row.item).filter(item => item.cursor.sequence > afterSequence) : [];
      const cursorSequence = liveRecord?.sequence ?? 0;
      const response = sanitizeClientResult({
        ...publicResult,
        ...(liveRecord.view ? { view_frame: { sequence: liveRecord.sequence, view: liveRecord.view } } : {}),
        ...(method === "session/attach" ? { events: replay } : {}),
        cursor: { epoch, sequence: cursorSequence },
      }, params.presentation === "terminal");
      // The current snapshot is sufficient when a replay would exceed one frame.
      if (response.events?.length && Buffer.byteLength(JSON.stringify(response)) > MAX_FRAME_BYTES - 1024) response.events = [];
      return response;
    }
    if (method === "session/detach") {
      validateFields(params, ["workspace_id", "session_id"]);
      await workspace(params.workspace_id);
      validateId(params.session_id, "session_id");
      const sessionKey = keyFor(params.workspace_id, params.session_id);
      client.subscriptions.delete(sessionKey);
      removeEventConsumer(sessionKey, client);
      const record = live.get(sessionKey);
      if (record && record.session?.online === false && !hasEventSubscribers(sessionKey) && !eventConsumers.has(sessionKey)) {
        live.delete(sessionKey);
      }
      return { accepted: true };
    }
    if (method === "session/create" || method === "session/resume") {
      await workspace(params.workspace_id);
      let firstResponse;
      const receipt = await deduplicate(method, params.request_id, cleanRequest(params), async () => {
        const result = method === "session/create"
          ? await sessionBackend.createSession({ workspace_id: params.workspace_id, session_id: params.session_id, model: params.model })
          : await sessionBackend.resumeSession({ workspace_id: params.workspace_id, session_id: params.session_id, model: params.model });
        const key = keyFor(params.workspace_id, result.session.session_id);
        if (clients.has(client)) addEventConsumer(key, client);
        acceptBackendEvent({ workspace_id: params.workspace_id, session_id: result.session.session_id,
          snapshot: result.snapshot, view: result.view, session: result.session, event: null });
        const record = live.get(key);
        const { view, ...publicResult } = result;
        firstResponse = sanitizeClientResult({ ...publicResult,
          ...(view ? { view_frame: { sequence: record.sequence, view: record.view } } : {}),
          cursor: { epoch, sequence: record.sequence } }, params.presentation === "terminal");
        return { session_id: result.session.session_id };
      });
      // Older receipts contain a full snapshot from the original Host epoch.
      const sessionId = receipt.session_id ?? receipt.session.session_id;
      const response = firstResponse ?? await handle(client, "session/read", { workspace_id: params.workspace_id,
        session_id: sessionId, presentation: params.presentation });
      if (response.session.online && clients.has(client)) addEventConsumer(keyFor(params.workspace_id, sessionId), client);
      return receipt.duplicate ? { ...response, duplicate: true } : response;
    }
    if (method === "session/remove") {
      await workspace(params.workspace_id);
      const key = keyFor(params.workspace_id, params.session_id);
      return deduplicate(method, params.request_id, cleanRequest(params), async () => {
        const removed = await sessionBackend.removeSession(params.workspace_id, params.session_id);
        live.delete(key);
        sessionSequences.delete(key);
        eventConsumers.delete(key);
        for (const peerClient of clients) {
          peerClient.subscriptions.delete(key);
        }
        onMonitorChange(params.workspace_id, { kind: "session", session_id: params.session_id, state: "removed" });
        return removed;
      });
    }
    if (method === "input/send" || method === "internal/job-event") {
      const internal = method === "internal/job-event";
      if (internal) {
        const expected = Buffer.from(jobToken || "");
        const actual = Buffer.from(typeof params.token === "string" ? params.token : "");
        if (!expected.length || actual.length !== expected.length || !timingSafeEqual(actual, expected)) {
          throw protocolError("internal_producer_required", "Job event admission requires the supervised producer identity");
        }
      } else if (params.source !== undefined && !["phone", "terminal", "user"].includes(params.source)) {
        throw protocolError("invalid_input_source", "External clients cannot declare an internal producer");
      }
      await workspace(params.workspace_id);
      validateId(params.request_id, "request_id");
      validateId(params.client_message_id, "client_message_id");
      if (!internal && (typeof params.text !== "string" || params.text.length === 0 || params.text.length > 1_000_000)) throw protocolError("invalid_input", "Input must contain text within the size limit");
      if (internal && (!Array.isArray(params.event_ids) || !params.event_ids.length || params.event_ids.length > JOB_EVENT_IDS_LIMIT
        || params.event_ids.some(id => typeof id !== "string" || !JOB_EVENT_ID.test(id)))) {
        throw protocolError("invalid_job_events", "Job Manager requires structured event_ids");
      }
      if (internal ? params.mode !== "next_run" : params.mode !== undefined && !["auto", "follow_up", "steer"].includes(params.mode)) throw protocolError("invalid_input", "Unsupported input mode");
      const payload = { workspace_id: params.workspace_id, session_id: params.session_id, client_message_id: params.client_message_id,
        ...(internal ? { event_ids: params.event_ids } : { text: params.text }), mode: params.mode || "auto", source: internal ? "job_manager" : "user" };
      return sessionBackend.sendInput(payload);
    }
    if (method === "input/status") {
      await workspace(params.workspace_id);
      validateId(params.session_id, "session_id");
      validateId(params.client_message_id, "client_message_id");
      return sessionBackend.inputStatus(params);
    }
    if (method === "turn/interrupt" || method === "model/select") {
      await workspace(params.workspace_id);
      if (method === "turn/interrupt") validateId(params.turn_id, "turn_id");
      return deduplicate(method, params.request_id, cleanRequest(params), async () => {
        if (method === "turn/interrupt") return sessionBackend.interrupt(params);
        return sessionBackend.selectModel(params);
      });
    }
    if (method === "models/list") {
      await workspace(params.workspace_id);
      return sessionBackend.models(params);
    }
    throw protocolError("method_not_found", `Unsupported Host method: ${method}`);
  }
  return {
    handle,
    onClientClose,
    hasActiveSubscribers: sessionKey => eventConsumers.has(sessionKey) || hasEventSubscribers(sessionKey),
  };
}

function sanitizeSnapshot(snapshot) {
  if (!snapshot || !Array.isArray(snapshot.messages)) throw protocolError("invalid_snapshot", "Harness snapshot requires messages");
  return snapshot;
}

function stripSessionClient(session) {
  if (!session || typeof session !== "object") return session;
  const { client: _client, ...safe } = session;
  return safe;
}

function sanitizeClientResult(result, includeClient) {
  if (!result || typeof result !== "object") return result;
  if (includeClient) return result;
  const { client: _client, ...safe } = result;
  if (safe.session) safe.session = stripSessionClient(safe.session);
  return safe;
}

function parseSessionCursor(params, currentEpoch) {
  if (Object.hasOwn(params, "after_sequence") || Object.hasOwn(params, "after_epoch")) {
    throw protocolError("invalid_cursor", "Use after_cursor: { epoch, sequence }");
  }
  const cursor = params.after_cursor;
  if (cursor === undefined) return null;
  if (!cursor || typeof cursor !== "object" || Array.isArray(cursor)
    || Object.keys(cursor).some(key => !["epoch", "sequence"].includes(key))
    || typeof cursor.epoch !== "string" || cursor.epoch.length === 0
    || !Number.isSafeInteger(cursor.sequence) || cursor.sequence < 0) {
    throw protocolError("invalid_cursor", "after_cursor requires an epoch and a non-negative integer sequence");
  }
  return cursor;
}

function validateModel(params, required) {
  const model = params.model;
  if (!Object.hasOwn(params, "provider") && model === undefined && !required) return;
  if (Object.hasOwn(params, "provider") || !model || typeof model !== "object" || Array.isArray(model)
    || Object.keys(model).some(key => !["provider", "id"].includes(key))
    || typeof model.provider !== "string" || !model.provider || typeof model.id !== "string" || !model.id) {
    throw protocolError("invalid_model", "model requires { provider, id }");
  }
}
