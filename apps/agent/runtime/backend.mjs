import { fromRpcError } from "../transport/rpc-error.mjs";
import { integerPolicy } from "../platform/runtime-policy.mjs";
import { createWorkerRecovery } from "./recovery.mjs";
import { createGlobalModelGate } from "./model-gate.mjs";
import { hasPendingInput } from "./pending-input.mjs";
import { MONITOR_SERVICE_ID, MONITOR_MUTATIONS } from "../contracts/monitor.mjs";
import { createSessionReadModel } from "./read-model.mjs";
import { JOB_ADMISSION_SERVICE_ID } from "./admission/jobs.mjs";
import { SESSION_ADMISSION_SERVICE_ID } from "./admission/session.mjs";
import { CLIENT_QUERIES_SERVICE_ID } from "./services/queries.mjs";
import { createSessionCatalog } from "./session-catalog.mjs";
import { startSessionWorker } from "./worker-process.mjs";
import { realpath, mkdir, open, lstat, link, unlink } from "node:fs/promises";
import { isDeepStrictEqual } from "node:util";
import { createWorkspaceCatalog } from "../host/workspaces.mjs";
import { randomBytes, createHash } from "node:crypto";
import { join, resolve } from "node:path";
import { sessionActivityAt } from "../host/session-selection.mjs";

const INPUT_SERVICE = "coragent.input-admission";

