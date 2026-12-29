import { rpcErrorFields } from "./rpc-error.mjs";
import { createServer } from "node:http";
import { lstatSync, readFileSync, realpathSync } from "node:fs";
import { join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { timingSafeEqual } from "node:crypto";
import { connectHost, HOST_PROTOCOL } from "./host-client.mjs";
import { SESSION_MONITOR_METHODS, MONITOR_MUTATIONS } from "../contracts/monitor.mjs";
import { require_workspace_id } from "../contracts/workspace-id.mjs";

const METHODS = new Set(["session/read", "session/attach", "input/send", "input/status", "turn/interrupt", ...SESSION_MONITOR_METHODS]);
const MUTATIONS = new Set(["input/send", "turn/interrupt", ...MONITOR_MUTATIONS]);
const object = value => value !== null && typeof value === "object" && !Array.isArray(value);
const authority = (host, port) => `${host.includes(":") && !host.startsWith("[") ? `[${host}]` : host}:${port}`;

/** One authenticated HTTP transport for a fixed Host session. No session state is owned here. */
export function createBrowserGateway({ peer, identity, authToken, host = "127.0.0.1" }) {
  if (typeof authToken !== "string" || !authToken) throw new Error("Browser gateway requires an auth token, including on loopback");
  require_workspace_id(identity.workspace_id);
  const streams = new Map();
  const expected = Buffer.from(`Bearer ${authToken}`);
  const server = createServer(async (request, response) => {
    const send = (status, value) => {
      if (response.destroyed || response.headersSent || response.writableEnded) {
        response.destroy();
        return;
      }
      response.writeHead(status, { "Content-Type": "application/json", "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff" });
      response.end(JSON.stringify(value));
    };
    try {
      const address = server.address();
      const hosts = new Set([authority(host, address.port), authority(address.address, address.port)]);
      if (["127.0.0.1", "::1", "localhost"].includes(host)) hosts.add(authority("localhost", address.port));
      if (!hosts.has(request.headers.host)) return send(403, { error: { code: "host_not_allowed", message: "Host is not allowed" } });
      if (request.headers.origin && request.headers.origin !== `http://${request.headers.host}`) return send(403, { error: { code: "origin_not_allowed", message: "Origin is not allowed" } });
      const actual = Buffer.from(request.headers.authorization || "");
      if (actual.length !== expected.length || !timingSafeEqual(actual, expected)) return send(401, { error: { code: "unauthorized", message: "Unauthorized" } });
      const url = new URL(request.url, "http://localhost");
      if (request.method === "GET" && url.pathname === "/health") return send(200, { protocol: HOST_PROTOCOL, ...identity, connected: !peer.isClosed() });
      const prefix = `/v1/session/${encodeURIComponent(identity.session_id)}`;
      if (request.method === "GET" && url.pathname === `${prefix}/snapshot`) return send(200, await peer.request("session/read", identity));
      if (request.method === "GET" && url.pathname === `${prefix}/events`) {
        const subscription = { pending: [], bytes: 0, cursor: null };
        streams.set(response, subscription);
        response.once("close", () => { streams.delete(response); subscription.pending = null; subscription.bytes = 0; });
        try {
          const snapshot = await peer.request("session/read", identity);
          if (!streams.has(response) || !subscription.pending || response.destroyed || response.writableEnded) return;
          if (!object(snapshot?.cursor) || typeof snapshot.cursor.epoch !== "string" || !Number.isSafeInteger(snapshot.cursor.sequence)) {
            throw new Error("Session snapshot is missing a valid cursor");
          }
          subscription.cursor = snapshot.cursor;
          response.writeHead(200, { "Content-Type": "text/event-stream", "Cache-Control": "no-store", Connection: "keep-alive" });
          const initialFrame = `data: ${JSON.stringify({ method: "session/snapshot", params: snapshot })}\n\n`;
          if (!response.write(initialFrame)) {
            await new Promise((resolveDrain, rejectDrain) => {
              const timer = setTimeout(() => { cleanup(); rejectDrain(new Error("Slow SSE client timed out draining snapshot")); }, 30_000);
              timer.unref?.();
              const finish = () => { cleanup(); resolveDrain(); };
              const cleanup = () => {
                clearTimeout(timer);
                response.off("drain", finish);
                response.off("close", finish);
                response.off("error", finish);
              };
              response.once("drain", finish);
              response.once("close", finish);
              response.once("error", finish);
            });
            if (!streams.has(response) || !subscription.pending || response.destroyed || response.writableEnded) return;
          }
          const pending = subscription.pending;
          subscription.pending = null;
          subscription.bytes = 0;
          for (const event of pending) deliver(response, subscription, event);
        } catch (error) {
          streams.delete(response);
          subscription.pending = null;
          subscription.bytes = 0;
          if (response.headersSent) { response.destroy(); return; }
          throw error;
        }
        return;
      }
      if (request.method !== "POST" || url.pathname !== "/rpc") return send(404, { error: { code: "not_found", message: "Unknown route" } });
      if (!/^application\/json(?:\s*;|$)/iu.test(request.headers["content-type"] || "")) return send(415, { error: { code: "unsupported_media_type", message: "Content-Type must be application/json" } });
      const chunks = [];
      let size = 0;
      for await (const chunk of request) {
        size += chunk.length;
        if (size > 1024 * 1024) return send(413, { error: { code: "payload_too_large", message: "Request too large" } });
        chunks.push(chunk);
      }
      const input = JSON.parse(Buffer.concat(chunks).toString("utf8"));
      if (!object(input) || Object.keys(input).some(key => !["id", "method", "params"].includes(key))
          || !METHODS.has(input.method) || (input.params !== undefined && !object(input.params))) {
        return send(400, { error: { code: "invalid_request", message: "Expected a supported Host {id, method, params} request" } });
      }
      const params = input.params || {};
      if (Object.keys(identity).some(key => params[key] !== undefined && params[key] !== identity[key])) return send(403, { error: { code: "session_scope_mismatch", message: "Request belongs to another session" } });
      // JSON-RPC `id` doubles as the idempotency key only for mutations; the Host
      // rejects request_id on reads, so a read's `id` must not be forwarded.
      let forwarded = { ...params, ...identity };
      if (MUTATIONS.has(input.method)) {
        const requestId = params.request_id ?? input.id;
        if (typeof requestId !== "string" || !requestId) return send(400, { error: { code: "invalid_params", message: "Mutations require a stable request_id or id" } });
        forwarded = { ...forwarded, request_id: requestId };
      } else if (params.request_id !== undefined) {
        return send(400, { error: { code: "invalid_params", message: "request_id is only accepted for mutations" } });
      }
      const result = await peer.request(input.method, forwarded);
      send(200, { id: input.id ?? null, result });
    } catch (error) {
      let status = 400;
      if (error.code === "request_timeout") status = 504;
      if (["connection_closed", "worker_unavailable", "backend_closed"].includes(error.code)) status = 503;
      send(status, { error: rpcErrorFields(error) });
    }
  });
  const projectNotification = event => {
    if (!object(event) || !object(event.params)) return null;
    if (event.method === "monitor/change") {
      if (event.params.workspace_id !== identity.workspace_id) return null;
      if (event.params.session_id === identity.session_id) return event;
      if (event.params.session_id == null) {
        return {
          method: "monitor/change",
          params: {
            workspace_id: event.params.workspace_id,
            cursor: event.params.cursor ?? null,
            kind: "workspace",
            event_id: null,
            session_id: null,
            user_task_id: null,
            job_id: null,
            state: null,
            updated_at: event.params.updated_at ?? null,
          },
        };
      }
      return null;
    }
    if (event.method === "monitor/event") {
      return event.params.workspace_id === identity.workspace_id
        && object(event.params.event)
        && event.params.event.session_id === identity.session_id ? event : null;
    }
    if (event.method === "session/event") {
      return event.params.workspace_id === identity.workspace_id
        && event.params.session_id === identity.session_id ? event : null;
    }
    return null;
  };
  const deliver = (stream, subscription, event) => {
    if (!streams.has(stream) || stream.destroyed || stream.writableEnded) return;
    if (event.method === "session/event") {
      const cursor = event.params.cursor;
      if (!object(cursor) || cursor.epoch !== subscription.cursor.epoch || !Number.isSafeInteger(cursor.sequence)) {
        streams.delete(stream);
        stream.destroy();
        return;
      }
      if (cursor.sequence <= subscription.cursor.sequence) return;
      subscription.cursor = cursor;
    }
    if (stream.writableLength > 1024 * 1024) {
      streams.delete(stream);
      stream.destroy();
      return;
    }
    stream.write(`data: ${JSON.stringify(event)}\n\n`);
  };
  const notify = event => {
    const projected = projectNotification(event);
    if (!projected) return;
    for (const [stream, subscription] of streams) {
      if (subscription.pending) {
        subscription.bytes += Buffer.byteLength(JSON.stringify(projected));
        if (subscription.bytes > 1024 * 1024 || subscription.pending.length >= 1024) {
          streams.delete(stream); stream.destroy(); continue;
        }
        subscription.pending.push(projected);
      } else deliver(stream, subscription, projected);
    }
  };
  peer.on("notification", notify);
  const disconnected = () => { for (const stream of streams.keys()) stream.end(); server.close(); server.closeAllConnections(); };
  peer.on("close", disconnected);
  server.once("close", () => { peer.off("notification", notify); peer.off("close", disconnected); });
  return server;
}

function readPrivateTokenFile(filePath) {
  const target = resolve(filePath);
  const info = lstatSync(target);
  if (info.isSymbolicLink() || !info.isFile() || (info.mode & 0o077) !== 0) {
    throw new Error("Gateway --auth-token-file must be a private regular file (0400 or 0600) without symlinks");
  }
  if (typeof process.getuid === "function" && info.uid !== process.getuid()) {
    throw new Error("Gateway --auth-token-file must be owned by the current user");
  }
  if (realpathSync(target) !== target) {
    throw new Error("Gateway --auth-token-file path cannot contain symlinks");
  }
  return readFileSync(target, "utf8").trim();
}

const LOOPBACK_HOSTS = new Set(["127.0.0.1", "::1", "localhost"]);

async function main(args) {
  const options = { host: "127.0.0.1", port: "8767", "allow-remote": false };
  for (let index = 0; index < args.length; index++) {
    const key = args[index].replace(/^--/u, "");
    if (key === "allow-remote") {
      options["allow-remote"] = true;
      continue;
    }
    if (!["connect", "workspace", "session-id", "host", "port", "auth-token-file"].includes(key) || !args[index + 1]) {
      throw new Error(`Unknown gateway option: ${args[index]}`);
    }
    options[key] = args[++index];
  }
  if (!LOOPBACK_HOSTS.has(options.host) && !options["allow-remote"]) {
    throw new Error("Gateway binds loopback hosts only by default; pass --allow-remote explicitly to expose a non-loopback address");
  }
  const authToken = options["auth-token-file"]
    ? readPrivateTokenFile(options["auth-token-file"])
    : (process.env.CORAGENT_GATEWAY_AUTH_TOKEN || "").trim();
  if (!options.connect?.startsWith("unix://") || !options.workspace || !options["session-id"] || !authToken) {
    throw new Error("Gateway requires --connect unix://SOCKET, --workspace, --session-id and --auth-token-file (or CORAGENT_GATEWAY_AUTH_TOKEN)");
  }
  const root = resolve(options.workspace);
  const manifest = JSON.parse(readFileSync(join(root, "workspace_manifest.json"), "utf8"));
  if (manifest?.schema_version !== "research_workspace/3" || manifest.state !== "ready" || resolve(manifest.workspace_root || "") !== root) throw new Error("Gateway workspace manifest is invalid or not admitted");
  const identity = { workspace_id: require_workspace_id(manifest.workspace_id), session_id: options["session-id"] };
  const peer = await connectHost({ socketPath: options.connect.slice(7) });
  try {
    await peer.request("session/attach", identity);
    await peer.request("monitor/subscribe", { workspace_ids: [identity.workspace_id] });
    const server = createBrowserGateway({ peer, identity, authToken, host: options.host });
    await new Promise((done, fail) => { server.once("error", fail); server.listen(Number(options.port), options.host, done); });
    server.once("close", () => peer.close());
    const stop = () => { server.close(); server.closeAllConnections(); };
    for (const signal of ["SIGINT", "SIGTERM", "SIGHUP"]) process.once(signal, stop);
    process.stdout.write(`CoRAgent gateway: http://${authority(options.host, server.address().port)}\n`);
  } catch (error) { peer.close(); throw error; }
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  main(process.argv.slice(2)).catch(error => { process.stderr.write(`${error.message}\n`); process.exitCode = 1; });
}
