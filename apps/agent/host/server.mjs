#!/usr/bin/env node
import { createHostFiles, FILE_METHODS } from "./files.mjs";
import { hostIdentity } from "../platform/environment.mjs";
import { createJobEvents } from "./jobs/events.mjs";
import { createHostSessions } from "./sessions.mjs";
import { createRequestStore } from "./requests.mjs";
import { MONITOR_METHODS, MONITOR_SUBSCRIPTION_METHODS } from "../contracts/monitor.mjs";
import { createHostMonitor } from "./monitor/api.mjs";
import { createServer, createConnection } from "node:net";
import { chmod, lstat, mkdir, realpath, unlink } from "node:fs/promises";
import { randomUUID } from "node:crypto";
import { basename, dirname, join, resolve } from "node:path";
import { createRpcPeer, HOST_PROTOCOL, protocolError } from "../transport/host-client.mjs";
import { createWorkspaceCatalog, createHostWorkspaces } from "./workspaces.mjs";

import { packageRoot as PACKAGE_ROOT } from "../platform/resources.mjs";
const BASE_CAPABILITIES = ["workspace/list", "workspace/create", "workspace/attach", "session/list", "session/read", "session/create", "session/resume", "session/attach", "session/detach", "session/remove", "session/query", "session/compact", "session/configure", "session/reload", "session/pause", "session/retry", "input/send", "input/status", "turn/interrupt", "models/list", "model/select"];

