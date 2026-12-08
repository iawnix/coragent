import { createServer } from "node:http";
import { lstatSync, readFileSync, realpathSync } from "node:fs";
import { join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { timingSafeEqual } from "node:crypto";
import { connectHost, HOST_PROTOCOL } from "./host-client.mjs";
import { MONITOR_METHODS, MONITOR_MUTATIONS } from "../contracts/monitor.mjs";
import { require_workspace_id } from "../contracts/workspace-id.mjs";

const METHODS = new Set(["session/read", "session/attach", "input/send", "input/status", "turn/interrupt", ...MONITOR_METHODS]);
const MUTATIONS = new Set(["input/send", "turn/interrupt", ...MONITOR_MUTATIONS]);
const object = value => value !== null && typeof value === "object" && !Array.isArray(value);
const authority = (host, port) => `${host.includes(":") && !host.startsWith("[") ? `[${host}]` : host}:${port}`;

/** One authenticated HTTP transport for a fixed Host session. No session state is owned here. */
export function createBrowserGateway({ peer, identity, authToken, host = "127.0.0.1" }) {
  if (typeof authToken !== "string" || !authToken) throw new Error("Browser gateway requires an auth token, including on loopback");
  require_workspace_id(identity.workspace_id);
  const streams = new Set();
  const expected = Buffer.from(`Bearer ${authToken}`);
  const server = createServer(async (request, response) => {
    const send = (status, value) => {
      if (response.headersSent || response.writableEnded) {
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
      if (!hosts.has(request.headers.host)) return send(403, { error: "Host is not allowed" });
      if (request.headers.origin && request.headers.origin !== `http://${request.headers.host}`) return send(403, { error: "Origin is not allowed" });
      const actual = Buffer.from(request.headers.authorization || "");
      if (actual.length !== expected.length || !timingSafeEqual(actual, expected)) return send(401, { error: "Unauthorized" });
      const url = new URL(request.url, "http://localhost");
      if (request.method === "GET" && url.pathname === "/health") return send(200, { protocol: HOST_PROTOCOL, ...identity, connected: !peer.isClosed() });
      const prefix = `/v1/session/${encodeURIComponent(identity.session_id)}`;
      if (request.method === "GET" && url.pathname === `${prefix}/snapshot`) return send(200, await peer.request("session/read", identity));
      if (request.method === "GET" && url.pathname === `${prefix}/events`) {
        let clientClosed = false;
        request.once("close", () => { clientClosed = true; });
        const snapshot = await peer.request("session/read", identity);
        if (clientClosed || request.destroyed || response.destroyed || response.writableEnded) return;
        response.writeHead(200, { "Content-Type": "text/event-stream", "Cache-Control": "no-store", Connection: "keep-alive" });
        streams.add(response);
        response.once("close", () => streams.delete(response));
        response.write(`data: ${JSON.stringify({ method: "session/snapshot", params: snapshot })}\n\n`);
        return;
      }
      if (request.method !== "POST" || url.pathname !== "/rpc") return send(404, { error: "Unknown route" });
      if (!/^application\/json(?:\s*;|$)/iu.test(request.headers["content-type"] || "")) return send(415, { error: "Content-Type must be application/json" });
      const chunks = [];
      let size = 0;
      for await (const chunk of request) {
        size += chunk.length;
        if (size > 1024 * 1024) return send(413, { error: "Request too large" });
        chunks.push(chunk);
      }
      const input = JSON.parse(Buffer.concat(chunks).toString("utf8"));
      if (!object(input) || Object.keys(input).some(key => !["id", "method", "params"].includes(key))
          || !METHODS.has(input.method) || (input.params !== undefined && !object(input.params))) {
        return send(400, { error: "Expected a supported Host {id, method, params} request" });
      }
      const params = input.params || {};
      if (Object.keys(identity).some(key => params[key] !== undefined && params[key] !== identity[key])) return send(403, { error: "Request belongs to another session" });
      // JSON-RPC `id` doubles as the idempotency key only for mutations; the Host
      // rejects request_id on reads, so a read's `id` must not be forwarded.
      let forwarded = { ...params, ...identity };
      if (MUTATIONS.has(input.method)) {
        const requestId = params.request_id ?? input.id;
        if (typeof requestId !== "string" || !requestId) return send(400, { error: "Mutations require a stable request_id or id" });
        forwarded = { ...forwarded, request_id: requestId };
      } else if (params.request_id !== undefined) {
        return send(400, { error: "request_id is only accepted for mutations" });
      }
      const result = await peer.request(input.method, forwarded);
      send(200, { id: input.id ?? null, result });
    } catch (error) { send(400, { error: { code: error.code || "request_failed", message: error.message } }); }
  });
  const matchesSession = event => {
    if (!object(event) || !object(event.params)) return false;
    if (event.method === "monitor/event") {
      return event.params.workspace_id === identity.workspace_id
        && object(event.params.event)
        && event.params.event.session_id === identity.session_id;
    }
    if (event.method === "session/event" || event.method === "session/view") {
      return event.params.workspace_id === identity.workspace_id
        && event.params.session_id === identity.session_id;
    }
    return false;
  };
  const notify = event => {
    if (!matchesSession(event)) return;
    for (const stream of streams) {
      if (stream.writableLength > 1024 * 1024) { stream.destroy(); continue; }
      stream.write(`data: ${JSON.stringify(event)}\n\n`);
    }
  };
  peer.on("notification", notify);
  const disconnected = () => { for (const stream of streams) stream.end(); server.close(); server.closeAllConnections(); };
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
