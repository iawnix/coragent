import { EventEmitter } from "node:events";
import { spawn } from "node:child_process";
import { createConnection, createServer } from "node:net";
import { randomUUID } from "node:crypto";
import { mkdtemp, rm } from "node:fs/promises";
import { join } from "node:path";
import { tmpdir } from "node:os";

import protocol from "../../../backend/src/research_agent/foundation/protocol.json" with { type: "json" };
export const HOST_PROTOCOL = protocol.host_protocol;
export const MAX_FRAME_BYTES = 16 * 1024 * 1024;
export const MAX_CHUNKED_MESSAGE_BYTES = 256 * 1024 * 1024;
const MAX_CHUNK_COUNT = 2048;

export function protocolError(code, message, retryable = false) {
  return Object.assign(new Error(message), { code, retryable });
}

const MAX_IN_FLIGHT_RPC = 64;

/** Bidirectional, transport-independent NDJSON RPC. IDs correlate replies only. */
export function createRpcPeer(socket, { requestTimeoutMs = 45_000, onRequest } = {}) {
  const peer = new EventEmitter();
  const pending = new Map();
  let chunks = [];
  let bufferedBytes = 0;
  let inFlight = 0;
  const requests = [];
  let requestBytes = 0;
  let closed = false;
  let fragment = null;
  const outgoing = [];
  let queuedBytes = 0, writing = false;
  const fail = (error) => {
    if (closed) return;
    closed = true;
    for (const request of pending.values()) {
      clearTimeout(request.timer);
      request.reject(error);
    }
    pending.clear();
    fragment = null; outgoing.length = 0; queuedBytes = 0;
    requests.length = 0; requestBytes = 0; chunks = []; bufferedBytes = 0;
    peer.emit("close", error);
  };
  const readable = socket.readable && typeof socket.readable.on === "function" ? socket.readable : socket;
  const writable = socket.writable && typeof socket.writable.write === "function" ? socket.writable : socket;
  const closeTransport = () => {
    if (typeof socket.close === "function") socket.close();
    else if (typeof socket.destroy === "function") socket.destroy();
    else writable.destroy?.();
  };
  // Frames are bounded; logical replies may contain a complete durable history.
  // One writer owns ordering, including all fragments, and honors stream pressure.
  function* frames(payload) {
    if (payload.length + 1 <= MAX_FRAME_BYTES) { yield Buffer.concat([payload, Buffer.from("\n")]); return; }
    const id = randomUUID(), size = 1024 * 1024;
    for (let offset = 0, index = 0; offset < payload.length; offset += size, index++) {
      yield Buffer.from(JSON.stringify({ chunk: { id, index, bytes: payload.length,
        final: offset + size >= payload.length, data: payload.subarray(offset, offset + size).toString("base64") } }) + "\n");
    }
  }
  const pump = () => {
    if (writing || closed) return;
    writing = true;
    try {
      while (outgoing.length && !closed) {
        const current = outgoing[0], next = current.frames.next();
        if (next.done) { outgoing.shift(); queuedBytes -= current.bytes; continue; }
        if (!writable.write(next.value)) {
          writable.once("drain", () => { writing = false; pump(); });
          return;
        }
      }
      writing = false;
    } catch (error) { fail(error); closeTransport(); }
  };
  const send = (value) => {
    if (closed || writable.destroyed === true) throw protocolError("connection_closed", "Host connection is closed", true);
    const payload = Buffer.from(JSON.stringify(value));
    if (value.method && value.id !== undefined && payload.length + 1 > MAX_FRAME_BYTES) {
      throw protocolError("frame_too_large", "Host request exceeds the size limit");
    }
    // The active transfer is allowed to be large; waiting transfers are bounded.
    const waitingBytes = outgoing.length ? (queuedBytes - outgoing[0].bytes + payload.length) : 0;
    if (waitingBytes > MAX_FRAME_BYTES * 2) throw protocolError("slow_consumer", "Host connection cannot keep up", true);
    outgoing.push({ bytes: payload.length, frames: frames(payload) }); queuedBytes += payload.length;
    pump();
  };
  const receive = async (message) => {
    if (!message || typeof message !== "object" || Array.isArray(message)) throw protocolError("invalid_message", "Expected an RPC object");
    if (typeof message.method === "string") {
      if (message.id === undefined) {
        peer.emit("notification", { method: message.method, params: message.params ?? {} });
        return;
      }
      if (typeof message.id !== "string" && typeof message.id !== "number") throw protocolError("invalid_request", "RPC id is invalid");
      try {
        if (!onRequest) throw protocolError("method_not_found", `Unsupported method: ${message.method}`);
        const result = await onRequest(message.method, message.params ?? {}, peer);
        send({ id: message.id, result: result ?? null });
      } catch (error) {
        if (!closed) send({ id: message.id, error: {
          code: error?.code || "request_failed",
          message: error instanceof Error ? error.message : String(error),
          retryable: error?.retryable === true,
        } });
      }
      return;
    }
    const waiting = pending.get(message.id);
    if (!waiting) return;
    pending.delete(message.id);
    clearTimeout(waiting.timer);
    if (message.error) waiting.reject(protocolError(message.error.code || "request_failed", message.error.message || "Host request failed", message.error.retryable === true));
    else if (Object.hasOwn(message, "result")) waiting.resolve(message.result);
    else waiting.reject(protocolError("invalid_response", "RPC response has no result or error"));
  };
  const drainRequests = () => {
    while (!closed && requests.length && inFlight < MAX_IN_FLIGHT_RPC) {
      const next = requests.shift();
      requestBytes -= next.bytes;
      inFlight++;
      void receive(next.message).catch((error) => {
        fail(error instanceof Error ? error : protocolError("invalid_message", "Invalid RPC request"));
        closeTransport();
      }).finally(() => {
        inFlight--;
        drainRequests();
      });
    }
  };
  const dispatchFrame = (frame) => {
    if (closed) return false;
    let parsed;
    let messageBytes = frame.length;
    try {
      parsed = JSON.parse(frame.toString("utf8"));
      if (parsed?.chunk) {
        const part = parsed.chunk;
        const maxBytes = onRequest ? MAX_FRAME_BYTES : MAX_CHUNKED_MESSAGE_BYTES;
        if (Object.keys(parsed).length !== 1 || typeof part.id !== "string" || !part.id
          || !Number.isSafeInteger(part.index) || part.index < 0 || part.index >= MAX_CHUNK_COUNT
          || !Number.isSafeInteger(part.bytes) || part.bytes < 1 || part.bytes > maxBytes
          || typeof part.final !== "boolean" || typeof part.data !== "string") throw new Error("Invalid RPC fragment");
        const data = Buffer.from(part.data, "base64");
        if (data.toString("base64") !== part.data) throw new Error("Invalid RPC fragment");
        fragment ??= { id: part.id, bytes: part.bytes, index: 0, size: 0, chunks: [] };
        if (part.id !== fragment.id || part.bytes !== fragment.bytes || part.index !== fragment.index++) throw new Error("Out of order RPC fragment");
        fragment.size += data.length;
        if (!data.length || fragment.size > fragment.bytes || (!part.final && fragment.size === fragment.bytes)) throw new Error("Invalid RPC fragment size");
        fragment.chunks.push(data);
        if (!part.final) return true;
        if (fragment.size !== fragment.bytes) throw new Error("Incomplete RPC message");
        messageBytes = fragment.size;
        parsed = JSON.parse(Buffer.concat(fragment.chunks, fragment.size).toString("utf8")); fragment = null;
      } else if (fragment) throw new Error("Interrupted RPC message");
    } catch {
      fail(protocolError("connection_closed", "Invalid RPC frame", false));
      closeTransport();
      return false;
    }
    if (typeof parsed?.method === "string" && parsed.id !== undefined) {
      // Keep reading replies: an active bidirectional handler may await one.
      // Only requests consume handler slots; the waiting queue has independent
      // byte and entry budgets, including batches delivered in one data chunk.
      if (requests.length >= 4096 || requestBytes + messageBytes > MAX_FRAME_BYTES * 2) {
        fail(protocolError("too_many_requests", "Host request queue is full", true));
        closeTransport();
        return false;
      }
      requests.push({ message: parsed, bytes: messageBytes });
      requestBytes += messageBytes;
      drainRequests();
    } else {
      void receive(parsed).catch((error) => {
        fail(error instanceof Error ? error : protocolError("invalid_message", "Invalid RPC message"));
        closeTransport();
      });
    }
    return true;
  };
  readable.on("data", (chunk) => {
    if (closed) return;
    const buf = Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk);
    if (!buf.includes(10)) {
      bufferedBytes += buf.length;
      if (bufferedBytes > MAX_FRAME_BYTES) {
        chunks = [];
        bufferedBytes = 0;
        fail(protocolError("frame_too_large", "RPC frame exceeds size limit", false));
        closeTransport();
        return;
      }
      chunks.push(buf);
      return;
    }
    chunks.push(buf);
    let buffer = chunks.length === 1 ? chunks[0] : Buffer.concat(chunks);
    chunks = [];
    bufferedBytes = 0;
    let start = 0;
    let end;
    while ((end = buffer.indexOf(10, start)) !== -1) {
      const frame = buffer.subarray(start, end);
      start = end + 1;
      if (frame.length === 0) continue;
      if (frame.length > MAX_FRAME_BYTES) {
        fail(protocolError("frame_too_large", "RPC frame exceeds size limit", false));
        closeTransport();
        return;
      }
      if (!dispatchFrame(frame)) return;
    }
    if (start < buffer.length) {
      const remainder = buffer.subarray(start);
      if (remainder.length > MAX_FRAME_BYTES) {
        fail(protocolError("frame_too_large", "RPC frame exceeds size limit", false));
        closeTransport();
        return;
      }
      chunks.push(remainder);
      bufferedBytes = remainder.length;
    }
  });
  readable.on("error", fail);
  writable.on?.("error", fail);
  readable.on("close", () => fail(protocolError("connection_closed", "Host connection was lost", true)));
  readable.on("end", () => fail(protocolError("connection_closed", "Host connection was lost", true)));
  peer.request = (method, params = {}, { timeoutMs = requestTimeoutMs } = {}) => {
    const id = randomUUID();
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        pending.delete(id);
        reject(Object.assign(protocolError("request_timeout", `Stopped waiting for Host request: ${method}; execution may continue; inspect its receipt before retrying`, true), { action_outcome: "unknown", retry_safe: false }));
      }, timeoutMs);
      timer.unref?.();
      pending.set(id, { resolve, reject, timer });
      try { send({ id, method, params }); } catch (error) {
        clearTimeout(timer);
        pending.delete(id);
        reject(error);
      }
    });
  };
  peer.notify = (method, params = {}) => send({ method, params });
  peer.close = closeTransport;
  peer.isClosed = () => closed;
  return peer;
}