/** Owns routing and durable acceptance records for the Native Pi Harness. */
export async function startCoRAgentHost(options) {
  const {
    socketPath,
    workspaceRoot,
    stateRoot,
    sessionBackend,
    serverId = "local",
    python = process.env.CORAGENT_PYTHON || "python3",
    packageRoot = PACKAGE_ROOT,
    releaseId = deriveReleaseId(packageRoot),
    monitorPollMs = 2_000,
    jobToken,
  } = options;
  if (!sessionBackend) throw protocolError("native_backend_required", "CoRAgent Host requires the Native Pi Harness backend");
  sessionBackend.setHostSocket(socketPath);
  for (const [name, value] of Object.entries({ socketPath, workspaceRoot, stateRoot })) {
    if (typeof value !== "string" || !value.startsWith("/")) throw new TypeError(`${name} must be absolute`);
  }
  await ensurePrivateDirectory(stateRoot);
  await ensurePrivateDirectory(dirname(socketPath));
  await mkdir(workspaceRoot, { recursive: true, mode: 0o700 });
  if ((await lstat(workspaceRoot)).isSymbolicLink()) throw protocolError("invalid_workspace_root", "Workspace container must not be a symlink");
  const physicalRoot = await realpath(workspaceRoot);
  const epoch = randomUUID();
  const capabilities = [...BASE_CAPABILITIES, ...MONITOR_METHODS, ...MONITOR_SUBSCRIPTION_METHODS, ...FILE_METHODS];
  const clients = new Set();
  for (const marker of [
    join(physicalRoot, "workspace_manifest.json"),
    join(physicalRoot, "research_map", "context.json"),
    join(physicalRoot, "lifecycle", "liveness.json"),
  ]) {
    try {
      const info = await lstat(marker);
      if (info.isFile() && !info.isSymbolicLink()) {
        throw protocolError("invalid_workspace_root", "Workspace container is already a workspace");
      }
    } catch (error) {
      if (error?.code !== "ENOENT") throw error;
    }
  }
  let closed = false;
  let monitorSequence = 0;

  const workspaceCatalog = options.workspaceCatalog || sessionBackend.workspaceCatalog || createWorkspaceCatalog(physicalRoot, { python });
  const ownsCatalog = !options.workspaceCatalog && !sessionBackend.workspaceCatalog;
  const workspaces = createHostWorkspaces(workspaceCatalog);
  const { workspace, listWorkspaces } = workspaces;

  const deduplicate = createRequestStore(stateRoot);

  const files = createHostFiles({ workspace, python });
  const runMonitor = createHostMonitor({ sessionBackend, workspace, stateRoot });

  const sessions = createHostSessions({ sessionBackend, workspace, deduplicate, clients, epoch, jobToken });
  sessionBackend.setSubscriberCheck?.(sessions.hasActiveSubscribers);

  async function handle(client, method, params) {
    if (!params || typeof params !== "object" || Array.isArray(params)) throw protocolError("invalid_params", "params must be an object");
    if (method === "initialize") {
      if (params.protocol !== HOST_PROTOCOL) throw protocolError("protocol_mismatch", "Unsupported CoRAgent Host protocol");
      client.initialized = true;
      return {
        protocol: HOST_PROTOCOL,
        server_id: serverId,
        epoch,
        release_id: releaseId,
        ...hostIdentity,
        capabilities: [...capabilities],
      };
    }
    if (!client.initialized) throw protocolError("not_initialized", "Send initialize before session requests");
    if (FILE_METHODS.includes(method)) return files.handle(method, params);
    if (method.startsWith("workspace/")) return workspaces.handle(method, params, deduplicate);
    if (MONITOR_SUBSCRIPTION_METHODS.includes(method)) {
      if (params.workspace_ids !== undefined && (!Array.isArray(params.workspace_ids) || params.workspace_ids.length === 0)) {
        throw protocolError("invalid_params", "workspace_ids must be a non-empty array");
      }
      const workspaceIds = params.workspace_ids || [params.workspace_id];
      if (workspaceIds.some(value => typeof value !== "string" || !value)) {
        throw protocolError("invalid_params", "workspace_ids must contain non-empty workspace IDs");
      }
      if (Object.keys(params).some(key => !["workspace_id", "workspace_ids"].includes(key))) {
        throw protocolError("invalid_params", "Unsupported Monitor subscription parameter");
      }
      if (method === "monitor/subscribe") {
        for (const workspaceId of workspaceIds) client.monitorSubscriptions.add(workspaceId);
      } else {
        for (const workspaceId of workspaceIds) client.monitorSubscriptions.delete(workspaceId);
      }
      return { schema_version: "coragent-monitor-subscription/1", subscribed_workspace_ids: [...client.monitorSubscriptions], cursor: { epoch, sequence: monitorSequence } };
    }
    if (/^(session|input|turn|model|models)\//u.test(method) || method === "internal/job-event") {
      return sessions.handle(client, method, params);
    }
    if (MONITOR_METHODS.includes(method)) {
      const result = await runMonitor(method, params);
      if (params.workspace_id) client.monitorWorkspaces.add(params.workspace_id);
      else if (method === "monitor/overview-batch" && Array.isArray(result?.workspaces)) {
        for (const ws of result.workspaces) {
          if (typeof ws?.workspace_id === "string" && ws.workspace_id) client.monitorWorkspaces.add(ws.workspace_id);
        }
      }
      return result;
    }
    throw protocolError("method_not_found", `Unsupported Host method: ${method}`);
  }

  const server = createServer((socket) => {
    const client = { initialized: false, subscriptions: new Set(), monitorWorkspaces: new Set(), monitorSubscriptions: new Set(), peer: null };
    client.peer = createRpcPeer(socket, { onRequest: (method, params) => handle(client, method, params) });
    clients.add(client);
    client.peer.on("close", () => {
      clients.delete(client);
      sessions.onClientClose(client);
    });
  });
  let monitorTimer = null;
  let socketIdentity = null;
  async function rollbackStartup() {
    closed = true;
    for (const client of clients) client.peer.close();
    await new Promise((resolve) => server.close(resolve)).catch(() => {});
    await unlinkOwnedSocket(socketPath, socketIdentity).catch(() => {});
    try { await sessionBackend.close(); } catch { /* cleanup is best effort */ }
    try { await files.close(); } catch { /* cleanup is best effort */ }
    if (ownsCatalog) {
      try { await workspaceCatalog.close(); } catch { /* cleanup is best effort */ }
    }
  }
  try {
    await removeStaleSocket(socketPath);
    await new Promise((resolve, reject) => { server.once("error", reject); server.listen(socketPath, () => { server.off("error", reject); resolve(); }); });
    const socketInfo = await lstat(socketPath);
    if (!socketInfo.isSocket()) throw protocolError("unsafe_socket", "Host endpoint was replaced during startup");
    socketIdentity = { dev: socketInfo.dev, ino: socketInfo.ino };
    await chmod(socketPath, 0o600);
  } catch (cause) {
    await rollbackStartup();
    throw cause;
  }

  const { scanMonitorFiles, pollMonitors, stop: stopMonitorEvents } = createJobEvents({
    listWorkspaces, clients, epoch, onSequence(sequence) { monitorSequence = sequence; },
  });

  try {
    // Notifications are live transport events, not a durable replay log. Prime
    // the cursor before accepting clients so restarting Host does not replay
    // historical monitor files; clients recover state through monitor/overview.
    await scanMonitorFiles({ notify: false });
    monitorTimer = monitorPollMs > 0 ? setInterval(() => void pollMonitors().catch(cause => {
      process.stderr.write(`CoRAgent Host: monitor poll failed: ${cause?.message || cause}\n`);
    }), monitorPollMs) : null;
    monitorTimer?.unref();
  } catch (cause) {
    await rollbackStartup();
    throw cause;
  }
  let closePromise;
  return {
    socketPath, epoch, server,
    async close() {
      if (closePromise) return closePromise;
      closePromise = (async () => {
        closed = true;
        if (monitorTimer) clearInterval(monitorTimer);
        stopMonitorEvents();
        // Detach Link/Phone/TUI bindings first. The backend is closed only
        // after the Host endpoint is no longer accepting new work, so a late
        // client cannot race Pi shutdown with another admission request.
        for (const client of clients) client.peer.close();
        try {
          await new Promise((resolve) => server.close(resolve));
          await unlinkOwnedSocket(socketPath, socketIdentity);
        } finally {
          // Always release Pi bindings/runtime even if socket cleanup failed.
          try { await sessionBackend.close(); } finally { try { await files.close(); } finally { if (ownsCatalog) await workspaceCatalog.close(); } }
        }
      })();
      return closePromise;
    },
  };
}

