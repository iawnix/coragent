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
