import { messagePage } from "../../../apps/agent/runtime/message-page.mjs";
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { mkdtemp, rm } from "node:fs/promises";
import { createServer } from "node:net";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";
import { createDelegationClient, delegationHandle, normalizeRecoveringInputStatus } from "../../../apps/agent/delegation/client.mjs";
import { createRpcPeer, HOST_PROTOCOL } from "../../../apps/agent/transport/host-client.mjs";

const identity = { workspace_id: "research", request_id: "delegation-1" };
const failure = code => Object.assign(new Error(code), { code });

function fixture() {
  const calls = [], workspaces = new Map(), sessions = new Map(), inputs = new Map();
  const request = async (method, params) => {
    calls.push({ method, params });
    if (method === "workspace/list") return { workspaces: [...workspaces.values()] };
    if (method === "workspace/create") {
      workspaces.set(params.workspace_id, { workspace_id: params.workspace_id });
      return {};
    }
    if (method === "session/list") return { sessions: [...sessions.values()] };
    if (method === "session/create") {
      if (sessions.has(params.session_id)) throw failure("session_exists");
      sessions.set(params.session_id, { session_id: params.session_id });
      return {};
    }
    const key = `${params.session_id}/${params.client_message_id}`;
    if (method === "input/send") {
      const old = inputs.get(key);
      if (old && old.text !== params.text) throw failure("request_id_reused");
      const value = old || { text: params.text, accepted: true, state: "completed", client_message_id: params.client_message_id };
      inputs.set(key, value);
      return value;
    }
    if (method === "input/status") return inputs.get(key) || { accepted: false, state: "not_found" };
    if (method === "monitor/overview") return { task: { state: "waiting" }, execution: { state: "idle" } };
    if (method === "monitor/tasks") return { items: [{ user_task_id: "task-1", state: "waiting", revision: 4 }], next_cursor: "page-two" };
    if (method === "monitor/task/read") return { task: { user_task_id: "task-1", state: "waiting", revision: 4, progress: { summary: "Awaiting calculation", evidence_refs: ["reports/result.md"] } }, research: {}, session_job_ids: ["job-1"] };
    if (method === "session/query") {
      assert.equal(params.query, "messages");
      return messagePage([
      { id: 1, model: [{ role: "user", content: "private prompt" }] },
      { id: 2, model: [{ role: "assistant", content: [{ type: "thinking", thinking: "hidden" }, { type: "text", text: "First answer", offset: 0, complete: true }, { type: "toolCall", name: "bash" }] }] },
      { id: 3, model: [{ role: "toolResult", content: [{ type: "text", text: "tool output" }] }] },
      { id: 4, model: [{ role: "assistant", content: "Second answer" }] },
    ], params.args, params.session_id);
    }
    if (method === "monitor/task/cancel") throw failure("revision_conflict");
    throw new Error(`Unexpected method ${method}`);
  };
  return { calls, inputs, sessions, request, client: createDelegationClient(request) };
}

test("repeated submissions reuse one isolated session and reject changed content", async () => {
  const f = fixture();
  const first = await f.client.execute("submit", { ...identity, text: "Study A" });
  const retry = await createDelegationClient(f.request).execute("submit", { ...identity, text: "Study A" });
  assert.deepEqual(first.handle, retry.handle);
  assert.equal(f.sessions.size, 1);
  assert.equal(f.inputs.size, 1);
  assert.equal(f.calls.filter(call => call.method === "session/create").length, 1);
  await assert.rejects(f.client.execute("submit", { ...identity, text: "Study B" }), { code: "request_id_reused" });
  assert.notEqual(delegationHandle("other", identity.request_id).session_id, first.handle.session_id);
  assert.notEqual(delegationHandle(identity.workspace_id, "other").session_id, first.handle.session_id);
});

test("lost input response is recoverable by the same key without accepting different content", async () => {
  const f = fixture();
  let lose = true;
  const client = createDelegationClient(async (method, params) => {
    const result = await f.request(method, params);
    if (method === "input/send" && lose) { lose = false; throw failure("connection_closed"); }
    return result;
  });
  await assert.rejects(client.execute("submit", { ...identity, text: "Study A" }), { code: "connection_closed" });
  assert.equal((await client.execute("status", identity)).input.accepted, true);
  await assert.rejects(client.execute("submit", { ...identity, text: "Study B" }), { code: "request_id_reused" });
  await client.execute("submit", { ...identity, text: "Study A" });
  assert.equal(f.inputs.size, 1);
});

