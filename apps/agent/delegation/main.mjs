#!/usr/bin/env node
import { realpathSync } from "node:fs";
import { pathToFileURL } from "node:url";
import { connectHost, connectHostSsh } from "../transport/host-client.mjs";
import { createDelegationClient, DELEGATION_SCHEMA, delegationHandle, validateDelegationRequest } from "./client.mjs";
import { SESSION_CLI_SCHEMA, executeSession, validateSessionRequest } from "./session-client.mjs";

const invalid = message => Object.assign(new Error(message), { code: "invalid_request" });
const valueFlags = new Set(["workspace", "request-id", "text", "message-id", "task-id", "expected-revision", "jobs", "limit", "cursor", "after-entry", "states",
  "socket-path", "expected-release-id", "remote-host", "remote-host-socket", "remote-proxy-path", "ssh-config", "ssh-option", "timeout-ms"]);
const connectionFlags = new Set(["socket-path", "expected-release-id", "remote-host", "remote-host-socket", "remote-proxy-path", "ssh-config", "ssh-option", "timeout-ms"]);
const numberFlags = new Set(["expected-revision", "limit", "after-entry", "timeout-ms"]);

export function parseDelegationArguments(argv, session = false) {
  const [operation, ...args] = argv;
  const params = {}, connection = { timeout_ms: 30_000 };
  let stdin = false;
  const seen = new Set();
  for (let index = 0; index < args.length; index++) {
    const flag = args[index];
    if (flag === "--stdin") {
      if (stdin) throw invalid("Repeated option: --stdin");
      stdin = true;
      continue;
    }
    if (flag === "--include-usage") {
      if (operation !== "list" || params.include_usage !== undefined) throw invalid(`Unknown or repeated option: ${flag}`);
      params.include_usage = true;
      continue;
    }
    const name = flag.startsWith("--") ? flag.slice(2) : "";
    if (!valueFlags.has(name) && !(session && ["session-id", "turn-id"].includes(name))) throw invalid(`Unknown option: ${flag}`);
    if (seen.has(name) && !["ssh-option", ...(operation === "list" ? ["workspace", "states"] : [])].includes(name)) throw invalid(`Repeated option: ${flag}`);
    seen.add(name);
    const value = args[++index];
    if (value === undefined || value === "") throw invalid(`${flag} requires a value`);
    const key = name === "workspace" ? (operation === "list" ? "workspace_ids" : "workspace_id") : name.replaceAll("-", "_");
    const target = connectionFlags.has(name) ? connection : params;
    if (name === "ssh-option") (target[key] ??= []).push(value);
    else if (operation === "list" && name === "workspace") (target[key] ??= []).push(value);
    else if (operation === "list" && name === "states") (target[key] ??= []).push(value);
    else if (numberFlags.has(name)) {
      if (!/^\d+$/u.test(value) || !Number.isSafeInteger(Number(value))) throw invalid(`${flag} requires an integer`);
      target[key] = Number(value);
    } else target[key] = value;
  }
  if (stdin && (params.text !== undefined || !["submit", "reply", "send"].includes(operation))) throw invalid("--stdin requires a message operation and cannot be combined with --text");
  if (connection.timeout_ms < 1 || connection.timeout_ms > 2_147_483_647) throw invalid("--timeout-ms must be 1–2147483647");
  const checkAbsPath = (value, flag) => {
    if (value !== undefined && (typeof value !== "string" || !value.startsWith("/") || /[\0\r\n]/u.test(value))) {
      throw invalid(`${flag} must be an absolute path without control characters`);
    }
  };
  if (connection.remote_host) {
    if (connection.remote_host.startsWith("-") || /[\s\0\r\n]/u.test(connection.remote_host)) {
      throw invalid("--remote-host must not start with '-' or contain whitespace");
    }
    if (connection.socket_path || !connection.remote_host_socket || !connection.remote_proxy_path) throw invalid("Remote calls require --remote-host-socket and --remote-proxy-path, without --socket-path");
    checkAbsPath(connection.remote_host_socket, "--remote-host-socket");
    checkAbsPath(connection.remote_proxy_path, "--remote-proxy-path");
    checkAbsPath(connection.ssh_config, "--ssh-config");
  } else if (!connection.socket_path || connection.remote_host_socket || connection.remote_proxy_path || connection.ssh_config || connection.ssh_option) {
    throw invalid("A local --socket-path or complete remote connection is required");
  } else {
    checkAbsPath(connection.socket_path, "--socket-path");
  }
  return { operation, params, connection, stdin };
}

async function readText(stream) {
  const chunks = [];
  let size = 0;
  for await (const chunk of stream) {
    const bytes = Buffer.from(chunk);
    size += bytes.length;
    if (size > 4_000_000) throw invalid("stdin exceeds the input size limit");
    chunks.push(bytes);
  }
  return Buffer.concat(chunks).toString("utf8");
}

export async function runDelegationCli(argv, { stdin = process.stdin, stdout = process.stdout } = {}) {
  const session = argv[0] === "session";
  const args = session ? argv.slice(1) : argv;
  let peer, parsed;
  try {
    parsed = parseDelegationArguments(args, session);
    if (parsed.stdin) parsed.params.text = await readText(stdin);
    const validate = session ? validateSessionRequest : validateDelegationRequest;
    validate(parsed.operation, parsed.params);
    const c = parsed.connection;
    peer = c.remote_host ? await connectHostSsh({ sshHost: c.remote_host, remoteSocketPath: c.remote_host_socket,
      remoteProxyPath: c.remote_proxy_path, sshConfig: c.ssh_config, sshOptions: c.ssh_option ?? [], timeoutMs: c.timeout_ms,
      expectedReleaseId: c.expected_release_id })
      : await connectHost({ socketPath: c.socket_path, expectedReleaseId: c.expected_release_id, timeoutMs: c.timeout_ms });
    const request = (method, params) => peer.request(method, params);
    const result = session ? await executeSession(request, parsed.operation, parsed.params)
      : await createDelegationClient(request).execute(parsed.operation, parsed.params);
    stdout.write(`${JSON.stringify(result)}\n`);
    return 0;
  } catch (error) {
    let handle;
    try { if (!session && parsed) handle = delegationHandle(parsed.params.workspace_id, parsed.params.request_id); } catch { /* Invalid identity has no handle. */ }
    stdout.write(`${JSON.stringify({ schema_version: session ? SESSION_CLI_SCHEMA : DELEGATION_SCHEMA, ok: false,
      operation: parsed?.operation ?? args[0] ?? null,
      ...(session && parsed ? { workspace_id: parsed.params.workspace_id, session_id: parsed.params.session_id } : {}),
      ...(handle ? { handle } : {}), error: { code: error.code || "request_failed", message: error.message,
        retryable: error.retryable === true,
        ...(error.action_outcome ? { action_outcome: error.action_outcome, retry_safe: error.retry_safe === true } : {}) } })}\n`);
    return error.code === "invalid_request" ? 2 : 1;
  } finally { peer?.close(); }
}

if (process.argv[1]) {
  let entryHref;
  try { entryHref = pathToFileURL(realpathSync(process.argv[1])).href; } catch { entryHref = pathToFileURL(process.argv[1]).href; }
  if (import.meta.url === entryHref) process.exitCode = await runDelegationCli(process.argv.slice(2));
}
