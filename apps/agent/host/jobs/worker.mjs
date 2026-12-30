import { jobPolicy } from "../../platform/runtime-policy.mjs";
import { create_jsonl_subprocess_transport } from "../../bridge/transport.mjs";
import { lstat, mkdir, readdir, readFile, realpath, rename, writeFile } from "node:fs/promises";
import { join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { validate_workspace_manifest } from "../workspace.mjs";
import { createObservationScheduler, firstSessionBatches, interleaveWorkspaces, mapConcurrent } from "./scheduling.mjs";


const python = process.env.CORAGENT_PYTHON || "python3";
const DEFAULT_TICK_IDLE_MS = 60_000;


// Job Manager only wakes the owning Agent; external delivery decisions belong to installed delivery plugins.
export async function deliverJobEvent({ workspace, deliveries, runJson, sendWake, onDelivered }) {
  const errors = [];
  const requestId = deliveries[0].request_id;
  let claim;
  let result = {};
  try {
    claim = await runJson("claim", workspace, { request_id: requestId, channel: "wake" });
    if (!claim.claimed) return errors;
    const hostWorkspaceId = await jobHostWorkspaceId(workspace, claim.events[0]);
    if (claim.events.some(event => event.workspace_id !== hostWorkspaceId)) {
      throw new Error("monitor event belongs to another workspace");
    }
    if (!claim.session_id) throw new Error("monitor has no owning session; wake remains pending");
    // Admission and retries use the immutable batch identity from the claim.
    const response = await sendWake({ workspace_id: hostWorkspaceId, session_id: claim.session_id,
      request_id: claim.request_id, client_message_id: claim.request_id, source: "job_manager", mode: "next_run",
      event_ids: claim.batch_event_ids });
    if (response?.state === "uncertain") throw new Error("Host returned an uncertain monitor wake");
    if (response?.error?.code === "busy" || response?.pending === true) return errors;
    if (response?.accepted !== true) {
      throw new Error(response?.error?.message || "Host rejected monitor wake");
    }
    // Admission alone does not prove consumption. An obsolete event can also
    // be acknowledged when the trusted admission service explicitly skips it.
    if (response.consumed !== true && response.skipped !== true) {
      throw new Error("Host returned an uncertain monitor wake");
    }
    result = { delivered: true };
  } catch (error) {
    errors.push(`wake: ${errorMessage(error)}`);
    result = { error: errorMessage(error) };
  } finally {
    if (claim?.claimed) {
      await runJson("complete", workspace, {
        request_id: requestId,
        channel: "wake",
        claim_token: claim.claim_token,
        ...result,
      });
      if (result.delivered) onDelivered?.();
    }
  }
  return errors;
}

export async function jobHostWorkspaceId(workspace, event) {
  // The canonical manifest identity is the same value used by the compute
  // plane and Host routes. The physical directory name is not an identity.
  const root = resolve(workspace);
  const manifestPath = join(root, "workspace_manifest.json");
  const [directory, identityStat] = await Promise.all([lstat(root), lstat(manifestPath).catch(() => null)]);
  if (!directory.isDirectory() || directory.isSymbolicLink() || await realpath(root) !== root
    || !identityStat?.isFile() || identityStat.isSymbolicLink()) throw new Error("monitor workspace must be a physical initialized directory");
  const identity = JSON.parse(await readFile(manifestPath, "utf8"));
  try {
    validate_workspace_manifest(identity, root);
  } catch (error) {
    throw new Error("monitor workspace identity is invalid", { cause: error });
  }
  if (identity.workspace_mode !== "research" || identity.state !== "ready") {
    throw new Error("monitor workspace identity is invalid");
  }
  if (event.workspace_id !== identity.workspace_id) throw new Error("monitor event belongs to another workspace");
  return identity.workspace_id;
}

export async function workspaceHasMonitors(workspace) {
  try {
    const entries = await readdir(join(workspace, "operations", "monitors"), { withFileTypes: true });
    return entries.some(entry => entry.isDirectory() || entry.isSymbolicLink());
  } catch (error) {
    if (error?.code === "ENOENT" || error?.code === "ENOTDIR") return false;
    return true;
  }
}

/**
 * Dual-channel persistent Python bridge for the Job Worker:
 * - One persistent Control worker handles workspace_catalog and fast local outbox commands.
 * - One lazy-spawned, idle-evicted Tick worker handles external job observations concurrently.
 */
export function createJobManagerBridge({
  workspaceRoot,
  python: pythonCommand = python,
  policy = jobPolicy(),
  idleTickMs = DEFAULT_TICK_IDLE_MS,
  listCacheMs = 0,
  transportFactory = create_jsonl_subprocess_transport,
  now = Date.now,
} = {}) {
  let closed = false;
  let controlTransport;
  let tickTransport;
  let inFlightTicks = 0;
  let tickIdleTimer;
  let listCache;
  let inFlightList;
  let closePromise;

  const baseEnv = () => ({ ...process.env, PYTHONNOUSERSITE: "1" });
  const clearIdleTimer = () => {
    if (!tickIdleTimer) return;
    clearTimeout(tickIdleTimer);
    tickIdleTimer = undefined;
  };
  const recycle = (which) => {
    const target = which === "tick" ? tickTransport : controlTransport;
    if (!target) return;
    if (which === "tick") { clearIdleTimer(); tickTransport = undefined; }
    else controlTransport = undefined;
    void target.close().catch(() => {});
  };
  const scheduleTickIdleClose = () => {
    clearIdleTimer();
    if (closed || inFlightTicks > 0 || !tickTransport || idleTickMs <= 0) return;
    tickIdleTimer = setTimeout(() => {
      tickIdleTimer = undefined;
      if (inFlightTicks === 0 && tickTransport) recycle("tick");
    }, idleTickMs);
    tickIdleTimer.unref?.();
  };
  const getControl = () => {
    if (closed) throw new Error("Job Manager bridge is closed");
    if (!controlTransport || controlTransport.isClosed()) {
      controlTransport = transportFactory({
        command: pythonCommand,
        env: baseEnv(),
        timeout_ms: 10_000,
      });
    }
    return controlTransport;
  };
  const getTick = () => {
    if (closed) throw new Error("Job Manager bridge is closed");
    clearIdleTimer();
    if (!tickTransport || tickTransport.isClosed()) {
      const workers = Math.min(32, Math.max(4, policy.concurrency));
      tickTransport = transportFactory({
        command: pythonCommand,
        env: { ...baseEnv(), CORAGENT_BRIDGE_WORKERS: String(workers) },
        timeout_ms: null,
      });
    }
    return tickTransport;
  };

  async function requestControl(method, payload) {
    const transport = getControl();
    try {
      return await transport.request(method, payload);
    } catch (error) {
      if (controlTransport === transport && (transport.isClosed() || error?.code === "kernel_request_timeout")) {
        recycle("control");
      }
      throw error;
    }
  }

  async function listWorkspaces() {
    if (closed) throw new Error("Job Manager bridge is closed");
    if (listCache && listCacheMs > 0 && now() - listCache.at < listCacheMs) return listCache.workspaces;
    if (inFlightList) return inFlightList;
    const pending = (async () => {
      const result = await requestControl("workspace_catalog", { workspace_root: workspaceRoot, operation: "list" });
      if (!Array.isArray(result?.workspaces)) throw new Error("invalid workspace catalog response");
      if (listCacheMs > 0) listCache = { at: now(), workspaces: result.workspaces };
      return result.workspaces;
    })();
    inFlightList = pending;
    try { return await pending; }
    finally { if (inFlightList === pending) inFlightList = undefined; }
  }

  async function runJson(command, workspace, args = {}, commandSignal) {
    if (commandSignal?.aborted) throw commandSignal.reason ?? new Error("aborted");
    if (closed) throw new Error("Job Manager bridge is closed");
    const payload = { workspace_root: workspace, action: command, args };
    let value;
    if (command !== "tick" && command !== "tick_batch") {
      value = await requestControl("job_manager", payload);
    } else {
      const transport = getTick();
      inFlightTicks += 1;
      let hardTimer;
      try {
        const seconds = args.timeout_seconds ?? 0;
        const operation = transport.request("job_manager", payload);
        if (seconds > 0) operation.catch(() => {});
        value = seconds > 0
          ? await Promise.race([
            operation,
            new Promise((_, reject) => {
              hardTimer = setTimeout(() => {
                const error = new Error(`tick worker exceeded hard timeout (${seconds}s)`);
                error.code = "tick_hard_timeout";
                reject(error);
              }, (seconds + 10) * 1000);
              hardTimer.unref?.();
            }),
          ])
          : await operation;
      } catch (error) {
        if (tickTransport === transport && (transport.isClosed() || error?.code === "tick_hard_timeout")) {
          recycle("tick");
        }
        throw error;
      } finally {
        if (hardTimer) clearTimeout(hardTimer);
        inFlightTicks -= 1;
        scheduleTickIdleClose();
      }
    }
    if (!value || typeof value !== "object" || Array.isArray(value)) throw new Error(`invalid monitor JSON for ${command}`);
    return value;
  }

  async function close() {
    if (closePromise) return closePromise;
    closed = true;
    clearIdleTimer();
    const targets = [controlTransport, tickTransport].filter(Boolean);
    controlTransport = undefined;
    tickTransport = undefined;
    closePromise = Promise.allSettled(targets.map(target => target.close())).then(() => {});
    return closePromise;
  }

  return {
    listWorkspaces,
    runJson,
    close,
    hasControlWorker: () => Boolean(controlTransport && !controlTransport.isClosed()),
    hasTickWorker: () => Boolean(tickTransport && !tickTransport.isClosed()),
  };
}

export async function runJobWorker(options, signal) {
  const { connectHost } = await import("../../transport/host-client.mjs");
  const token = process.env.CORAGENT_INTERNAL_JOB_TOKEN;
  delete process.env.CORAGENT_INTERNAL_JOB_TOKEN;
  if (!token) throw new Error("Job Manager must be started by the installation Host");
  let connection;
  const policy = options.policy ?? jobPolicy();
  const listCacheMs = options.once ? 0 : Math.max(250, Math.floor(options.intervalMs / 2));
  const bridge = createJobManagerBridge({
    workspaceRoot: options.workspaceRoot,
    python,
    policy,
    listCacheMs,
  });
  const sendWake = async (params) => {
    const pending = connection ??= connectHost({ socketPath: options.hostSocket });
    try {
      const client = await pending;
      if (signal.aborted) { client.close(); throw signal.reason; }
      return await client.request("internal/job-event", { ...params, token });
    } catch (error) {
      if (connection === pending) connection = undefined;
      void pending.then(client => client.close(), () => {});
      throw error;
    }
  };
  const closeConnection = () => { void connection?.then(client => client.close(), () => {}); };
  const onAbort = () => { closeConnection(); void bridge.close(); };
  signal.addEventListener("abort", onAbort, { once: true });
  try {
    await runJobWorkerLoops({ ...options, policy }, signal, {
      listWorkspaces: () => bridge.listWorkspaces(),
      runJson: (command, workspace, args, commandSignal = signal) => bridge.runJson(command, workspace, args, commandSignal),
      hasMonitors: workspaceHasMonitors,
      sendWake,
      publishHealth: value => writeHealth(options.stateRoot, value),
    });
  } finally {
    signal.removeEventListener("abort", onAbort);
    closeConnection();
    await bridge.close();
  }
}

/** Observation and delivery share durable records, but never await each other's work. */
export async function runJobWorkerLoops(options, signal, { listWorkspaces, runJson, sendWake, publishHealth, hasMonitors = () => true, now = Date.now }) {
  const policy = options.policy ?? jobPolicy();
  const controller = new AbortController();
  signal = AbortSignal.any([signal, controller.signal]);
  const executeJson = runJson;
  runJson = (command, workspace, args = {}) => executeJson(command, workspace, args, signal);
  const health = { pid: process.pid, poll_interval_ms: options.intervalMs, adaptive_polling: Boolean(options.adaptive),
    last_successful_poll: null, last_successful_observation: null, last_successful_delivery: null,
    last_observation_error: null, last_delivery_error: null, last_error: null };
  const observationErrors = new Map();
  const deliveryErrors = new Map();
  const deliveryBackoff = new Map();
  let observationKeys = new Set();
  const observedSincePoll = new Set();
  // Only share routes after the remote handler explicitly advertises status_many.
  const batchEndpoints = new Set();
  let healthWrite = Promise.resolve();
  const recordErrors = (records, workspace, key, errors) => {
    const identity = JSON.stringify([workspace, key]);
    if (errors.length) records.set(identity, { workspace, key, message: errors.join("; ") });
    else records.delete(identity);
  };
  const messages = records => [...records.values()].map(row => row.message);
  const publish = () => {
    health.last_observation_error = messages(observationErrors).join("; ") || null;
    health.last_delivery_error = messages(deliveryErrors).join("; ") || null;
    health.last_error = [health.last_observation_error, health.last_delivery_error].filter(Boolean).join("; ") || null;
    const snapshot = { ...health, policy,
      scheduling: { ...scheduler.metrics(), delivery_backoff_batches: deliveryBackoff.size },
      updated_at: new Date().toISOString() };
    // Both loops publish to one file; serialize its atomic rename.
    healthWrite = healthWrite.catch(() => {}).then(() => publishHealth(snapshot));
    return healthWrite;
  };
  const scheduler = createObservationScheduler({ signal, intervalMs: options.once ? Infinity : options.intervalMs,
    adaptive: options.adaptive, now,
    concurrency: policy.concurrency, endpointConcurrency: policy.endpointConcurrency,
    batchSize: policy.batchSize, backoffMaxMs: policy.backoffMaxMs,
    canShareEndpoint: endpoint => batchEndpoints.has(endpoint),
    observeBatch(items) {
      const first = items[0];
      const timeout_seconds = policy.observationTimeoutSeconds;
      if (items.length === 1 || (!batchEndpoints.has(first.endpoint)
          && items.every(item => item.workspace === first.workspace))) {
        return runJson("tick", first.workspace, { monitor_ids: items.map(item => item.monitor_id), timeout_seconds });
      }
      return runJson("tick_batch", first.workspace, {
        endpoint: first.endpoint, timeout_seconds,
        items: items.map(({ workspace, monitor_id }) => ({ workspace, monitor_id })),
      });
    },
    onResult(item, result, error) {
      if (signal.aborted) return;
      const response = result?.items
        ? result.items.find(row => row.workspace === item.workspace && row.monitor_id === item.monitor_id)
        : result;
      const monitor = response?.monitors?.find(row => row.monitor_id === item.monitor_id);
      const errors = error ? [monitorCommandError(error)] : !response ? ["missing observation response"] : [
        ...(response.registration_errors || []), ...(monitor?.error ? [monitor.error] : [])];
      const key = JSON.stringify([item.workspace, item.monitor_id]);
      if (!observationKeys.has(key)) return;
      // Local settlements, cached results and transport errors have no live capability evidence.
      if (item.endpoint && monitor && !errors.length) {
        if (monitor.status_many === true) batchEndpoints.add(item.endpoint);
        else if (monitor.status_many === false) batchEndpoints.delete(item.endpoint);
      }
      recordErrors(observationErrors, item.workspace, `monitor:${item.monitor_id}`, errors);
      if (!errors.length) {
        health.last_successful_observation = new Date().toISOString();
        observedSincePoll.add(key);
      } else observedSincePoll.delete(key);
      if (!observationErrors.size && [...observationKeys].every(identity => observedSincePoll.has(identity))) {
        health.last_successful_poll = health.last_successful_observation;
        observedSincePoll.clear();
      }
      return errors.length ? false : monitor;
    },
  });
  const observeLoop = async () => {
    const inventory = new Map();
    do {
      try {
        const workspaces = await listWorkspaces();
        const roots = new Set(workspaces.map(row => row.source_root));
        for (const root of inventory.keys()) if (!roots.has(root)) inventory.delete(root);
        for (const [key, row] of observationErrors) if (row.workspace && !roots.has(row.workspace)) observationErrors.delete(key);
        recordErrors(observationErrors, null, "catalog", []);
        await mapConcurrent(workspaces, policy.inventoryConcurrency, async ({ source_root: workspace }) => {
          if (signal.aborted) return;
          try {
            if (!await hasMonitors(workspace)) {
              inventory.delete(workspace);
              for (const [key, row] of observationErrors) {
                if (row.workspace === workspace && (row.key === "inventory" || row.key.startsWith("monitor:"))) {
                  observationErrors.delete(key);
                }
              }
              return;
            }
            const result = await runJson("observations", workspace);
            inventory.set(workspace, result.observations.map(row => ({ ...row, workspace })));
            const monitors = new Set(result.observations.map(row => `monitor:${row.monitor_id}`));
            for (const [key, row] of observationErrors) {
              if (row.workspace === workspace && row.key.startsWith("monitor:") && !monitors.has(row.key)) observationErrors.delete(key);
            }
            recordErrors(observationErrors, workspace, "inventory", result.registration_errors || []);
          } catch (error) { recordErrors(observationErrors, workspace, "inventory", [monitorCommandError(error)]); }
        });
        const observations = [...inventory.values()].flat();
        const activeEndpoints = new Set(observations.map(row => row.endpoint));
        for (const endpoint of batchEndpoints) if (!activeEndpoints.has(endpoint)) batchEndpoints.delete(endpoint);
        observationKeys = new Set(observations.map(row => JSON.stringify([row.workspace, row.monitor_id])));
        for (const key of observedSincePoll) if (!observationKeys.has(key)) observedSincePoll.delete(key);
        scheduler.update(observations);
        if (!observationKeys.size && !observationErrors.size) health.last_successful_poll = new Date().toISOString();
        if (options.once) await scheduler.drain();
      } catch (error) { recordErrors(observationErrors, null, "catalog", [monitorCommandError(error)]); }
      if (!signal.aborted) await publish();
      if (options.once || signal.aborted) break;
      await delay(options.intervalMs, signal);
    } while (!signal.aborted);
  };
  const deliverOnce = async () => {
      try {
        const workspaces = await listWorkspaces();
        const roots = new Set(workspaces.map(row => row.source_root));
        for (const [key, row] of deliveryErrors) if (row.workspace && !roots.has(row.workspace)) deliveryErrors.delete(key);
        recordErrors(deliveryErrors, null, "catalog", []);
        const batches = (await mapConcurrent(workspaces, policy.inventoryConcurrency, async ({ source_root: workspace }) => {
          if (signal.aborted) return [];
          try {
            if (!await hasMonitors(workspace)) {
              for (const [key, row] of deliveryErrors) {
                if (row.workspace === workspace && (row.key === "pending" || row.key.startsWith("session:"))) {
                  deliveryErrors.delete(key);
                }
              }
              return [];
            }
            const pending = await runJson("pending", workspace);
            recordErrors(deliveryErrors, workspace, "pending", []);
            const batches = firstSessionBatches(pending.deliveries || []);
            const sessions = new Set(batches.map(rows => `session:${rows[0].session_id}`));
            for (const [key, row] of deliveryErrors) {
              if (row.workspace === workspace && row.key.startsWith("session:") && !sessions.has(row.key)) deliveryErrors.delete(key);
            }
            return batches.map(deliveries => ({ workspace, deliveries }));
          } catch (error) {
            recordErrors(deliveryErrors, workspace, "pending", [monitorCommandError(error)]);
            return [];
          }
        })).flat();
        const activeBatchKeys = new Set(batches.map(({ workspace, deliveries }) => JSON.stringify([workspace, deliveries[0].request_id])));
        for (const key of deliveryBackoff.keys()) if (!activeBatchKeys.has(key)) deliveryBackoff.delete(key);
        const currentTime = now();
        const dueBatches = options.once ? batches : batches.filter(({ workspace, deliveries }) => {
          const entry = deliveryBackoff.get(JSON.stringify([workspace, deliveries[0].request_id]));
          return !entry || entry.due <= currentTime;
        });
        await mapConcurrent(interleaveWorkspaces(dueBatches), policy.deliveryConcurrency, async ({ workspace, deliveries }) => {
          if (signal.aborted) return;
          const batchKey = JSON.stringify([workspace, deliveries[0].request_id]);
          let errors;
          let delivered = false;
          try {
            errors = await deliverJobEvent({ workspace, deliveries, runJson, sendWake,
              onDelivered() { delivered = true; health.last_successful_delivery = new Date().toISOString(); } });
          }
          catch (error) { errors = [monitorCommandError(error)]; }
          if (delivered || !errors.length) {
            deliveryBackoff.delete(batchKey);
          } else if (!options.once) {
            const failures = (deliveryBackoff.get(batchKey)?.failures ?? 0) + 1;
            const waitMs = Math.min(policy.backoffMaxMs, Math.max(options.intervalMs, options.intervalMs * 2 ** Math.min(failures, 10)));
            deliveryBackoff.set(batchKey, { failures, due: now() + waitMs });
          }
          recordErrors(deliveryErrors, workspace, `session:${deliveries[0].session_id}`, errors);
        });
      } catch (error) { recordErrors(deliveryErrors, null, "catalog", [monitorCommandError(error)]); }
      if (!signal.aborted) await publish();
  };
  const deliveryLoop = async () => {
    do {
      await deliverOnce();
      if (options.once || signal.aborted) break;
      await delay(options.intervalMs, signal);
    } while (!signal.aborted);
  };
  const loops = [observeLoop(), deliveryLoop()].map(operation => operation.catch(error => { controller.abort(error); throw error; }));
  try {
    const results = await Promise.allSettled(loops);
    const failure = results.find(result => result.status === "rejected");
    if (failure) throw failure.reason;
    // Include events emitted after the concurrent delivery pass began.
    if (options.once && !signal.aborted) await deliverOnce();
  }
  finally { scheduler.stop(); await scheduler.drain(); await healthWrite; }
}

async function writeHealth(stateRoot, value) {
  if (!stateRoot) return;
  await mkdir(stateRoot, { recursive: true, mode: 0o700 });
  const temporary = join(stateRoot, `job-manager-health.${process.pid}.tmp`);
  await writeFile(temporary, `${JSON.stringify(value)}\n`, { mode: 0o600 });
  await rename(temporary, join(stateRoot, "job-manager-health.json"));
}

export function parseJobWorkerArguments(arguments_, env = process.env) {
  const values = { intervalMs: Number(env.CORAGENT_JOB_POLL_INTERVAL_MS || "5000"), once: false,
    adaptive: !env.CORAGENT_JOB_POLL_INTERVAL_MS };
  const properties = { "workspace-root": "workspaceRoot", "host-socket": "hostSocket", "state-root": "stateRoot",
    "interval-ms": "intervalMs" };
  for (let index = 0; index < arguments_.length; index += 1) {
    const argument = arguments_[index];
    if (argument === "--once") { values.once = true; continue; }
    const match = /^--([^=]+)(?:=(.*))?$/u.exec(argument);
    const property = match && properties[match[1]];
    if (!property) throw new Error(`unknown monitor option: ${argument}`);
    const value = match[2] ?? arguments_[++index];
    if (!value || value.startsWith("--")) throw new Error(`${argument} requires one value`);
    if (property === "intervalMs") values.adaptive = false;
    values[property] = property === "intervalMs" ? Number(value) : value;
  }
  if (!values.workspaceRoot || !values.hostSocket) throw new Error("monitor requires --workspace-root and --host-socket");
  if (!Number.isInteger(values.intervalMs) || values.intervalMs < 250 || values.intervalMs > 86_400_000) throw new Error("monitor interval must be between 250 and 86400000 milliseconds");
  return values;
}
function delay(milliseconds, signal) {
  if (signal.aborted) return Promise.resolve();
  return new Promise((resolvePromise) => {
    const finish = () => { clearTimeout(timer); signal.removeEventListener("abort", finish); resolvePromise(); };
    const timer = setTimeout(finish, milliseconds);
    signal.addEventListener("abort", finish, { once: true });
  });
}
function monitorCommandError(error) {
  return errorMessage(error);
}
function errorMessage(error) { return error instanceof Error ? error.message : String(error); }
if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const controller = new AbortController();
  for (const signal of ["SIGINT", "SIGTERM", "SIGHUP"]) process.once(signal, () => controller.abort());
  try { await runJobWorker(parseJobWorkerArguments(process.argv.slice(2)), controller.signal); }
  catch (error) { if (!controller.signal.aborted) { process.stderr.write(`CoRAgent Job Manager stopped: ${errorMessage(error)}\n`); process.exitCode = 1; } }
}
