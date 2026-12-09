import { randomUUID } from "node:crypto";
import { lstatSync } from "node:fs";
import { resolve } from "node:path";
import { setTimeout as delay } from "node:timers/promises";
import { formatTerminalFailure } from "../terminal/errors.mjs";
import { runTerminalSessions } from "../terminal/session.mjs";
import { subscribeMonitor } from "../terminal/status/monitor.mjs";
import { connectHost } from "../transport/host-client.mjs";
import { runClientTui } from "../terminal/tui.mjs";

function parse(values) {
  const command = { prompt: undefined, json: false };
  const text = [];
  for (let index = 0; index < values.length; index++) {
    const value = values[index];
    if (["--connect", "--session-id", "--prompt"].includes(value)) {
      const argument = values[++index];
      if (!argument) throw new Error(`${value} requires a value`);
      command[{ "--connect": "connect", "--session-id": "sessionId", "--prompt": "prompt" }[value]] = argument;
    } else if (value === "--json") command.json = true;
    else if (value === "--print" || value === "-p") command.print = true;
    else if (value === "--") text.push(...values.slice(index + 1)), index = values.length;
    else if (value.startsWith("-")) throw new Error(`Unsupported terminal option: ${value}`);
    else text.push(value);
  }
  if (text.length) command.prompt = [command.prompt, ...text].filter(Boolean).join(" ");
  return command;
}

async function printClient(command, request, workspaceId) {
  const scope = { workspace_id: workspaceId, session_id: command.sessionId };
  if (command.prompt === undefined) {
    const result = await request("session/read", scope);
    console.log(command.json ? JSON.stringify(result) : `${workspaceId}\t${command.sessionId}\tattached`);
    return;
  }
  const id = randomUUID();
  let receipt;
  try { receipt = await request("input/send", { ...scope, request_id: id, client_message_id: id,
    text: command.prompt, source: "terminal", mode: "auto" }); }
  catch (error) {
    receipt = await request("input/status", { ...scope, client_message_id: id });
    if (!receipt.accepted) throw error;
  }
  if (!receipt.accepted) throw new Error(receipt.error?.message || "Input rejected");
  while (receipt.accepted && ["queued", "running"].includes(receipt.state)) {
    await delay(100);
    receipt = await request("input/status", { ...scope, client_message_id: id });
  }
  if (!receipt.accepted) throw new Error(receipt.error?.message || `Input status unavailable (${receipt.state || "unknown"})`);
  if (!["completed", "failed"].includes(receipt.state)) throw new Error(receipt.error?.message || `Unexpected input state: ${receipt.state}`);
  const startEntry = receipt.submission?.entry;
  const answerEntry = receipt.submission?.answer;
  const answers = new Map();
  if (Number.isSafeInteger(startEntry) && (receipt.state === "completed" || Number.isSafeInteger(answerEntry))) {
    let cursor;
    do {
      const page = await request("session/query", { ...scope, query: "messages", args: { after_entry: startEntry, ...(cursor ? { cursor } : {}) } });
      for (const message of page.messages) {
        if (message.entry_id <= (answerEntry ?? Number.POSITIVE_INFINITY)) {
          answers.set(message.entry_id, (answers.get(message.entry_id) || "") + message.text);
        }
      }
      cursor = page.next_cursor;
      if (Number.isSafeInteger(answerEntry) && page.last_entry >= answerEntry) break;
    } while (cursor);
  }
  const text = [...answers.values()].join("\n");
  console.log(command.json ? JSON.stringify({ ...receipt, text }) : text);
  if (receipt.state === "failed") throw new Error(receipt.error?.message || "Input failed");
}

try {
  const command = parse(process.argv.slice(2));
  const workspaceId = process.env.CORAGENT_WORKSPACE_ID;
  if (!command.sessionId || !workspaceId) throw new Error("Terminal requires a Host-selected workspace and session");
  const cwd = resolve(process.env.CORAGENT_SESSION_CWD || process.cwd());
  const info = lstatSync(cwd);
  if (!info.isDirectory() || info.isSymbolicLink()) throw new Error("Session cwd must be a regular directory");
  process.chdir(cwd);
  const socketPath = process.env.CORAGENT_HOST_SOCKET;
  if (!socketPath) throw new Error("Terminal requires CORAGENT_HOST_SOCKET");
  const connect = () => connectHost({ socketPath, expectedReleaseId: process.env.CORAGENT_HOST_RELEASE_ID || undefined });
  // Reuse one persistent Host RPC connection across polling and command calls
  // so SSH-proxied terminals do not spawn a new SSH process per RPC.
  let sharedPeer = null;
  let connectingPeer = null;
  const acquirePeer = () => {
    if (sharedPeer && !sharedPeer.isClosed?.()) return Promise.resolve(sharedPeer);
    if (!connectingPeer) {
      connectingPeer = connect().then((peer) => {
        sharedPeer = peer;
        peer.on("close", () => { if (sharedPeer === peer) sharedPeer = null; });
        return peer;
      }).finally(() => { connectingPeer = null; });
    }
    return connectingPeer;
  };
  const request = async (method, params) => (await acquirePeer()).request(method, params);
  request.subscribeMonitor = (workspaceId, sessionId, onChange, onError) => subscribeMonitor({ connect, workspaceId, sessionId, onChange, onError });
  try {
    if (command.print || command.prompt !== undefined || !process.stdin.isTTY || !process.stdout.isTTY) await printClient(command, request, workspaceId);
    else await runTerminalSessions({ command, workspaceId, request,
      createFacet: async session => session,
      run: (_selected, options) => runClientTui({ session: options.facetLoader, request, connect,
        sourceRoot: process.env.CORAGENT_PI_RUNTIME_ROOT }),
    });
  } finally {
    sharedPeer?.close();
    sharedPeer = null;
  }
} catch (error) {
  console.error(`Error: ${formatTerminalFailure(error, { installRoot: process.env.CORAGENT_INSTALL_ROOT,
    diagnosticFile: process.env.CORAGENT_DIAGNOSTIC_FILE })}`);
  process.exitCode = 1;
}