test("reply has its own durable identity and cannot create an unsubmitted delegation", async () => {
  const f = fixture();
  const reply = { ...identity, message_id: "clarification", text: "Use method A" };
  await assert.rejects(f.client.execute("reply", reply), { code: "delegation_not_submitted" });
  assert.equal(f.sessions.size, 0);
  await f.client.execute("submit", { ...identity, text: "Study A" });
  const response = await f.client.execute("reply", reply);
  await f.client.execute("reply", reply);
  assert.equal(f.inputs.size, 2);
  const status = await f.client.execute("status", { ...identity, message_id: "clarification" });
  assert.equal(status.input.client_message_id, response.input.client_message_id);
  await assert.rejects(f.client.execute("reply", { ...reply, text: "Use method B" }), { code: "request_id_reused" });
});

test("status preserves research waiting state after the input completes, with pagination", async () => {
  const f = fixture();
  await f.client.execute("submit", { ...identity, text: "Study A" });
  f.calls.length = 0;
  const status = await f.client.execute("status", { ...identity, cursor: "page-one", limit: 3 });
  assert.equal(status.input.state, "completed");
  assert.equal(status.overview.task.state, "waiting");
  assert.equal(status.tasks.next_cursor, "page-two");
  assert.deepEqual(f.calls.map(call => call.method), ["input/status", "monitor/overview", "monitor/tasks"]);
  assert.equal(f.calls.at(-1).params.cursor, "page-one");
  assert.equal(f.calls.at(-1).params.limit, 3);
});

test("result pages assistant text and exposes task evidence without claiming completion", async () => {
  const f = fixture();
  const page = await f.client.execute("result", { ...identity, limit: 1, task_id: "task-1" });
  assert.deepEqual(page.messages, [{ entry_id: 2, text: "First answer", offset: 0, complete: true }]);
  assert.equal(page.next_after_entry, 2);
  assert.equal(page.task_finished, false);
  assert.equal(page.task_succeeded, false);
  assert.deepEqual(page.task.progress.evidence_refs, ["reports/result.md"]);
  const rest = await f.client.execute("result", { ...identity, after_entry: page.next_after_entry });
  assert.deepEqual(rest.messages, [{ entry_id: 4, text: "Second answer", offset: 0, complete: true }]);
  assert.equal(rest.next_after_entry, null);
  assert.equal(rest.task_finished, null);
  assert.equal(rest.last_entry, 4);
});

test("cancel requires an explicit job policy and preserves optimistic revision errors", async () => {
  const f = fixture();
  const params = { ...identity, message_id: "cancel-1", task_id: "task-1", expected_revision: 3, jobs: "keep" };
  await assert.rejects(f.client.execute("cancel", { ...params, jobs: undefined }), { code: "invalid_request" });
  assert.equal(f.calls.length, 0);
  await assert.rejects(f.client.execute("cancel", params), { code: "revision_conflict" });
  assert.equal(f.calls.length, 1);
  assert.equal(f.calls[0].params.expected_revision, 3);
  assert.equal(f.calls[0].params.jobs, "keep");
});

test("invalid operations and irrelevant options fail before contacting Host", async () => {
  const f = fixture();
  for (const [operation, params] of [["unknown", identity], ["submit", { ...identity, text: " " }],
    ["status", { ...identity, limit: 101 }], ["result", { ...identity, after_entry: -1 }],
    ["status", { ...identity, text: "must not send" }], ["submit", { ...identity, text: "a", workspace_id: "../escape" }],
    ["submit", { ...identity, text: "a", workspace_id: "w".repeat(81) }], ["submit", null]]) {
    await assert.rejects(f.client.execute(operation, params), { code: "invalid_request" });
  }
  assert.equal(f.calls.length, 0);
});