/** CoRAgent owns processes and session discovery; Pi Durable owns execution and storage. */
export async function createCoRAgentHarnessBackend(options = {}) {
  const sourceRoot = absolute(options.sourceRoot || process.env.CORAGENT_PI_RUNTIME_ROOT, "sourceRoot");
  const packageRoot = await realpath(absolute(options.packageRoot || process.env.CORAGENT_PACKAGE_ROOT, "packageRoot"));
  const workspaceRoot = absolute(options.workspaceRoot, "workspaceRoot");
  const serverDirectory = absolute(options.serverDirectory, "serverDirectory");
  const sessionDir = absolute(options.sessionDir, "sessionDir");
  const stateRoot = absolute(options.stateRoot || join(serverDirectory, ".."), "stateRoot");
  const producerToken = await internalProducerToken(stateRoot);
  const workspaceCatalog = options.workspaceCatalog || createWorkspaceCatalog(workspaceRoot);
  const readModel = createSessionReadModel({ sourceRoot,
    queryWorkspace: (workspaceId, command, params) => workspaceCatalog.query(workspaceId, command, params),
    jobMonitors: workspaceId => workspaceCatalog.jobMonitors(workspaceId),
    ...(options.automaticContinuationEnabled !== undefined ? { automaticContinuationEnabled: options.automaticContinuationEnabled } : {}) });
  const catalog = createSessionCatalog(sessionDir);
  const summaries = new Map((await catalog.list()).map(item => [`${item.workspaceId}/${item.id}`, item]));
  const bindings = new Map(), pending = new Map(), removals = new Map(), hibernations = new Map(), cachedOverviews = new Map();
  const readers = new Map(), dormant = new Map();
  const timers = new Set();
  const modelGate = options.modelGate || createGlobalModelGate();
  const ownsModelGate = !options.modelGate;
  const idleHibernateMs = options.idleHibernateMs ?? integerPolicy(process.env, "CORAGENT_WORKER_IDLE_HIBERNATE_MS", 120_000, 0);
  const maxActiveWorkers = options.maxActiveWorkers ?? integerPolicy(process.env, "CORAGENT_MAX_ACTIVE_WORKERS", 16, 0);
  const serverId = options.serverId || "local";
  let socketPath = options.socketPath || join(serverDirectory, `${serverId}.sock`);
  let eventHandler = () => {}, hasActiveSubscribers = () => false, closed = false, closePromise;
  const recoveryHealth = { state: "recovering", scanned: 0, skipped: 0, recovered: 0, failures: [] };
  function clearRecoveryFailure(summary) {
    recoveryHealth.failures = recoveryHealth.failures.filter(item =>
      item.workspace_id !== summary.workspaceId || item.session_id !== summary.id);
    if (recoveryHealth.state !== "recovering" && !recoveryHealth.failures.length) recoveryHealth.state = closed ? "stopped" : "ready";
  }
  const workspace = async (id, extra = {}) => (await workspaceCatalog.resolve(id, extra)).source_root;
  const clientDescriptor = sessionId => ({ transport: "unix", server_id: serverId,
    socket_path: socketPath, server_directory: serverDirectory, session_id: sessionId });
  function summaryFor(summary, binding) {
    const key = `${summary.workspaceId}/${summary.id}`;
    const cached = !binding ? dormant.get(key) : null;
    if (cached) return { ...cached, online: false, hibernated: true, is_streaming: false, turn_id: null, client: null };
    const raw = binding?.snapshot || normalizeLane(null);
    const created = new Date(summary.createdAt).toISOString();
    return { workspace_id: summary.workspaceId, session_id: summary.id, cwd: summary.cwd,
      online: Boolean(binding && !binding.worker.isClosed()), hibernated: Boolean(!binding && dormant.has(key)),
      is_streaming: Boolean(raw.operation),
      turn_id: raw.operation?.operationId || null, name: null, created_at: created,
      updated_at: sessionActivityAt(summary.createdAt, raw), model: normalizeModelIdentity(raw.configuration?.model),
      client: binding ? clientDescriptor(summary.id) : null };
  }
  function findSummary(workspaceId, sessionId) {
    const summary = summaries.get(`${workspaceId}/${sessionId}`);
    if (!summary) throw error("session_not_found", "Session is not present in this workspace");
    return summary;
  }
  function publish(binding) {
    if (closed || binding.closed || removals.has(binding.key)) return;
    const lane = binding.snapshot;
    const failure = lane.operation === null ? normalizeOperationFailure(lane.lastResult) : null;
    eventHandler({ workspace_id: binding.summary.workspaceId, session_id: binding.summary.id,
      session: summaryFor(binding.summary, binding), getSnapshot: () => hostSnapshot(lane),
      failure, view: binding.view, event: null });
  }
  async function withBinding(binding, action, { activity = true } = {}) {
    binding.inFlight += 1;
    if (activity) { binding.activity++; binding.lastActivityAt = Date.now(); }
    try { return await action(); }
    finally { binding.inFlight -= 1; if (activity) binding.lastActivityAt = Date.now(); }
  }
  async function serviceCall(binding, service, method, ...args) {
    const query = service === MONITOR_SERVICE_ID && !MONITOR_MUTATIONS.includes(args[0]?.method)
      || service === INPUT_SERVICE && ["status", "latest"].includes(method) || service === CLIENT_QUERIES_SERVICE_ID
      || service === JOB_ADMISSION_SERVICE_ID;
    return withBinding(binding, () => binding.worker.request("service", { service, method, hasArgs: args.length > 0, ...(args.length > 0 ? { args: args[0] } : {}) }), { activity: !query });
  }
  /** Reads may join an already requested startup, but never initiate one. */
  function querySession(workspaceId, sessionId, online, offline) {
    const key = `${workspaceId}/${sessionId}`;
    if (closed) return Promise.reject(error("backend_closed", "Harness backend is closed"));
    if (removals.has(key)) return Promise.reject(error("session_removing", "Session is being removed"));
    return trackReader(key, runQuerySession(workspaceId, sessionId, online, offline));
  }
  function trackReader(key, operation) {
    const active = readers.get(key) ?? new Set();
    readers.set(key, active); active.add(operation);
    return operation.finally(() => {
      active.delete(operation);
      if (!active.size) readers.delete(key);
    });
  }
  async function runQuerySession(workspaceId, sessionId, online, offline) {
    const key = `${workspaceId}/${sessionId}`;
    const root = await workspace(workspaceId);
    const summary = findSummary(workspaceId, sessionId);
    const [cwd, resolvedRoot] = await Promise.all([realpath(summary.cwd), realpath(root)]);
    if (cwd !== resolvedRoot) throw error("workspace_mismatch", "Session directory does not match its workspace");
    if (pending.has(key)) await pending.get(key).catch(() => {});
    while (hibernations.has(key)) await hibernations.get(key);
    if (closed) throw error("backend_closed", "Harness backend is closed");
    if (removals.has(key)) throw error("session_removing", "Session is being removed");
    findSummary(workspaceId, sessionId);
    const binding = bindings.get(key);
    if (binding && !binding.closed && !binding.worker.isClosed()) return withBinding(binding, () => online(binding), { activity: false });
    return offline(summary);
  }
  async function captureOverview(binding) {
    if (binding.closed || binding.worker.isClosed()) return cachedOverviews.get(binding.key)?.overview ?? null;
    const response = await serviceCall(binding, MONITOR_SERVICE_ID, "handle", { method: "monitor/overview", params: {} });
    if (response.error) throw fromRpcError(response.error);
    cachedOverviews.set(binding.key, {
      sequence: binding.sequence,
      summary: summaryFor(binding.summary, binding),
      overview: response.result,
      updatedAt: new Date().toISOString(),
    });
    return response.result;
  }
  function isHibernatable(binding, overview) {
    if (binding.closed || binding.hibernating || binding.inFlight > 0) return false;
    if (binding.snapshot.operation !== null) return false;
    if (hasActiveSubscribers(binding.key)) return false;
    if (hasPendingInput(binding.view?.docs?.["pi.inbox"]?.items)) return false;
    const task = overview?.task;
    if (!task) return overview?.continuation?.state !== "retrying";
    if (["completed", "partial", "cancelled", "waiting", "paused", "blocked"].includes(task.state)) return true;
    if (overview?.continuation?.state === "attention_required" || task.execution_recovery?.state === "attention_required") return true;
    if (overview?.continuation?.state === "disabled") return true;
    return false;
  }
  async function hibernateBinding(binding, overview) {
    if (closed || binding.closed || binding.hibernating || removals.has(binding.key) || hibernations.has(binding.key)) return false;
    const snapshotOverview = overview ?? await captureOverview(binding);
    if (closed || removals.has(binding.key) || hibernations.has(binding.key) || !isHibernatable(binding, snapshotOverview)) return false;
    const sequence = binding.sequence;
    const activity = binding.activity;
    const workState = await trackReader(binding.key, readModel.workWithSeq(binding.summary));
    if (workState.reasons.length) return false;
    if (sequence !== binding.sequence || activity !== binding.activity || !isHibernatable(binding, snapshotOverview)
      || closed || removals.has(binding.key) || hibernations.has(binding.key)) return false;
    // Flush any debounced (16ms) Worker view publication before closing so an
    // internal Task Controller settleWait/reconcile commit cannot be stranded.
    const finalView = await withBinding(binding, () => binding.worker.request("snapshot"), { activity: false });
    if (finalView?.docs?.["pi.live"]?.run || hasPendingInput(finalView?.docs?.["pi.inbox"]?.items)) return false;
    const recheck = await trackReader(binding.key, readModel.workWithSeq(binding.summary));
    if (recheck.reasons.length || (workState.seq !== undefined && recheck.seq !== workState.seq)) return false;
    if (sequence !== binding.sequence || activity !== binding.activity || !isHibernatable(binding, snapshotOverview)
      || closed || removals.has(binding.key) || hibernations.has(binding.key)) return false;
    cachedOverviews.set(binding.key, {
      sequence: binding.sequence,
      summary: { ...summaryFor(binding.summary, binding), online: false, hibernated: true, client: null },
      overview: snapshotOverview,
      updatedAt: new Date().toISOString(),
    });
    dormant.set(binding.key, cachedOverviews.get(binding.key).summary);
    binding.hibernating = true;
    binding.closed = true;
    bindings.delete(binding.key);
    modelGate.releaseSession(binding.key);
    const closing = binding.worker.close().finally(() => hibernations.delete(binding.key));
    hibernations.set(binding.key, closing);
    await closing;
    return true;
  }
  async function sweepIdleWorkers({ force = false, limit = Infinity, excludeKey = null } = {}) {
    if (closed || (!force && idleHibernateMs <= 0)) return 0;
    const nowMs = Date.now();
    let hibernated = 0;
    const candidates = [...bindings.values()]
      .filter(binding => binding.key !== excludeKey && !binding.closed && !binding.hibernating && binding.inFlight === 0)
      .sort((a, b) => a.lastActivityAt - b.lastActivityAt);
    for (const binding of candidates) {
      if (closed || hibernated >= limit) break;
      if (!force && nowMs - binding.lastActivityAt < idleHibernateMs) continue;
      if (binding.snapshot.operation !== null || hasActiveSubscribers(binding.key)) continue;
      try {
        const overview = await captureOverview(binding);
        if (isHibernatable(binding, overview) && await hibernateBinding(binding, overview)) hibernated += 1;
      } catch { /* Leave worker running if overview capture failed. */ }
    }
    return hibernated;
  }
  async function refreshOutcome(binding) {
    const sequence = binding.sequence;
    const response = await serviceCall(binding, INPUT_SERVICE, "latest");
    if (response.error) throw fromRpcError(response.error);
    if (binding.closed || sequence !== binding.sequence) return false;
    const nextResult = submissionOutcome(response.result);
    const nextFaulted = response.result?.status === "unanswered" && response.result?.reason === "faulted";
    if (isDeepStrictEqual(binding.snapshot.lastResult, nextResult) && binding.snapshot.faulted === nextFaulted) return false;
    binding.snapshot = { ...binding.snapshot, lastResult: nextResult, faulted: nextFaulted };
    return true;
  }
  const workerRecovery = createWorkerRecovery({
    allowed: summary => !closed && !removals.has(`${summary.workspaceId}/${summary.id}`)
      && summaries.has(`${summary.workspaceId}/${summary.id}`),
    open: summary => openBinding(summary.workspaceId, summary.id),
    onFailure(summary, cause) {
      recoveryHealth.state = "degraded";
      recoveryHealth.failures = recoveryHealth.failures.filter(item =>
        item.workspace_id !== summary.workspaceId || item.session_id !== summary.id);
      recoveryHealth.failures.push({ workspace_id: summary.workspaceId, session_id: summary.id,
        code: cause.code || "worker_restart_failed", message: cause.message });
    },
    onSuccess: clearRecoveryFailure,
  });
  function restart(binding) {
    modelGate.releaseSession(binding.key);
    if (closed || binding.closed || binding.hibernating) return;
    binding.closed = true; bindings.delete(binding.key);
    workerRecovery.schedule(binding.summary);
  }
  async function openBinding(workspaceId, sessionId, model, { forRecovery = false, touchActivity = true } = {}) {
    const key = `${workspaceId}/${sessionId}`;
    if (closed) throw error("backend_closed", "Harness backend is closed");
    if (removals.has(key)) throw error("session_removing", "Session is being removed");
    while (hibernations.has(key)) await hibernations.get(key);
    if (closed) throw error("backend_closed", "Harness backend is closed");
    if (removals.has(key)) throw error("session_removing", "Session is being removed");
    const existing = bindings.get(key);
    if (existing && !existing.closed && !existing.hibernating && !existing.worker.isClosed()) {
      if (touchActivity) {
        existing.activity++;
        existing.lastActivityAt = Date.now();
        if (!forRecovery) existing.touchedByClient = true;
      }
      return existing;
    }
    if (pending.has(key)) {
      const bound = await pending.get(key);
      if (touchActivity && !forRecovery) { bound.touchedByClient = true; bound.lastActivityAt = Date.now(); }
      return bound;
    }
    const opening = (async () => {
      if (maxActiveWorkers > 0 && bindings.size >= maxActiveWorkers) {
        await sweepIdleWorkers({ force: true, limit: bindings.size - maxActiveWorkers + 1, excludeKey: key });
      }
      const root = await workspace(workspaceId, { attach: true });
      const summary = findSummary(workspaceId, sessionId);
      const resolvedCwd = await realpath(summary.cwd);
      const resolvedRoot = await realpath(root);
      if (resolvedCwd !== resolvedRoot) {
        throw error(
          "workspace_mismatch",
          `Session directory does not match its workspace (session cwd: ${resolvedCwd}, workspace root: ${resolvedRoot}; run coragent migrate rebind if this workspace moved)`,
        );
      }
      const binding = { key, summary, snapshot: normalizeLane(null), sequence: 0, activity: 0, closed: false, hibernating: false, touchedByClient: !forRecovery, inFlight: 0, lastActivityAt: Date.now(), view: null };
      const update = view => {
        if (binding.closed || closed) return;
        binding.lastActivityAt = Date.now();
        binding.snapshot = normalizeLane(view, binding.view, binding.snapshot); binding.view = view; binding.sequence++;
        publish(binding);
        if (!view.docs["pi.live"]?.run) void refreshOutcome(binding).then(changed => { if (changed) publish(binding); }).catch(cause => {
          if (!binding.closed && !closed) process.stderr.write(`CoRAgent Harness: failed to refresh session outcome for ${binding.key}: ${cause?.message || cause}\n`);
        });
      };
      if (closed) throw error("backend_closed", "Harness backend is closed");
      if (removals.has(key)) throw error("session_removing", "Session is being removed");
      binding.worker = startSessionWorker({ sourceRoot, packageRoot, metadata: summary, producerToken,
        model: model || options.model, onView: update, onExit: () => restart(binding),
        onHostRequest: (method, params) => {
          if (method === "model_gate/acquire") return modelGate.acquire({ ...params, sessionKey: key });
          if (method === "model_gate/cancel") return modelGate.cancel({ ...params, sessionKey: key });
          if (method === "model_gate/release") return modelGate.release(params);
          throw error("method_not_found", `Unsupported host request: ${method}`);
        } });
      try {
        const view = await binding.worker.startup;
        if (closed) throw error("backend_closed", "Harness backend is closed");
        if (binding.worker.isClosed()) throw error("worker_unavailable", "Session worker exited during startup");
        bindings.set(key, binding); dormant.delete(key); update(view);
        clearRecoveryFailure(summary);
        const stable = setTimeout(() => { timers.delete(stable); if (!binding.closed) workerRecovery.reset(key); }, 60_000);
        stable.unref(); timers.add(stable);
        return binding;
      } catch (cause) { binding.closed = true; await binding.worker.close(); throw cause; }
    })();
    pending.set(key, opening);
    try { return await opening; } finally { pending.delete(key); }
  }
  async function inputStatus(binding, requestId) {
    const response = await serviceCall(binding, INPUT_SERVICE, "status", { requestId });
    if (response.error) throw fromRpcError(response.error);
    return submissionReceipt(response.result, requestId);
  }
  async function applyModel(binding, model) {
    if (model) await withBinding(binding, () => binding.worker.request("model/select", model));
  }
  async function resultFor(binding) {
    binding.view = await withBinding(binding, () => binding.worker.request("snapshot"), { activity: false });
    binding.snapshot = normalizeLane(binding.view, null, binding.snapshot); binding.sequence++;
    await refreshOutcome(binding);
    publish(binding);
    return { session: summaryFor(binding.summary, binding), snapshot: hostSnapshot(binding.snapshot),
      view: { ...binding.view, failure: hostSnapshot(binding.snapshot).runtime_error },
      client: clientDescriptor(binding.summary.id) };
  }
  const recovery = recoverSessionCatalog({ sessions: [...summaries.values()], workspaceCatalog,
    readWork: summary => querySession(summary.workspaceId, summary.id,
      async () => [], async () => {
        const state = await readModel.recovery(summary);
        if (!state.reasons.length && !closed && !bindings.has(`${summary.workspaceId}/${summary.id}`)) {
          dormant.set(`${summary.workspaceId}/${summary.id}`, { ...summaryFor(summary),
            updated_at: state.updated_at, model: normalizeModelIdentity(state.model) });
        }
        return state.reasons;
      }),
    openSession: async summary => {
      try {
        const binding = await openBinding(summary.workspaceId, summary.id, undefined, { forRecovery: true });
        if (idleHibernateMs > 0 && !closed && !binding.closed && !binding.touchedByClient) {
          try {
            const overview = await captureOverview(binding);
            if (!binding.touchedByClient && isHibernatable(binding, overview)) await hibernateBinding(binding, overview);
          } catch { /* Keep worker alive if overview capture failed. */ }
        }
        return binding;
      } catch (cause) { workerRecovery.schedule(summary); throw cause; }
    }, isClosed: () => closed,
  }).then(result => {
    recoveryHealth.scanned = result.scanned;
    recoveryHealth.skipped = result.skipped;
    recoveryHealth.recovered = result.recovered;
    recoveryHealth.failures = [...new Map([...result.failures, ...recoveryHealth.failures]
      .filter(item => {
        const key = `${item.workspace_id}/${item.session_id}`;
        return (item.session_id === null || summaries.has(key)) && !bindings.has(key) && !dormant.has(key);
      })
      .map(item => [JSON.stringify([item.workspace_id, item.session_id]), item])).values()];
    recoveryHealth.state = closed ? "stopped" : (recoveryHealth.failures.length ? "degraded" : "ready");
  }, cause => {
    recoveryHealth.state = closed ? "stopped" : "degraded";
    recoveryHealth.failures = [...recoveryHealth.failures, { workspace_id: null, session_id: null,
      code: cause?.code || "session_recovery_failed", message: cause?.message || String(cause) }];
  });
  let hibernateTimer = null;
  if (idleHibernateMs > 0) {
    const interval = Math.min(30_000, Math.max(1_000, Math.floor(idleHibernateMs / 2)));
    hibernateTimer = setInterval(() => { void sweepIdleWorkers(); }, interval);
    hibernateTimer.unref();
  }
  return {
    workspaceCatalog, serverId,
    get socketPath() { return socketPath; },
    setHostSocket(path) { socketPath = path; },
    setEventHandler(handler) { eventHandler = handler; },
    setSubscriberCheck(fn) { hasActiveSubscribers = typeof fn === "function" ? fn : () => false; },
    modelGateMetrics: () => modelGate.metrics(),
    hibernateIdleWorkers: sweepIdleWorkers,
    async listSessions(workspaceId) {
      await recovery; await workspace(workspaceId);
      return [...summaries.values()].filter(item => item.workspaceId === workspaceId)
        .map(item => summaryFor(item, bindings.get(`${workspaceId}/${item.id}`)))
        .sort((a, b) => b.updated_at.localeCompare(a.updated_at));
    },
    async readSession(workspaceId, sessionId) {
      return querySession(workspaceId, sessionId, resultFor, async summary => {
        const { view, latest } = await readModel.view(summary);
        const lane = normalizeLane(view);
        lane.lastResult = submissionOutcome(latest);
        lane.faulted = latest?.status === "unanswered" && latest.reason === "faulted";
        const snapshot = { ...hostSnapshot(lane), online: false, hibernated: true };
        return { session: { ...summaryFor(summary), online: false, hibernated: true,
          updated_at: sessionActivityAt(summary.createdAt, lane), model: normalizeModelIdentity(lane.configuration.model) },
          snapshot, view: { ...view, failure: snapshot.runtime_error }, client: null };
      });
    },
    async createSession({ workspace_id: workspaceId, session_id: sessionId, model }) {
      const cwd = await workspace(workspaceId);
      const summary = await catalog.create({ workspaceId, sessionId, cwd });
      const key = `${workspaceId}/${summary.id}`;
      summaries.set(key, summary);
      try {
        return await resultFor(await openBinding(workspaceId, summary.id, model));
      } catch (cause) {
        summaries.delete(key);
        await catalog.remove(workspaceId, summary.id).catch(cleanupError => {
          process.stderr.write(`CoRAgent Harness: failed to roll back session ${key}: ${cleanupError?.message || cleanupError}\n`);
        });
        throw cause;
      }
    },
    async resumeSession({ workspace_id: workspaceId, session_id: sessionId, model }) {
      workerRecovery.forget(`${workspaceId}/${sessionId}`);
      const binding = await openBinding(workspaceId, sessionId);
      await applyModel(binding, model); return resultFor(binding);
    },
    async removeSession(workspaceId, sessionId) {
      const key = `${workspaceId}/${sessionId}`;
      if (removals.has(key)) return removals.get(key);
      workerRecovery.forget(key);
      const removing = (async () => {
        await workspace(workspaceId, { attach: true }); findSummary(workspaceId, sessionId);
        await pending.get(key)?.catch(() => {});
        while (hibernations.has(key)) await hibernations.get(key);
        while (readers.get(key)?.size) await Promise.allSettled([...readers.get(key)]);
        const binding = bindings.get(key);
        if (binding) { binding.closed = true; modelGate.releaseSession(key); await binding.worker.close(); bindings.delete(key); }
        while (readers.get(key)?.size) await Promise.allSettled([...readers.get(key)]);
        cachedOverviews.delete(key); dormant.delete(key);
        readModel.clear();
        await catalog.remove(workspaceId, sessionId); summaries.delete(key); workerRecovery.reset(key);
        clearRecoveryFailure({ workspaceId, id: sessionId });
        return { accepted: true, recoverable: false };
      })();
      removals.set(key, removing);
      try { return await removing; } finally { removals.delete(key); }
    },
    async sendInput(params) {
      const requestId = params.client_message_id;
      if (params.source === "job_manager") {
        const key = `${params.workspace_id}/${params.session_id}`;
        if (!bindings.has(key)) {
          const preflight = await querySession(params.workspace_id, params.session_id,
            () => ({ action: "wake" }), summary => readModel.wakePreflight(summary));
          if (preflight.action === "defer") {
            const detail = { code: preflight.code, message: preflight.message };
            const isWait = preflight.code === "task_waiting";
            return {
              accepted: isWait,
              pending: true,
              deferred: detail,
              ...(isWait ? {} : { error: detail }),
              client_message_id: requestId,
              state: "deferred",
            };
          }
        }
        if (maxActiveWorkers > 0 && !bindings.has(key) && bindings.size >= maxActiveWorkers) {
          await sweepIdleWorkers({ force: true, limit: 1, excludeKey: key });
          if (bindings.size >= maxActiveWorkers) {
            return {
              accepted: false,
              client_message_id: requestId,
              state: "rejected",
              error: { code: "busy", message: "Host active worker capacity reached; wake will retry" },
            };
          }
        }
        const binding = await openBinding(params.workspace_id, params.session_id, undefined, { touchActivity: false });
        const response = await serviceCall(binding, JOB_ADMISSION_SERVICE_ID, "admit", {
          requestId, eventIds: params.event_ids, mode: params.mode, token: producerToken });
        if (!response.accepted || response.skipped || response.deferred) return { ...response, client_message_id: requestId,
          state: response.deferred ? "deferred" : response.skipped ? "completed" : "rejected" };
        binding.activity++;
        binding.lastActivityAt = Date.now();
        return { ...await inputStatus(binding, requestId), pending: response.pending === true, consumed: response.consumed === true };
      }
      const binding = await openBinding(params.workspace_id, params.session_id);
      const whenBusy = { auto: "followUp", follow_up: "followUp", steer: "steer" }[params.mode || "auto"];
      if (!whenBusy) throw error("invalid_input", "Unsupported input mode");
      const response = await serviceCall(binding, INPUT_SERVICE, "submit", { requestId, content: params.text, whenBusy });
      if (response.error) return { client_message_id: requestId, state: "rejected", accepted: false, error: response.error };
      return inputStatus(binding, requestId);
    },
    async inputStatus(params) {
      return querySession(params.workspace_id, params.session_id,
        binding => inputStatus(binding, params.client_message_id),
        async summary => submissionReceipt(await readModel.submission(summary, params.client_message_id), params.client_message_id));
    },
    async monitor(method, params) {
      const online = async binding => {
        if (method === "monitor/overview") return captureOverview(binding);
        const response = await serviceCall(binding, MONITOR_SERVICE_ID, "handle", { method, params });
        if (response.error) throw fromRpcError(response.error);
        return response.result;
      };
      const result = MONITOR_MUTATIONS.includes(method)
        ? await online(await openBinding(params.workspace_id, params.session_id))
        : await querySession(params.workspace_id, params.session_id, online, summary => readModel.monitor(summary, method, params));
      return method === "monitor/health"
        ? { ...result, recovery: { ...structuredClone(recoveryHealth), scheduling: workerRecovery.metrics() },
          workers: { online: bindings.size, hibernated: [...summaries.keys()].filter(k => !bindings.has(k) && dormant.has(k)).length, total: summaries.size, max_active: maxActiveWorkers },
          model_gate: modelGate.metrics() }
        : result;
    },
    async overviewBatch({ workspaceIds, states, includeUsage = false, limit, cursor } = {}) {
      await recovery;
      const allWorkspaces = await workspaceCatalog.list();
      const filter = Array.isArray(workspaceIds) ? new Set(workspaceIds) : null;
      const selected = (filter ? allWorkspaces.filter(row => filter.has(row.workspace_id)) : [...allWorkspaces])
        .sort((a, b) => compareCodePoint(a.workspace_id, b.workspace_id));
      const stateFilter = Array.isArray(states) && states.length ? new Set(states) : null;
      const filterHash = fleetFilterHash(filter, stateFilter);
      const after = decodeFleetCursor(cursor, filterHash);
      const pageLimit = limit === undefined ? Infinity : limit;
      const matched = [];
      const readFailures = [];
      let lastKey;
      let hasMore = false;
      for (const row of selected) {
        const sessionItems = [...summaries.values()]
          .filter(item => item.workspaceId === row.workspace_id)
          .sort((a, b) => compareCodePoint(a.id, b.id));
        for (const item of sessionItems) {
          if (after && compareTuple(row.workspace_id, item.id, after[0], after[1]) <= 0) continue;
          if (!stateFilter && matched.length >= pageLimit) { hasMore = true; break; }
          const key = `${item.workspaceId}/${item.id}`;
          let overview = null, readError;
          try {
            overview = await querySession(item.workspaceId, item.id, captureOverview,
              summary => readModel.monitor(summary, "monitor/overview"));
          } catch (cause) {
            readError = { code: cause.code || "session_read_failed", message: cause.message };
          }
          if (!readError && !matchesFleetStateFilter(overview, stateFilter)) continue;
          if (matched.length + readFailures.length >= pageLimit) { hasMore = true; break; }
          lastKey = [row.workspace_id, item.id];
          if (stateFilter && readError) {
            readFailures.push({ workspace_id: row.workspace_id, session_id: item.id, error: readError });
            continue;
          }
          const binding = bindings.get(key);
          const online = Boolean(binding && !binding.closed && !binding.worker.isClosed());
          matched.push({
            workspace_id: row.workspace_id,
            label: row.label,
            item,
            readError,
            session: {
              session_id: item.id,
              online,
              hibernated: !online && dormant.has(key),
              is_streaming: online ? Boolean(binding.snapshot.operation) : false,
              overview,
              ...(readError ? { error: readError } : {}),
              updated_at: overview?.updated_at ?? cachedOverviews.get(key)?.updatedAt ?? new Date(item.createdAt).toISOString(),
            },
          });
        }
        if (hasMore) break;
      }
      if (includeUsage) {
        for (const row of matched) {
          if (row.readError) {
            row.session.usage = { schema_version: "coragent-usage/1", available: false,
              reason: isCorruptUsageError(row.readError) ? "usage_corrupt" : "usage_unavailable",
              totals: null, models: {} };
            continue;
          }
          try {
            row.session.usage = await querySession(row.item.workspaceId, row.item.id,
              binding => readModel.usage(binding.summary), summary => readModel.usage(summary));
          } catch (cause) {
            row.session.usage = { schema_version: "coragent-usage/1", available: false,
              reason: isCorruptUsageError(cause) ? "usage_corrupt" : "usage_unavailable",
              totals: null, models: {} };
          }
        }
      }
      const groupedMap = new Map();
      if (limit === undefined && cursor === undefined && !stateFilter) {
        for (const row of selected) groupedMap.set(row.workspace_id, { workspace_id: row.workspace_id, label: row.label, sessions: [] });
      }
      for (const row of matched) {
        let group = groupedMap.get(row.workspace_id);
        if (!group) {
          group = { workspace_id: row.workspace_id, label: row.label, sessions: [] };
          groupedMap.set(row.workspace_id, group);
        }
        group.sessions.push(row.session);
      }
      const grouped = [...groupedMap.values()];
      const usage = includeUsage ? aggregateFleetUsage(matched.map(row => row.session.usage)) : undefined;
      const hibernatedCount = [...summaries.keys()].filter(k => !bindings.has(k) && dormant.has(k)).length;
      return {
        schema_version: "coragent-monitor-batch/1",
        workspaces: grouped,
        ...(stateFilter ? { read_failures: readFailures } : {}),
        ...(includeUsage ? { usage } : {}),
        workers: { online: bindings.size, hibernated: hibernatedCount, total: summaries.size, max_active: maxActiveWorkers },
        model_gate: modelGate.metrics(),
        updated_at: new Date().toISOString(),
        next_cursor: hasMore && lastKey ? encodeFleetCursor(lastKey, filterHash) : null,
      };
    },
    async interrupt(params) { return serviceCall(await openBinding(params.workspace_id, params.session_id),
      SESSION_ADMISSION_SERVICE_ID, "interrupt", { turnId: params.turn_id }); },
    async models(params) {
      const binding = await openBinding(params.workspace_id, params.session_id);
      const result = await withBinding(binding, () => binding.worker.request("models/list"), { activity: false });
      return { ...result, selected: normalizeModelIdentity(result.selected) };
    },
    async selectModel(params) {
      await applyModel(await openBinding(params.workspace_id, params.session_id), params.model);
      return { accepted: true, model: params.model };
    },
    async query(params) {
      if (params.query === "research" && params.args !== undefined && (typeof params.args !== "string" || params.args.length > 16_384)) {
        throw error("invalid_query", "Research query arguments must be text");
      }
      if (["messages", "view", "research", "usage"].includes(params.query)) {
        return querySession(params.workspace_id, params.session_id, async binding => {
          if (params.query === "messages") return withBinding(binding, () => binding.worker.request("messages", params.args), { activity: false });
          if (params.query === "view") {
            if (params.args !== undefined) throw error("invalid_query", "View query does not accept arguments");
            return (await resultFor(binding)).view;
          }
          if (params.query === "usage") {
            if (params.args !== undefined) throw error("invalid_query", "Usage query does not accept arguments");
            return readModel.usage(binding.summary);
          }
          return serviceCall(binding, CLIENT_QUERIES_SERVICE_ID, "research", params.args ?? "");
        }, async summary => {
          if (params.query === "messages") return readModel.messages(summary, params.args);
          if (params.query === "view") {
            if (params.args !== undefined) throw error("invalid_query", "View query does not accept arguments");
            const { view, latest } = await readModel.view(summary);
            const lane = normalizeLane(view);
            lane.lastResult = submissionOutcome(latest);
            return { ...view, failure: lane.operation === null ? normalizeOperationFailure(lane.lastResult) : null };
          }
          if (params.query === "usage") {
            if (params.args !== undefined) throw error("invalid_query", "Usage query does not accept arguments");
            return readModel.usage(summary);
          }
          return readModel.research(summary, params.args ?? "");
        });
      }
      const binding = await openBinding(params.workspace_id, params.session_id);
      if (params.query === "compaction") {
        if (typeof params.args !== "string" || !/^[1-9]\d*$/u.test(params.args) || !Number.isSafeInteger(Number(params.args))) {
          throw error("invalid_query", "Compaction query requires a task ID");
        }
        return withBinding(binding, () => binding.worker.request("compaction/status", { task_id: params.args }), { activity: false });
      }
      if (params.query === "runtime") {
        if (params.args !== undefined) throw error("invalid_query", "Runtime query does not accept arguments");
        return withBinding(binding, () => binding.worker.request("runtime/status"), { activity: false });
      }
      if (params.query === "telemetry" || params.query === "systemPrompt" || params.query === "plugins") {
        if (params.args !== undefined) throw error("invalid_query", `${params.query} query does not accept arguments`);
        return serviceCall(binding, CLIENT_QUERIES_SERVICE_ID, params.query);
      }
      throw error("invalid_query", "Unsupported session query");
    },
    async compact(params) { const binding = await openBinding(params.workspace_id, params.session_id); return withBinding(binding, () => binding.worker.request("compact", { instructions: params.instructions })); },
    async configure(params) { const binding = await openBinding(params.workspace_id, params.session_id); return withBinding(binding, () => binding.worker.request("configure", { thinkingLevel: params.thinking_level })); },
    async reload(params) { const binding = await openBinding(params.workspace_id, params.session_id); return withBinding(binding, () => binding.worker.request("reload")); },
    async pause(params) { const binding = await openBinding(params.workspace_id, params.session_id); return withBinding(binding, () => binding.worker.request("abort")); },
    async retry(params) { const binding = await openBinding(params.workspace_id, params.session_id); return withBinding(binding, () => binding.worker.request("runtime/retry", { task_id: params.task_id })); },
    async close() {
      if (closePromise) return closePromise;
      closed = true;
      if (hibernateTimer) clearInterval(hibernateTimer);
      workerRecovery.stop();
      if (ownsModelGate) modelGate.close();
      closePromise = (async () => {
        for (const timer of timers) clearTimeout(timer);
        timers.clear();
        await recovery;
        await Promise.allSettled([...pending.values()]);
        await Promise.allSettled([...hibernations.values()]);
        await Promise.allSettled([...removals.values()]);
        await Promise.allSettled([...readers.values()].flatMap(active => [...active]));
        await Promise.allSettled([...bindings.values()].map(async binding => { binding.closed = true; await binding.worker.close(); }));
        bindings.clear();
        readModel.clear();
        if (!options.workspaceCatalog) await workspaceCatalog.close();
      })();
      return closePromise;
    },
  };
}