/** Connect to a Host over readable/writable streams. */
export async function connectHostStream({ readable, writable, close, timeoutMs = 30_000, initialize = true, onRequest, expectedReleaseId } = {}) {
  if (!readable || typeof readable.on !== "function") throw new TypeError("Host readable stream is required");
  if (!writable || typeof writable.write !== "function") throw new TypeError("Host writable stream is required");
  const transport = { readable, writable, close: close || (() => { readable.destroy?.(); writable.destroy?.(); }) };
  const peer = createRpcPeer(transport, { requestTimeoutMs: timeoutMs, onRequest });
  try {
    if (initialize) await initializeHostPeer(peer, { timeoutMs, expectedReleaseId });
    return peer;
  } catch (error) {
    peer.close();
    throw error;
  }
}

/** Connect to a Host through an SSH-launched Unix-socket proxy. */
export async function connectHostSsh({
  sshHost,
  remoteSocketPath,
  remoteProxyPath,
  sshConfig,
  connectTimeoutSeconds = 15,
  sshOptions = [],
  timeoutMs = 30_000,
  initialize = true,
  onRequest,
  expectedReleaseId,
} = {}) {
  const args = buildSshProxyArgs({ sshHost, remoteSocketPath, remoteProxyPath, sshConfig, connectTimeoutSeconds, sshOptions });
  const child = spawn("ssh", args, { stdio: ["pipe", "pipe", "pipe"] });
  let stderrTail = "";
  child.stderr.on("data", (chunk) => {
    stderrTail = (stderrTail + chunk.toString("utf8")).slice(-4096);
  });
  const closeChild = () => {
    child.stdin.destroy();
    child.stdout.destroy();
    child.stderr.destroy();
    if (child.exitCode === null && child.signalCode === null) {
      child.kill("SIGTERM");
      const killer = setTimeout(() => {
        if (child.exitCode === null && child.signalCode === null) child.kill("SIGKILL");
      }, 1000);
      killer.unref();
    }
  };
  const peerPromise = connectHostStream({
    readable: child.stdout,
    writable: child.stdin,
    close: closeChild,
    timeoutMs,
    initialize,
    onRequest,
    expectedReleaseId,
  });
  child.once("error", (error) => child.stdout.destroy(error));
  child.once("exit", (code, signal) => {
    if (code !== 0 || signal) {
      const detail = stderrTail.trim();
      const suffix = detail ? `: ${detail.replace(/\s+/gu, " ").slice(0, 400)}` : "";
      child.stdout.destroy(protocolError("ssh_exit", `SSH Host proxy exited (${signal || code})${suffix}`));
    }
  });
  const peer = await peerPromise;
  peer.process = child;
  return peer;
}