// Installed package roots are .../releases/<release-id>/agent.  Test and
// source checkouts do not have that layout; returning null there keeps the
// identity field explicit without inventing a release identifier.
function deriveReleaseId(packageRoot) {
  if (typeof packageRoot !== "string" || packageRoot.length === 0) return null;
  const root = resolve(packageRoot);
  const release = dirname(root);
  return basename(root) === "agent" && basename(dirname(release)) === "releases" ? basename(release) : null;
}

async function ensurePrivateDirectory(path) {
  await mkdir(path, { recursive: true, mode: 0o700 });
  const info = await lstat(path);
  if (!info.isDirectory() || info.isSymbolicLink()) throw protocolError("unsafe_path", "Host state must be a physical directory");
  await chmod(path, 0o700);
}
async function removeStaleSocket(path) {
  let info;
  try { info = await lstat(path); } catch (error) { if (error.code === "ENOENT") return; throw error; }
  if (!info.isSocket()) throw protocolError("unsafe_socket", "Host endpoint already exists and is not a socket");
  const alive = await new Promise((resolve, reject) => {
    const connection = createConnection({ path });
    connection.once("connect", () => { connection.destroy(); resolve(true); });
    connection.once("error", (error) => { if (["ECONNREFUSED", "ENOENT"].includes(error.code)) resolve(false); else reject(error); });
  });
  if (alive) throw protocolError("host_already_running", "A Host already owns this socket");
  await unlinkOwnedSocket(path, { dev: info.dev, ino: info.ino });
}

async function unlinkOwnedSocket(path, identity) {
  if (!identity) return;
  let info;
  try {
    info = await lstat(path);
  } catch (error) {
    if (error.code === "ENOENT") return;
    throw error;
  }
  if (!info.isSocket() || info.dev !== identity.dev || info.ino !== identity.ino) return;
  await unlink(path).catch((error) => { if (error.code !== "ENOENT") throw error; });
}