/** Inspect owned sessions with bounded concurrency; only durable work starts a Worker. */
export async function recoverSessionCatalog({ sessions, workspaceCatalog, readWork, openSession, isClosed }) {
  const result = { state: "recovering", scanned: 0, skipped: 0, recovered: 0, failures: [] };
  let workspaces;
  try {
    workspaces = new Set((await workspaceCatalog.list()).map(row => row.workspace_id));
  } catch (cause) {
    result.failures.push({ workspace_id: null, session_id: null,
      code: cause?.code || "workspace_catalog_unavailable", message: cause?.message || String(cause) });
    result.state = isClosed() ? "stopped" : "degraded";
    return result;
  }
  const selected = sessions.filter(summary => workspaces.has(summary.workspaceId));
  let next = 0;
  await Promise.all(Array.from({ length: Math.min(integerPolicy(process.env, "CORAGENT_WORKER_RECOVERY_CONCURRENCY", 4), selected.length) }, async () => {
    while (!isClosed() && next < selected.length) {
      const summary = selected[next++];
      try {
        result.scanned += 1;
        const reasons = await readWork(summary);
        if (isClosed()) break;
        if (!reasons.length) { result.skipped += 1; continue; }
        await openSession(summary);
        result.recovered += 1;
      } catch (cause) {
        result.failures.push({ workspace_id: summary.workspaceId, session_id: summary.id,
          code: cause.code || "session_recovery_failed", message: cause.message });
      }
    }
  }));
  result.state = isClosed() ? "stopped" : result.failures.length ? "degraded" : "ready";
  return result;
}