/** Build the fixed SSH command used for both Host and Pi socket proxies. */
export function buildSshProxyArgs({
  sshHost,
  remoteSocketPath,
  remoteProxyPath,
  sshConfig,
  connectTimeoutSeconds = 15,
  sshOptions = [],
} = {}) {
  validateNonEmpty(sshHost, "sshHost");
  validateAbsolutePath(remoteSocketPath, "remoteSocketPath");
  validateAbsolutePath(remoteProxyPath, "remoteProxyPath");
  if (sshConfig !== undefined) validateAbsolutePath(sshConfig, "sshConfig");
  if (!Number.isSafeInteger(connectTimeoutSeconds) || connectTimeoutSeconds <= 0 || connectTimeoutSeconds > 600) {
    throw new TypeError("connectTimeoutSeconds must be an integer between 1 and 600");
  }
  if (!Array.isArray(sshOptions) || sshOptions.some((value) => typeof value !== "string" || value.length === 0 || /[\u0000\r\n]/u.test(value))) {
    throw new TypeError("sshOptions must be a non-empty string array without control characters");
  }
  const args = ["-T", "-o", "BatchMode=yes", "-o", `ConnectTimeout=${connectTimeoutSeconds}`];
  if (sshConfig) args.push("-F", sshConfig);
  // The packaged .mjs proxy is intentionally a regular package file (0644),
  // so invoke it through the remote Node executable instead of relying on a
  // filesystem executable bit.
  args.push(...sshOptions, sshHost, "node", quoteRemoteArg(remoteProxyPath), "--socket", quoteRemoteArg(remoteSocketPath));
  return args;
}