test("workspace/create uncertainty reconciles via workspace/list without poisoning later delegations", async () => {
  const f = fixture();
  let failOnce = true;
  const client = createDelegationClient(async (method, params) => {
    const result = await f.request(method, params);
    if (method === "workspace/create" && failOnce) {
      failOnce = false;
      throw failure("request_uncertain");
    }
    return result;
  });
  const res = await client.execute("submit", { ...identity, text: "Study reconciled" });
  assert.equal(res.ok, true);
  // Second delegation in the same workspace skips workspace/create because workspace/list already shows it.
  const second = await client.execute("submit", { workspace_id: identity.workspace_id, request_id: "delegation-2", text: "Study 2" });
  assert.equal(second.ok, true);
  assert.equal(f.calls.filter(c => c.method === "workspace/create").length, 1);
});

test("CLI emits one JSON record, accepts stdin, returns errors and closes sockets", { timeout: 20_000 }, async t => {
  const root = await mkdtemp(join(tmpdir(), "delegate-"));
  const peers = new Set();
  const f = fixture();
  const server = createServer(socket => {
    const peer = createRpcPeer(socket, { onRequest: (method, params) => method === "initialize" ? { protocol: HOST_PROTOCOL } : f.request(method, params) });
    peers.add(peer);
    peer.on("close", () => peers.delete(peer));
  });
  t.after(async () => {
    for (const peer of peers) peer.close();
    await new Promise(resolve => server.close(resolve));
    await rm(root, { recursive: true, force: true });
  });
  const socket = join(root, "h.sock");
  await new Promise(resolve => server.listen(socket, resolve));
  async function invoke(operation, args = [], input = "") {
    const child = spawn(process.execPath, ["apps/agent/delegation/main.mjs", operation, "--workspace", "research",
      "--request-id", "delegation-1", "--socket-path", socket, ...args], { stdio: ["pipe", "pipe", "pipe"] });
    t.after(() => { if (child.exitCode === null) child.kill("SIGKILL"); });
    let stdout = "", stderr = "";
    child.stdout.on("data", chunk => { stdout += chunk; });
    child.stderr.on("data", chunk => { stderr += chunk; });
    child.stdin.end(input);
    const code = await new Promise((resolve, reject) => { child.once("error", reject); child.once("close", resolve); });
    assert.equal(stderr, "");
    assert.equal(stdout.trim().split("\n").length, 1);
    return { code, result: JSON.parse(stdout) };
  }
  const first = await invoke("submit", ["--stdin"], "Research\nwith Unicode: 科研");
  assert.equal(first.code, 0);
  assert.equal(first.result.input.text, "Research\nwith Unicode: 科研");
  const changed = await invoke("submit", ["--text", "different"]);
  assert.equal(changed.code, 1);
  assert.equal(changed.result.error.code, "request_id_reused");
  assert.deepEqual(changed.result.handle, first.result.handle);
  const invalid = await invoke("cancel", ["--jobs", "keep"]);
  assert.equal(invalid.code, 2);
  assert.equal(invalid.result.ok, false);
  assert.equal(peers.size, 0);
});

test("status normalizes request_blocked context_budget_exceeded during active or completed auto-compaction recovery", async () => {
  const blockedInput = {
    accepted: true,
    state: "failed",
    submission: { reason: "request_blocked", detail: "context_budget_exceeded: input estimate 57000, budget 55000, reserve 16384, window 500000" },
    error: { code: "request_blocked", message: "context_budget_exceeded: input estimate 57000, budget 55000" },
  };
  const recovering = normalizeRecoveringInputStatus(blockedInput, {
    execution: { state: "running" }, continuation: { state: "pending" }, task: { state: "active" },
  });
  assert.equal(recovering.state, "running");
  assert.equal(recovering.raw_state, "failed");
  assert.equal(recovering.recovery.active, true);
  assert.equal(recovering.recovery.reason, "context_compaction");

  const recovered = normalizeRecoveringInputStatus(blockedInput, {
    execution: { state: "idle" }, task: { state: "completed" },
  });
  assert.equal(recovered.state, "completed");
  assert.equal(recovered.recovery.recovered, true);

  const trulyFailed = normalizeRecoveringInputStatus(blockedInput, {
    execution: { state: "idle" }, task: { state: "blocked" },
  });
  assert.equal(trulyFailed.state, "failed");
  assert.equal(trulyFailed.recovery, undefined);

  const nonBudgetError = normalizeRecoveringInputStatus(
    { accepted: true, state: "failed", submission: { reason: "provider_error", detail: "503" } },
    { execution: { state: "running" }, task: { state: "active" } },
  );
  assert.equal(nonBudgetError.state, "failed");
});
