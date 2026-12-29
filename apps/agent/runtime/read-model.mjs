import { DatabaseSync } from "node:sqlite";
import { lstat } from "node:fs/promises";
import { join } from "node:path";
import { createHash } from "node:crypto";
import { loadPi } from "./source.mjs";
import { messagePage, messagePageStartId } from "./message-page.mjs";
import { createMonitorQueries, decodeRunCursor } from "../tasks/monitor-queries.mjs";
import { taskRecord, jobWaitDecision } from "../tasks/record.mjs";
import { projectExecutionPlan, projectExecutionUsage } from "../tasks/execution-plan.mjs";
import { createClientQueries } from "./services/queries.mjs";
import { sessionWorkReasons } from "./session-work.mjs";
import { hasPendingInput } from "./pending-input.mjs";
import { sessionActivityAt } from "../host/session-selection.mjs";

const fail = (code, message) => Object.assign(new Error(message), { code });
const isReadonlyWalRecovery = (cause, hasWal) => Boolean(hasWal) && (
  cause?.errcode === 1288
  || /SQLITE_READONLY_RECOVERY|attempt to write a readonly database/i.test(`${cause?.errstr || ""} ${cause?.message || ""}`)
);
const parse = row => row ? JSON.parse(row.record) : null;
const hash = value => createHash("sha256").update(value).digest("hex");
const mounted = ["pi.agent", "pi.live", "pi.inbox", "pi.provider", "pi.usage"];
const versions = { ...Object.fromEntries(mounted.map(kind => [kind, 1])),
  "coragent.user-tasks": 1, "coragent.user-task": 6, "coragent.run-index": 1,
  "coragent.input-provenance": 1, "coragent.input-head": 1, "coragent.task-user-recovery": 1 };

export const hibernatedHealth = () => ({ state: "hibernated", automatic_continuation_enabled: null,
  error: null, checking: false, last_checked_at: null, check_interval_ms: null, recovery_policy: null });

const USAGE_FIELDS = ["input", "output", "cacheRead", "cacheWrite", "reasoning", "totalTokens"];
const ZERO_USAGE_TOTALS = Object.freeze({ input: 0, output: 0, cacheRead: 0, cacheWrite: 0, reasoning: null, totalTokens: 0 });

/** Project only the durable Pi usage ledger. Missing/corrupt ledgers stay
 * explicitly unavailable so a fleet view never turns unknown usage into zero.
 * An initialized empty ledger ({ models: {}, tools: {} }) has 0 recorded spend
 * and remains available so newly created sessions do not poison fleet totals. */
export function projectUsage(ledger) {
  if (ledger === null || ledger === undefined) {
    return { schema_version: "coragent-usage/1", available: false, reason: "usage_unavailable", totals: null, models: {} };
  }
  if (!ledger || typeof ledger !== "object" || Array.isArray(ledger)
      || !ledger.models || typeof ledger.models !== "object" || Array.isArray(ledger.models)
      || (ledger.tools !== undefined && (!ledger.tools || typeof ledger.tools !== "object" || Array.isArray(ledger.tools)))) {
    return { schema_version: "coragent-usage/1", available: false, reason: "usage_corrupt", totals: null, models: {} };
  }
  const parseBucket = (bucket) => {
    const out = Object.create(null);
    const entries = Object.entries(bucket);
    for (const [name, value] of entries) {
      if (typeof name !== "string" || !name || !value || typeof value !== "object" || Array.isArray(value)) {
        return null;
      }
      const projected = {};
      for (const field of USAGE_FIELDS) {
        const raw = value[field];
        if (raw === undefined || raw === null) {
          projected[field] = null;
        } else if (typeof raw === "number" && Number.isFinite(raw) && raw >= 0) {
          projected[field] = raw;
        } else {
          return null;
        }
      }
      Object.defineProperty(out, name, { value: projected, enumerable: true, configurable: true, writable: true });
    }
    return { map: out, rows: entries.map(([, value]) => value) };
  };
  const modelsBucket = parseBucket(ledger.models);
  const toolsBucket = ledger.tools ? parseBucket(ledger.tools) : { map: Object.create(null), rows: [] };
  if (!modelsBucket || !toolsBucket) {
    return { schema_version: "coragent-usage/1", available: false, reason: "usage_corrupt", totals: null, models: {} };
  }
  const allRows = [...modelsBucket.rows, ...toolsBucket.rows];
  const models = Object.assign({}, modelsBucket.map);
  const tools = Object.assign({}, toolsBucket.map);
  if (!allRows.length) {
    return { schema_version: "coragent-usage/1", available: true, totals: { ...ZERO_USAGE_TOTALS }, models, ...(Object.keys(tools).length ? { tools } : {}) };
  }
  const totals = Object.fromEntries(USAGE_FIELDS.map(field => [field,
    allRows.every(value => typeof value[field] === "number" && Number.isFinite(value[field]))
      ? allRows.reduce((sum, value) => sum + value[field], 0) : null]));
  return { schema_version: "coragent-usage/1", available: true, totals, models, ...(Object.keys(tools).length ? { tools } : {}) };
}