/** Local socket forwarding to a remote private socket, owned by one terminal. */
export async function createSshUnixProxy({ label = "socket", ...options }) {
  const args = buildSshProxyArgs(options);
  let baseDir = tmpdir();
  if (Buffer.byteLength(join(baseDir, `coragent-ssh-XXXXXX/${label}.sock`)) >= 104) {
    baseDir = "/tmp";
  }
  const directory = await mkdtemp(join(baseDir, "coragent-ssh-"));
  const socketPath = join(directory, `${label}.sock`);
  const clients = new Set();
  const children = new Map();
  const server = createServer((client) => {
    clients.add(client);
    client.once("close", () => clients.delete(client));
    const child = spawn("ssh", args, { stdio: ["pipe", "pipe", "pipe"] });
    const done = new Promise((resolve) => child.once("close", resolve));
    children.set(child, done);
    void done.then(() => children.delete(child));
    let stderrTail = "";
    child.stderr.on("data", (chunk) => {
      stderrTail = (stderrTail + chunk.toString("utf8")).slice(-2048);
    });
    client.pipe(child.stdin);
    child.stdout.pipe(client);
    const close = () => { client.destroy(); child.kill(); };
    client.once("error", close);
    client.once("close", () => child.kill());
    child.stdin.once("error", close);
    child.stdout.once("error", close);
    child.once("error", close);
    child.once("exit", (code, signal) => {
      if ((code && code !== 0) || (signal && signal !== "SIGTERM")) {
        const detail = stderrTail.trim();
        if (detail) process.stderr.write(`CoRAgent SSH proxy (${label}) exited (${signal || code}): ${detail}\n`);
      }
      client.end();
    });
  });
  try {
    await new Promise((resolve, reject) => {
      server.once("error", reject);
      server.listen(socketPath, resolve);
    });
  } catch (error) {
    server.close();
    await rm(directory, { recursive: true, force: true });
    throw error;
  }
  let closing;
  return {
    socketPath,
    directory,
    close() {
      closing ??= (async () => {
        const stopped = new Promise((resolve) => server.close(resolve));
        for (const client of clients) client.destroy();
        await Promise.all([...children].map(async ([child, done]) => {
          child.kill();
          const timer = setTimeout(() => child.kill("SIGKILL"), 1_000);
          try { await done; }
          finally { clearTimeout(timer); }
        }));
        await stopped;
        await rm(directory, { recursive: true, force: true });
      })();
      return closing;
    },
  };
}