export function submissionReceipt(record, requestId) {
  if (!record) return { client_message_id: requestId, state: "not_found", accepted: false };
  const state = { queued: "queued", placed: "running", done: "completed", unanswered: "failed" }[record.status];
  if (!state || record.type !== "input") throw error("invalid_submission", "Pi returned an invalid input submission");
  return { client_message_id: requestId, operation_id: String(record.id), accepted: true, state,
    submission: record,
    ...(record.status === "queued" ? { entry_id: String(record.id) } : {}),
    ...(record.status === "unanswered" ? { error: { code: record.reason,
      message: typeof record.detail === "string" ? record.detail : record.reason } } : {}),
  };
}

function submissionOutcome(record) {
  if (!record || !["done", "unanswered"].includes(record.status)) return null;
  return { operationId: String(record.id), status: record.status === "done" ? "completed" : "failed",
    ...(record.status === "unanswered" ? { error: { code: record.reason,
      message: typeof record.detail === "string" ? record.detail : record.reason } } : {}),
  };
}

function hostSnapshot(value) {
  const raw = normalizeLane(value);
  const operation = raw.operation;
  const queues = raw.queues;
  const transcript = raw.transcript;
  const failure = operation === null ? normalizeOperationFailure(raw.lastResult) : null;
  return {
    messages: appendFailureMessage(transcript, failure),
    online: true,
    can_prompt: true,
    is_streaming: operation !== null,
    turn_id: operation ? operation.operationId : null,
    operation: operation === null ? null : {
      id: operation.id,
      kind: operation.kind,
      status: operation.status,
      started_at: null,
      retry: operation.retry,
      deferred: operation.deferred,
    },
    pending_messages: queues.length > 0,
    queues,
    streaming_message: operation ? operation.streamingMessage : null,
    running_tools: operation ? operation.runningTools : [],
    last_result: raw.lastResult,
    runtime_error: failure,
    faulted: raw.faulted,
    model: normalizeModelIdentity(raw.configuration.model),
  };
}

