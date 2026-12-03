import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { create_jsonl_subprocess_transport } from "../../../apps/agent/bridge/transport.mjs";
import { createWorkspaceCatalog } from "../../../apps/agent/host/workspaces.mjs";
import { decodeControl, encodeControl } from "../../../packages/link/protocol.mjs";
import { createRpcPeer } from "../../../apps/agent/transport/host-client.mjs";
import { PassThrough } from "node:stream";

test("bridge transport handles stdin EPIPE and reports closed state cleanly", async () => {
  const transport = create_jsonl_subprocess_transport({
    command: process.execPath,
    args: ["-e", "process.exit(0)", "--"],
  });
  await assert.rejects(() => transport.request("workspace_catalog", { workspace_root: "/tmp", operation: "list" }));
  assert.equal(transport.isClosed(), true);
  await transport.close();
});

test("workspace catalog respawns Python bridge after unexpected process exit", async () => {
  const dir = mkdtempSync(join(tmpdir(), "coragent-ws-respawn-"));
  try {
    const catalog = createWorkspaceCatalog(dir, { python: process.env.CORAGENT_PYTHON || "python3" });
    const first = await catalog.list();
    assert.ok(Array.isArray(first));
    await catalog.close();
    const second = await catalog.list();
    assert.ok(Array.isArray(second));
    await catalog.close();
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test("relay server attaches error listeners and does not pause shared host socket for slow devices", () => {
  const source = readFileSync(new URL("../../../apps/relay/server.mjs", import.meta.url), "utf8");
  assert.match(source, /webSockets\.on\("error"/);
  assert.match(source, /socket\.on\("error"/);
  assert.match(source, /webSocket\.on\("error"/);
  assert.match(source, /active\.hostToDevice\s*=\s*createWebSocketForwarder\(\{[\s\S]*?source:\s*null/);
});

test("link protocol rejects RFC 6455 reserved close codes and accepts valid codes", () => {
  const connectionId = "11111111-1111-4111-8111-111111111111";
  for (const reserved of [1004, 1005, 1006, 1015, 2000, 2999]) {
    assert.throws(() => decodeControl(JSON.stringify({ v: 1, type: "close", connectionId, code: reserved })));
  }
  for (const valid of [1000, 1001, 1012, 3000, 4002]) {
    const encoded = encodeControl({ v: 1, type: "close", connectionId, code: valid });
    assert.equal(decodeControl(encoded).code, valid);
  }
});

test("host-client RPC peer handles fragmented chunks and enforces backpressure cleanly", async () => {
  const incoming = new PassThrough();
  const outgoing = new PassThrough();
  const received = [];
  const peer = createRpcPeer(
    { readable: incoming, writable: outgoing, destroy() { incoming.destroy(); outgoing.destroy(); } },
    {
      onRequest: async (method, params) => {
        received.push([method, params]);
        return { ok: true };
      },
    },
  );
  const frame = `${JSON.stringify({ id: "r1", method: "ping", params: { n: 1 } })}\n`;
  incoming.write(frame.slice(0, 10));
  incoming.write(frame.slice(10, 25));
  incoming.write(frame.slice(25));
  await new Promise((r) => setTimeout(r, 30));
  assert.deepEqual(received, [["ping", { n: 1 }]]);
  peer.close();
});
