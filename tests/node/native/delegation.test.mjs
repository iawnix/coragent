import assert from "node:assert/strict";
import test from "node:test";
import { createServer } from "node:http";
import { mkdir, mkdtemp, rm, writeFile } from "node:fs/promises";
import { join, resolve } from "node:path";
import { setTimeout as delay } from "node:timers/promises";
import { createCoRAgentHarnessBackend } from "../../../apps/agent/runtime/backend.mjs";
import { startCoRAgentHost } from "../../../apps/agent/host/server.mjs";
import { connectHost } from "../../../apps/agent/transport/host-client.mjs";
import { createDelegationClient } from "../../../apps/agent/delegation/client.mjs";
import { runDelegationCli } from "../../../apps/agent/delegation/main.mjs";
import { TEST_ROOT, TEST_SOCKET_ROOT, managedPython, pinnedPiSource } from "./test-environment.mjs";

test("delegation survives Host/Worker restart and deduplicates real Pi inputs", { timeout: 90_000 }, async () => {
  const root = await mkdtemp(join(TEST_ROOT, "delegation-"));
  const socketRoot = await mkdtemp(join(TEST_SOCKET_ROOT, "d-"));
  const saved = { ...process.env };
  let host, backend, peer, calls = 0;
  let answer = "Deterministic answer";
  const model = createServer((req, res) => {
    req.resume();
    req.on("end", () => {
      calls++;
      if (answer === null) return; // Hold the model turn until the client interrupts it.
      res.writeHead(200, { "content-type": "text/event-stream" });
      for (const [delta, finish_reason] of [[{ role: "assistant", content: answer }, null], [{}, "stop"]]) {
        res.write(`data: ${JSON.stringify({ id: "fixture", object: "chat.completion.chunk", created: 1, model: "fixture", choices: [{ index: 0, delta, finish_reason }] })}\n\n`);
      }
      res.end("data: [DONE]\n\n");
    });
  });
  try {
    await new Promise(resolve => model.listen(0, "127.0.0.1", resolve));
    const agentDir = join(root, "agent"), workspaceRoot = join(root, "workspaces");
    await mkdir(agentDir); await mkdir(workspaceRoot);
    Object.assign(process.env, { PI_CODING_AGENT_DIR: agentDir, PI_AGENT_DIR: agentDir,
      CORAGENT_PYTHON: managedPython(), PYTHONDONTWRITEBYTECODE: "1" });
    await writeFile(join(agentDir, "models.json"), JSON.stringify({ providers: { fixture: {
      baseUrl: `http://127.0.0.1:${model.address().port}/v1`, apiKey: "fixture-only", api: "openai-completions",
      models: [{ id: "fixture", name: "Fixture", reasoning: false, input: ["text"],
        cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 }, contextWindow: 200000, maxTokens: 4096 }],
    } } }));
    const options = { sourceRoot: pinnedPiSource(), packageRoot: resolve(process.cwd()), workspaceRoot,
      serverDirectory: socketRoot, sessionDir: join(root, "sessions"), stateRoot: join(root, "state"),
      model: { provider: "fixture", id: "fixture" } };
    async function start() {
      backend = await createCoRAgentHarnessBackend(options);
      host = await startCoRAgentHost({ socketPath: join(socketRoot, "h.sock"), workspaceRoot,
        stateRoot: options.stateRoot, sessionBackend: backend, monitorPollMs: 0 });
      peer = await connectHost({ socketPath: host.socketPath });
      return createDelegationClient((method, params) => peer.request(method, params));
    }
    let client = await start();
    const identity = { workspace_id: "delegation", request_id: "question-1" };
    async function completed(messageId) {
      const deadline = Date.now() + 20_000;
      while (true) {
        const state = await client.execute("status", { ...identity, ...(messageId ? { message_id: messageId } : {}) });
        if (state.input.state === "completed") return state;
        assert.notEqual(state.input.state, "failed");
        assert.ok(Date.now() < deadline, "Input must complete");
        await delay(50);
      }
    }
    const first = await client.execute("submit", { ...identity, text: "What is two plus two?" });
    assert.equal(first.input.accepted, true);
    const status = await completed();
    assert.equal(status.tasks.items.length, 0);
    const result = await client.execute("result", identity);
    assert.match(result.messages.map(message => message.text).join("\n"), /Deterministic answer/);
    assert.equal(result.task_finished, null);
    assert.equal(calls, 1);
    peer.close(); await host.close(); host = null;
    client = await start();
    const retry = await client.execute("submit", { ...identity, text: "What is two plus two?" });
    assert.equal(retry.input.operation_id, first.input.operation_id);
    assert.deepEqual(retry.handle, first.handle);
    await assert.rejects(client.execute("submit", { ...identity, text: "Different request" }), { code: "request_id_reused" });
    answer = "Paged answer 🙂".repeat(60_000);
    const reply = { ...identity, message_id: "clarification", text: "Explain your answer." };
    await client.execute("reply", reply);
    await completed("clarification");
    await client.execute("reply", reply);
    assert.equal(calls, 2);
    let cursor, pages = 0;
    const chunks = [];
    do {
      const page = await client.execute("result", { ...identity, after_entry: result.last_entry,
        ...(cursor ? { cursor } : {}) });
      chunks.push(...page.messages.map(message => message.text));
      cursor = page.next_cursor;
      pages++;
    } while (cursor);
    assert.ok(pages > 1);
    assert.equal(chunks.join(""), answer);
    assert.equal((await peer.request("session/list", { workspace_id: identity.workspace_id })).sessions.length, 1);

    // A session opened by the TUI has no delegation submission receipt.
    answer = null;
    await exerciseSessionCli(peer, host.socketPath, backend, identity.workspace_id);
  } finally {
    peer?.close();
    if (host) await host.close();
    else await backend?.close();
    model.closeAllConnections();
    await new Promise(resolve => model.close(resolve));
    for (const key of Object.keys(process.env)) if (!(key in saved)) delete process.env[key];
    Object.assign(process.env, saved);
    await rm(root, { recursive: true, force: true });
    await rm(socketRoot, { recursive: true, force: true });
  }
});