/** Project the pinned Pi ConversationView for Host presentation. */
function normalizeLane(value, previousView, previousLane) {
  const source = value || { entries: [], docs: {} };
  if (source.__coragentLane === true) return source;
  const docs = source.docs && typeof source.docs === "object" ? source.docs : {};
  const agent = docs["pi.agent"] && typeof docs["pi.agent"] === "object" ? docs["pi.agent"] : {};
  const live = docs["pi.live"] && typeof docs["pi.live"] === "object" ? docs["pi.live"] : {};
  const inbox = docs["pi.inbox"] && typeof docs["pi.inbox"] === "object" ? docs["pi.inbox"] : {};
  const run = live.run && typeof live.run === "object" ? live.run : null;
  const generation = live.generation && typeof live.generation === "object" ? live.generation : null;
  const inputs = Array.isArray(run?.inputs) ? run.inputs : [];
  const submissionId = inputs.length > 0 ? String(inputs[0]) : null;
  if (run && !submissionId) throw error("invalid_pi_view", "Pi run has no input submission identity");
  const operation = run ? {
    // `id` remains the Pi scheduler task identity for diagnostics. CoRAgent's
    // public operation/turn identity is the admitted submission ID returned
    // by input admission.
    id: String(run.taskId),
    taskId: String(run.taskId),
    operationId: submissionId,
    inputs: inputs.map(String),
    kind: "run",
    status: generation?.retry || generation?.deferred ? "suspended" : "running",
    retry: generation?.retry || null,
    deferred: generation?.deferred || null,
    streamingMessage: generation?.message || null,
    runningTools: Array.isArray(live.tools) ? live.tools.filter((tool) => tool?.status === "running") : [],
  } : null;
  const queues = Array.isArray(inbox.items) ? inbox.items.map((item) => ({
    id: String(item.id),
    mode: item.mode,
    message: item.content ?? item.entry ?? null,
  })) : [];
  if (!Array.isArray(source.entries) || !source.docs) throw error("invalid_pi_view", "Expected pinned Pi ConversationView");
  const transcript = source.entries === previousView?.entries && previousLane ? previousLane.transcript
    : source.entries.flatMap(entry => (entry.model || []).map(message => ({ ...message, entry_id: entry.id })));
  return {
    __coragentLane: true,
    operation,
    queues,
    transcript,
    lastResult: previousLane ? previousLane.lastResult : null,
    faulted: previousLane ? previousLane.faulted : null,
    configuration: { model: agent.model || null },
  };
}