/** Pi 1.4 / durable schema 2 read adapter. Never opens a Harness or runs migrations.
 * One short SQLite transaction captures every requested session fact. Python
 * queries happen after it closes and retain their own workspace transaction.
 * Cache only document decoding, bounded by bytes and entries; SQLite next_seq,
 * read in the transaction, invalidates it even on WAL reuse/checkpoint.
 */
export function createSessionReadModel({ sourceRoot, queryWorkspace, jobMonitors, maxCacheBytes = 16 * 1024 * 1024, maxCacheEntries = 512, automaticContinuationEnabled }) {
  const isAutomaticContinuationEnabled = () => (
    automaticContinuationEnabled !== undefined
      ? Boolean(automaticContinuationEnabled)
      : process.env.CORAGENT_AUTOMATIC_CONTINUATION !== "0"
  );
  const cache = new Map();
  let bytes = 0, delta;
  function remember(key, value) {
    const size = Buffer.byteLength(JSON.stringify(value));
    if (size > maxCacheBytes) return;
    const old = cache.get(key);
    if (old) { bytes -= old.size; cache.delete(key); }
    cache.set(key, { value, size }); bytes += size;
    while (bytes > maxCacheBytes || cache.size > maxCacheEntries) {
      const first = cache.keys().next().value;
      bytes -= cache.get(first).size; cache.delete(first);
    }
  }
  async function read(summary, select) {
    const path = join(summary.path, "session.sqlite");
    let hasWal = false;
    for (const suffix of ["", "-wal", "-shm"]) {
      const info = await lstat(path + suffix).catch(cause => {
        if (cause.code === "ENOENT" && suffix) return null;
        if (cause.code === "ENOENT") throw fail("session_storage_missing", "Session database is not initialized");
        throw cause;
      });
      if (info && (!info.isFile() || info.isSymbolicLink())) throw fail("invalid_session_storage", "Session storage must be a regular file");
      if (suffix === "-wal" && info && info.size > 0) hasWal = true;
    }
    const { apply } = await (delta ??= loadPi("delta", sourceRoot));
    let db;
    try {
      db = new DatabaseSync(path, { readOnly: true });
      db.exec("PRAGMA query_only = ON; PRAGMA busy_timeout = 100; BEGIN");
      const schema = db.prepare("SELECT name FROM sqlite_master WHERE name = 'durable_schema'").get();
      if (!schema || db.prepare("SELECT MAX(version) AS version FROM durable_schema").get().version !== 2) {
        throw fail("session_schema_unsupported", "Read-only queries require Pi 1.4 durable schema 2; resume the session to migrate it");
      }
      // ROOT_CONVERSATION_ID is 1 in the pinned Pi storage protocol. Detached
      // conversations may also have no owner and must not become the root.
      const conversation = parse(db.prepare("SELECT record FROM conversations WHERE id = 1 AND owner_conversation_id IS NULL").get());
      if (!conversation || conversation.parent) throw fail("session_schema_unsupported", "Session root conversation is unavailable or ambiguous");
      const id = conversation.id;
      const seq = db.prepare("SELECT next_seq FROM durable_metadata WHERE singleton = 1").get().next_seq;
      // Cache entries are per document; entries and tool results are never retained.
      const identity = db.prepare("PRAGMA database_list").get().file;
      const doc = (kind, key) => {
        const row = db.prepare("SELECT record FROM documents WHERE kind = ? AND scope_kind = 'conversation' AND owner_id = ? AND family = ? AND key_value = ? AND retired_at IS NULL ORDER BY created_at DESC LIMIT 1")
          .get(JSON.stringify(kind), id, key === undefined ? 0 : 1, JSON.stringify(key ?? ""));
        const record = parse(row);
        if (!record) return null;
        const cacheKey = JSON.stringify([identity, seq, record]);
        // Validate the stored revision before reuse; document seq protects against
        // file replacement with the same session/commit identities.
        const base = db.prepare("SELECT seq, version, content FROM document_revisions WHERE document_id = ? AND kind = 'base' ORDER BY seq DESC LIMIT 1").get(record.id);
        if (!base || base.version !== versions[kind]) throw fail("session_document_unsupported", `Unsupported document version: ${kind}`);
        const revisions = db.prepare("SELECT seq, kind, version, content FROM document_revisions WHERE document_id = ? AND seq > ? ORDER BY seq").all(record.id, base.seq);
        const signature = hash(JSON.stringify([cacheKey, base, revisions]));
        const cached = cache.get(signature);
        if (cached) { cache.delete(signature); cache.set(signature, cached); return structuredClone(cached.value); }
        let value = JSON.parse(base.content);
        for (const revision of revisions) {
          if (revision.kind !== "delta" || revision.version !== base.version) throw fail("session_document_unsupported", `Invalid document revision: ${kind}`);
          value = apply(value, JSON.parse(revision.content));
        }
        remember(signature, value);
        return structuredClone(value);
      };
      const submission = submissionId => parse(db.prepare("SELECT record FROM submissions WHERE conversation_id = ? AND id = ?").get(id, submissionId));
      const entries = () => {
        const head = parse(db.prepare("SELECT record FROM entries WHERE conversation_id = ? AND head IS NOT NULL ORDER BY id DESC LIMIT 1").get(id));
        const rows = db.prepare("SELECT record FROM entries WHERE conversation_id = ? AND head IS NULL AND id >= ? ORDER BY id").all(id, head?.head ?? 0).map(parse);
        return head ? [head, ...rows] : rows;
      };
      const entriesFrom = function* (minId = 0, batchSize = 64, includeHead = true) {
        const head = parse(db.prepare("SELECT record FROM entries WHERE conversation_id = ? AND head IS NOT NULL ORDER BY id DESC LIMIT 1").get(id));
        const resumeAtHead = Boolean(head && !includeHead && head.id === minId);
        // The normal view exposes the current compaction head first. On a
        // cursor continuation, only include it when the cursor points at the
        // head itself. When resuming inside a chunked compaction head, retained
        // entries start at head.head even when head.head < head.id.
        if (head && head.id >= minId && (includeHead || resumeAtHead)) yield head;
        const stmt = db.prepare("SELECT id, record FROM entries WHERE conversation_id = ? AND head IS NULL AND id >= ? ORDER BY id LIMIT ?");
        let nextId = resumeAtHead ? (head.head ?? 0) : Math.max(head?.head ?? 0, minId);
        while (true) {
          const batch = stmt.all(id, nextId, batchSize);
          if (!batch.length) break;
          for (const row of batch) yield parse(row);
          if (batch.length < batchSize) break;
          nextId = batch[batch.length - 1].id + 1;
        }
      };
      return select({ conversation, doc, submission, entries, entriesFrom, seq,
        activity: () => sessionActivityAt(summary.createdAt, { transcript: db.prepare(`
          SELECT json_extract(message.value, '$.timestamp') AS timestamp
          FROM entries, json_each(entries.record, '$.model') AS message
          WHERE conversation_id = ? AND (entries.id = (SELECT MAX(id) FROM entries WHERE conversation_id = ? AND head IS NOT NULL)
            OR (head IS NULL AND entries.id >= COALESCE((SELECT head FROM entries WHERE conversation_id = ? AND head IS NOT NULL ORDER BY id DESC LIMIT 1), 0)))
        `).all(id, id, id) }),
        pendingExecution: () => Boolean(db.prepare("SELECT id FROM tasks WHERE conversation_id = ? AND status != 'terminal' LIMIT 1").get(id)
          || db.prepare("SELECT id FROM submissions WHERE conversation_id = ? AND status IN ('queued', 'placed') AND json_extract(record, '$.type') = 'input' LIMIT 1").get(id)),
        byRequest: requestId => parse(db.prepare("SELECT record FROM submissions WHERE conversation_id = ? AND request_id = ?").get(id, JSON.stringify(requestId))),
        entry: entryId => parse(db.prepare("SELECT record FROM entries WHERE conversation_id = ? AND id = ?").get(id, entryId)),
        tasks: (limit, cursor) => {
          const descending = cursor?.order === "descending";
          const rows = db.prepare(`SELECT record FROM tasks WHERE conversation_id = ? AND id ${descending ? "<" : ">"} ? ORDER BY id ${descending ? "DESC" : "ASC"} LIMIT ?`)
            .all(id, cursor?.after ?? (descending ? Number.MAX_SAFE_INTEGER : -1), limit + 1).map(parse);
          return { items: rows.slice(0, limit), ...(rows.length > limit ? { next: { after: rows[limit - 1].id, order: descending ? "descending" : "ascending" } } : {}) };
        },
      });
    } catch (cause) {
      if (isReadonlyWalRecovery(cause, hasWal)) {
        throw fail("session_wal_recovery_required", "Session SQLite WAL has uncheckpointed frames and requires writer recovery");
      }
      throw cause;
    } finally { db?.close(); }
  }
  const queryKernel = summary => ({ execute_command: (command, params) => queryWorkspace(summary.workspaceId, command, params) });
  async function inspect(summary, metadata = false) {
    let state;
    try {
      state = await read(summary, store => {
        const index = store.doc("coragent.user-tasks");
        const task = index?.current ? taskRecord(store.doc("coragent.user-task", index.current)) : null;
        const latest = index?.latest_user_submission_id ? store.submission(Number(index.latest_user_submission_id)) : null;
        if (index?.current && !task || index?.latest_user_submission_id && !latest) {
          throw fail("session_storage_incomplete", "Session recovery references missing durable records");
        }
        const completionSubmission = task?.state === "completing" && task.completion_submission_id
          ? store.submission(Number(task.completion_submission_id)) : null;
        return { task, seq: store.seq, reasons: sessionWorkReasons({ index, task,
          live: store.doc("pi.live"), inbox: store.doc("pi.inbox"), pendingExecution: store.pendingExecution(),
          latestUserSubmission: latest, completionSubmission,
          userRecoveryAttempt: task?.execution_recovery ? store.doc("coragent.task-user-recovery", task.user_task_id) : null,
          automaticContinuationEnabled: isAutomaticContinuationEnabled() }),
          ...(metadata ? { updated_at: store.activity(), model: store.doc("pi.agent")?.model ?? null } : {}) };
      });
    } catch (cause) {
      if (cause?.code === "session_wal_recovery_required") {
        return { reasons: ["wal_recovery"], ...(metadata ? { updated_at: new Date(summary.createdAt).toISOString(), model: null } : {}) };
      }
      throw cause;
    }
    // A settled wait may sleep only when Job Manager owns every wake. Already
    // completed waits still need reconciliation, even if an event was acknowledged.
    if (state.task?.state === "waiting" && !state.reasons.length) {
      const task = state.task;
      if (!task.wait?.job_ids?.length || !["all", "any"].includes(task.wait.mode)) {
        throw fail("session_wait_invalid", "Waiting task has no valid Job wait");
      }
      const jobs = new Map();
      let cursor;
      do {
        const page = await queryWorkspace(summary.workspaceId, "job_list", {
          session_id: summary.id, user_task_id: task.user_task_id, limit: 100, ...(cursor ? { cursor } : {}) });
        for (const job of page.jobs) jobs.set(job.job_id, job);
        cursor = page.next_cursor;
      } while (cursor);
      const decision = jobWaitDecision(task, jobs);
      if (decision.ready) {
        state.reasons.push(decision.recoveries ? "wait_reconcile" : "wait_ready");
      } else if (decision.pendingGrace) {
        // The unknown event may already have been acknowledged. Keep the
        // controller timer until the gap closes or one recovery becomes due.
        state.reasons.push("wait_observation");
      } else {
        const { monitors } = await jobMonitors(summary.workspaceId);
        if (task.wait.job_ids.some(jobId => !jobs.has(jobId) || !monitors.some(monitor => monitor.job_id === jobId
          && monitor.workspace_id === summary.workspaceId && monitor.session_id === summary.id
          && monitor.user_task_id === task.user_task_id && monitor.wake_policy === "next_run"))) state.reasons.push("wait_unowned");
      }
    }
    const { task, ...result } = state;
    return result;
  }
  async function projectTask(task, summary) {
    task = taskRecord(task);
    if (!task) return null;
    let jobs = [];
    try {
      if (task.execution_selection) {
        let cursor;
        do {
          const page = await queryKernel(summary).execute_command("job_list", { session_id: summary.id, user_task_id: task.user_task_id, limit: 100, ...(cursor ? { cursor } : {}) });
          jobs.push(...page.jobs); cursor = page.next_cursor;
        } while (cursor);
      }
    } catch { return { ...task, execution_progress: null, execution_usage: null, execution_usage_error: "execution_usage_unavailable" }; }
    return { ...task, execution_progress: projectExecutionPlan(task, jobs), ...(task.execution_selection ? { execution_usage: projectExecutionUsage(task, jobs) } : {}) };
  }
  async function wakePreflight(summary) {
    let state;
    try {
      state = await read(summary, store => {
        const index = store.doc("coragent.user-tasks");
        const task = index?.current ? taskRecord(store.doc("coragent.user-task", index.current)) : null;
        return {
          index,
          task,
          live: store.doc("pi.live"),
          inbox: store.doc("pi.inbox"),
          pendingExecution: store.pendingExecution(),
        };
      });
    } catch (cause) {
      if (cause?.code === "session_wal_recovery_required") return { action: "wake" };
      throw cause;
    }
    if (state.live?.run || state.pendingExecution || hasPendingInput(state.inbox?.items)) return { action: "wake" };
    if (state.index?.automatic_suppressed || state.task?.state === "paused" || state.task?.state === "completing") {
      return { action: "defer", code: "task_paused", message: "Task is paused or completing; Job wake deferred without opening Worker" };
    }
    if (state.task?.state === "blocked") {
      return { action: "defer", code: "task_blocked", message: "Task is blocked; Job wake deferred without opening Worker" };
    }
    if (state.task?.execution_recovery) {
      return { action: "defer", code: "task_execution_recovery", message: "Execution recovery is pending or needs attention; Job wake deferred without opening Worker" };
    }
    if (state.task?.state === "waiting" && state.task.wait?.job_ids?.length && ["all", "any"].includes(state.task.wait.mode)) {
      const jobs = new Map();
      let cursor;
      do {
        const page = await queryWorkspace(summary.workspaceId, "job_list", {
          session_id: summary.id, user_task_id: state.task.user_task_id, limit: 100, ...(cursor ? { cursor } : {}) });
        for (const job of page.jobs) jobs.set(job.job_id, job);
        cursor = page.next_cursor;
      } while (cursor);
      if (!jobWaitDecision(state.task, jobs).ready) {
        return { action: "defer", code: "task_waiting", message: "Waiting task has unfinished Job dependencies; wake deferred" };
      }
    }
    return { action: "wake" };
  }
  return {
    clear() { cache.clear(); bytes = 0; },
    work: async summary => (await inspect(summary)).reasons,
    workWithSeq: summary => inspect(summary, false),
    recovery: summary => inspect(summary, true),
    wakePreflight,
    submission: (summary, requestId) => read(summary, store => store.byRequest(requestId)),
    usage: summary => read(summary, store => projectUsage(store.doc("pi.usage"))),
    async view(summary) {
      return read(summary, store => {
        const docs = Object.fromEntries(mounted.map(kind => [kind, store.doc(kind)]).filter(([, value]) => value !== null));
        const head = store.doc("coragent.input-head");
        return { view: { conversation: store.conversation, entries: store.entries(), docs }, latest: head?.id ? store.submission(head.id) : null };
      });
    },
    messages: (summary, args) => {
      const scope = JSON.stringify([summary.workspaceId, summary.id]);
      const startId = messagePageStartId(args, scope);
      return read(summary, store => messagePage(
        store.entriesFrom(startId, 64, args?.cursor === undefined), args, scope,
      ));
    },
    async research(summary, input) {
      const task = await read(summary, store => {
        const index = store.doc("coragent.user-tasks");
        return index?.current ? taskRecord(store.doc("coragent.user-task", index.current)) : null;
      });
      return createClientQueries({ workspaceId: summary.workspaceId, sessionId: summary.id,
        queryBridge: queryKernel(summary), currentTask: () => projectTask(task, summary) }).research(input);
    },
    async monitor(summary, method, params = {}) {
      const state = await read(summary, store => {
        const index = store.doc("coragent.user-tasks");
        const task = method === "monitor/overview" && index?.current ? taskRecord(store.doc("coragent.user-task", index.current)) : null;
        const result = { conversationId: store.conversation.id, index, task, live: store.doc("pi.live"), tasks: new Map(), submissions: new Map(), origins: new Map(), entries: new Map() };
        if (method === "monitor/tasks") {
          const offset = params.cursor === undefined ? 0 : Number(params.cursor), limit = params.limit || 25;
          if (!Number.isSafeInteger(offset) || offset < 0) throw fail("invalid_cursor", "Task cursor must be a nonnegative integer");
          const ids = [...(index?.ids || [])].reverse();
          result.page = { items: ids.slice(offset, offset + limit).map(key => {
            const value = store.doc("coragent.user-task", key);
            if (!value?.user_task_id) throw fail("task_not_found", "User task does not exist in this conversation");
            return taskRecord(value);
          }), next_cursor: offset + limit < ids.length ? String(offset + limit) : null };
        }
        if (method === "monitor/task/read") {
          const selected = store.doc("coragent.user-task", params.user_task_id);
          if (!selected?.user_task_id) throw fail("task_not_found", "User task does not exist in this conversation");
          result.tasks.set(params.user_task_id, taskRecord(selected));
        }
        if (method === "monitor/runs" || method === "monitor/run/read") {
          result.runIndex = store.doc("coragent.run-index");
          if (method === "monitor/runs") {
            const offset = params.cursor ? Number(params.cursor) : 0, limit = params.limit || 25;
            if (!Number.isSafeInteger(offset) || offset < 0) throw fail("invalid_cursor", "Run cursor must be a nonnegative integer");
            for (const run of (result.runIndex?.runs || []).filter(run => !params.user_task_id || run.user_task_id === params.user_task_id).toReversed().slice(offset, offset + limit)) {
              const record = store.submission(Number(run.run_id));
              result.submissions.set(Number(run.run_id), record);
              if (record?.requestId) result.origins.set(record.requestId, store.doc("coragent.input-provenance", hash(record.requestId)));
            }
          } else {
            if (!result.runIndex?.runs?.some(run => run.run_id === params.run_id)) throw fail("run_not_found", "Execution run does not exist in this session");
            const cursor = decodeRunCursor(params.cursor);
            result.taskPage = store.tasks(params.limit || 25, cursor);
            for (const task of result.taskPage.items) {
              const id = task.state.outcome?.result?.entryId;
              if (id) result.entries.set(id, store.entry(id));
            }
          }
        }
        return result;
      });
      const controller = {
        current: async () => state.task,
        list: async () => state.page,
        read: params => projectTask(state.tasks.get(params.user_task_id), summary),
        inputOrigin: record => state.origins.get(record?.requestId),
        health: hibernatedHealth,
      };
      const docs = { "pi.live": state.live, "coragent.user-tasks": state.index, "coragent.run-index": state.runIndex };
      const { handlers } = createMonitorQueries({ controller, workspaceId: summary.workspaceId, sessionId: summary.id,
        LiveDoc: "pi.live", UserTasks: "coragent.user-tasks", RunIndex: "coragent.run-index", queryKernel: queryKernel(summary),
        harness: { snapshot: kind => docs[kind], submission: id => ({ status: () => state.submissions.get(id) }) },
        conversation: { id: state.conversationId, commit: action => action({ scanTasks: () => state.taskPage, entry: id => state.entries.get(id) }) },
      });
      if (!handlers[method]) throw fail("method_not_found", "Unknown Monitor query");
      return handlers[method](params);
    },
  };
}