async function exerciseSessionCli(peer, socketPath, backend, workspace_id) {
  const session_id = "history-1";
  const scope = { workspace_id, session_id };
  await peer.request("session/create", { ...scope, request_id: "open-history" });
  await peer.request("session/detach", scope);
  await backend.hibernateIdleWorkers({ force: true });
  const cli = async (operation, flags = [], expectedExit = 0, target = session_id) => {
    let output = "";
    const code = await runDelegationCli(["session", operation, "--socket-path", socketPath,
      "--workspace", workspace_id, "--session-id", target, ...flags], { stdout: { write(s) { output += s; } } });
    const result = JSON.parse(output);
    assert.equal(code, expectedExit, result.error?.message);
    return result;
  };
  const fleet = await createDelegationClient((m, p) => peer.request(m, p)).execute("list", { workspace_ids: [workspace_id] });
  assert.ok(fleet.workspaces[0].sessions.some(s => s.session_id === session_id && s.hibernated));
  assert.equal((await cli("status")).hibernated, true);
  assert.equal((await cli("status")).online, false);
  const send = ["--message-id", "probe", "--text", "Wait for instructions"];
  assert.equal((await cli("send", send, 1, "absent")).error.code, "session_not_found");
  assert.equal((await cli("status", [], 1, "absent")).error.code, "session_not_found");
  const lookup = () => cli("receipt", ["--message-id", "probe"]);
  assert.equal((await lookup()).receipt.state, "not_found");
  assert.equal((await cli("status")).hibernated, true);
  const { receipt } = await cli("send", send);
  assert.equal((await lookup()).receipt.operation_id, receipt.operation_id);
  assert.equal((await cli("send", send)).receipt.operation_id, receipt.operation_id);
  assert.equal((await cli("send", [...send.slice(0, -1), "different"], 1)).error.code, "request_id_reused");
  const waitTurn = async id => {
    const deadline = Date.now() + 10_000;
    while ((await cli("status")).turn_id !== id) {
      assert.ok(Date.now() < deadline, "Expected turn was not observed");
      await delay(50);
    }
  };
  const interrupt = (id, key) => ["--turn-id", id, "--request-id", key];
  await waitTurn(receipt.operation_id);
  await cli("interrupt", interrupt(receipt.operation_id, "stop-1"));
  await waitTurn(null);
  const next = await cli("send", ["--message-id", "again", "--text", "Continue"]);
  await waitTurn(next.receipt.operation_id);
  assert.equal((await cli("interrupt", interrupt(receipt.operation_id, "stale"), 1)).error.code, "turn_not_active");
  assert.equal((await cli("status")).turn_id, next.receipt.operation_id);
  assert.equal((await cli("interrupt", interrupt(next.receipt.operation_id, "stop-2"))).receipt.accepted, true);
  await waitTurn(null);
}