function appendFailureMessage(transcript, failure) {
  if (!failure) return transcript;
  const messages = transcript.slice();
  const failedIndex = messages.findLastIndex(message => message?.role === "assistant" && message?.outputState === "failed");
  if (failedIndex >= 0) {
    const entry = messages[failedIndex];
    messages[failedIndex] = { ...entry, failure };
    return messages;
  }
  messages.push({
    role: "assistant",
    content: [],
    outputState: "failed",
    failure,
  });
  return messages;
}

export function normalizeOperationFailure(result) {
  if (!result || typeof result !== "object") return null;
  const source = result.error && typeof result.error === "object" ? result.error : result;
  if (result.status !== "failed" && !result.error) return null;
  const message = typeof source.message === "string" && source.message.trim()
    ? source.message.trim()
    : "Pi operation failed";
  const operationId = typeof result.operationId === "string"
    ? result.operationId
    : null;
  const statusCode = Number.isSafeInteger(source.statusCode)
    ? source.statusCode
    : Number.isSafeInteger(source.status)
      ? source.status
      : numericHttpStatus(message);
  return {
    code: typeof source.code === "string" && source.code.trim() ? source.code.trim().slice(0, 96) : "operation_failed",
    summary: failureSummary(source.code, statusCode),
    detail: message.slice(0, 4000),
    ...(statusCode === null ? {} : { statusCode }),
    retryable: source.retryable === true || result.retryable === true,
    ...(operationId ? { operationId } : {}),
  };
}