export async function connectHost({ socketPath, timeoutMs = 30_000, initialize = true, onRequest, expectedReleaseId } = {}) {
  if (typeof socketPath !== "string" || !socketPath.startsWith("/")) throw new TypeError("Host socketPath must be absolute");
  const socket = createConnection({ path: socketPath });
  const peer = createRpcPeer(socket, { requestTimeoutMs: timeoutMs, onRequest });
  try {
    await new Promise((resolve, reject) => {
      const timer = setTimeout(() => reject(protocolError("connect_timeout", "Could not connect to Host", true)), timeoutMs);
      const cleanup = () => { clearTimeout(timer); socket.off("error", failed); };
      const failed = (error) => { cleanup(); reject(error); };
      socket.once("error", failed);
      socket.once("connect", () => { cleanup(); resolve(); });
    });
    if (initialize) await initializeHostPeer(peer, { timeoutMs, expectedReleaseId });
    return peer;
  } catch (error) {
    peer.close();
    throw error;
  }
}

async function initializeHostPeer(peer, { timeoutMs, expectedReleaseId }) {
  const hello = await peer.request("initialize", { protocol: HOST_PROTOCOL }, { timeoutMs });
  if (hello?.protocol !== HOST_PROTOCOL) throw protocolError("protocol_mismatch", "Unsupported CoRAgent Host protocol");
  if (expectedReleaseId !== undefined && hello?.release_id !== expectedReleaseId) {
    const actual = typeof hello?.release_id === "string" && hello.release_id.length > 0 ? hello.release_id : "unknown";
    throw protocolError(
      "host_release_mismatch",
      `CoRAgent Host release mismatch: expected ${expectedReleaseId}, running ${actual}; restart the CoRAgent Host and retry`,
      true,
    );
  }
  peer.hello = hello;
  return hello;
}

function validateNonEmpty(value, label) {
  if (typeof value !== "string" || value.length === 0 || value.startsWith("-") || /[\u0000\r\n]/u.test(value)) throw new TypeError(`${label} must be a non-empty string without control characters`);
}

function validateAbsolutePath(value, label) {
  validateNonEmpty(value, label);
  if (!value.startsWith("/")) throw new TypeError(`${label} must be absolute`);
}

function quoteRemoteArg(value) {
  const escaped = value.replaceAll("'", "'\"'\"'");
  return `'${escaped}'`;
}