function numericHttpStatus(message) {
  const match = String(message).match(
    /^\s*([1-5][0-9]{2})(?:\s|:|$)|\bHTTP(?:\/\d(?:\.\d)?)?\s+([1-5][0-9]{2})\b|\bstatus(?:\s+code)?\s*[:=]\s*([1-5][0-9]{2})\b/i,
  );
  return match ? Number(match[1] ?? match[2] ?? match[3]) : null;
}

export function failureSummary(code, statusCode = null) {
  switch (code) {
    case "provider_error":
      return "模型服务拒绝了请求";
    case "provider_auth_failed":
      return "模型服务认证失败";
    case "provider_unavailable":
      return "模型服务暂时不可用";
    case "provider_rate_limited":
      return "模型服务限制了请求频率";
    case "auth_unavailable":
      return "模型服务认证不可用";
    case "server_error":
    case "upstream_server_error":
      return "模型服务发生服务器错误";
    default:
      if (statusCode !== null && statusCode >= 500 && statusCode < 600) return "模型服务暂时不可用";
      return "程序未能完成本次回复";
  }
}

function normalizeModelIdentity(value) {
  if (!value || typeof value !== "object" || typeof value.provider !== "string") return null;
  const id = value.modelId;
  return typeof id === "string" ? { provider: value.provider, id } : null;
}

function absolute(value, label) {
  if (typeof value !== "string" || !value.startsWith("/")) throw new TypeError(`${label} must be absolute`);
  return resolve(value);
}

async function internalProducerToken(stateRoot) {
  await mkdir(stateRoot, { recursive: true, mode: 0o700 });
  const path = join(stateRoot, "internal-producer.key");
  const temporary = join(stateRoot, `.internal-producer.${process.pid}.${randomBytes(8).toString("hex")}.tmp`);
  let handle;
  try {
    handle = await open(temporary, "wx", 0o600);
    const token = randomBytes(32).toString("hex");
    await handle.writeFile(token); await handle.sync();
    await handle.close(); handle = undefined;
    await link(temporary, path);
    return token;
  } catch (cause) {
    if (cause.code !== "EEXIST") throw cause;
    const info = await lstat(path);
    if (!info.isFile() || info.isSymbolicLink() || (info.mode & 0o077)) throw error("invalid_producer_identity", "Internal producer identity must be a private regular file");
    const existing = await open(path, "r");
    try {
      const token = await existing.readFile("utf8");
      if (!/^[a-f0-9]{64}$/u.test(token)) throw error("invalid_producer_identity", "Invalid internal producer identity");
      return token;
    } finally { await existing.close(); }
  } finally {
    await handle?.close().catch(() => {});
    await unlink(temporary).catch(() => {});
  }
}

function error(code, message, retryable = false, cause) {
  const value = new Error(message, cause ? { cause } : undefined);
  value.code = code;
  value.retryable = retryable;
  return value;
}

function compareCodePoint(a, b) {
  return a < b ? -1 : a > b ? 1 : 0;
}

function compareTuple(wsA, sidA, wsB, sidB) {
  return compareCodePoint(wsA, wsB) || compareCodePoint(sidA, sidB);
}

function fleetFilterHash(workspaceFilter, stateFilter) {
  return createHash("sha256").update(JSON.stringify({
    workspace_ids: workspaceFilter ? [...workspaceFilter].sort(compareCodePoint) : null,
    states: stateFilter ? [...stateFilter].sort(compareCodePoint) : null,
  })).digest("hex").slice(0, 16);
}

function matchesFleetStateFilter(overview, stateFilter) {
  if (!stateFilter) return true;
  if (!overview) return false;
  if (!overview.task) return stateFilter.has("none");
  if (stateFilter.has(overview.task.state)) return true;
  if (stateFilter.has("attention_required")
    && (overview.continuation?.state === "attention_required" || overview.task.execution_recovery?.state === "attention_required")) {
    return true;
  }
  return false;
}

function isCorruptUsageError(cause) {
  return cause instanceof SyntaxError
    || cause?.code === "ERR_SQLITE_ERROR"
    || cause?.code === "session_document_unsupported"
    || cause?.code === "invalid_session_storage";
}

function encodeFleetCursor(after, filter) {
  return Buffer.from(JSON.stringify({ schema: "coragent-fleet-cursor/2", after, filter }), "utf8").toString("base64url");
}

function decodeFleetCursor(cursor, expectedFilter) {
  if (cursor === undefined) return null;
  try {
    const value = JSON.parse(Buffer.from(cursor, "base64url").toString("utf8"));
    if (value?.schema !== "coragent-fleet-cursor/2"
      || !Array.isArray(value.after) || value.after.length !== 2
      || typeof value.after[0] !== "string" || typeof value.after[1] !== "string"
      || value.filter !== expectedFilter) {
      throw new Error();
    }
    return value.after;
  } catch {
    throw error("invalid_cursor", "Fleet cursor is invalid or expired");
  }
}

function aggregateFleetUsage(rows) {
  const fields = ["input", "output", "cacheRead", "cacheWrite", "reasoning", "totalTokens"];
  if (!rows.length) {
    return { schema_version: "coragent-usage/1", available: true,
      totals: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0, reasoning: null, totalTokens: 0 } };
  }
  const unavailable = rows.filter(value => !value?.available).length;
  const totals = Object.fromEntries(fields.map(field => {
    const values = rows.map(value => value?.totals?.[field]);
    return [field, values.length && values.every(value => Number.isFinite(value))
      ? values.reduce((sum, value) => sum + value, 0) : null];
  }));
  return { schema_version: "coragent-usage/1", available: unavailable === 0,
    ...(unavailable ? { unavailable_sessions: unavailable } : {}), totals };
}
