import test from "node:test";
import assert from "node:assert/strict";
import { recoverSessionCatalog } from "../../../apps/agent/runtime/backend.mjs";

test("recoverSessionCatalog degrades cleanly on catalog failure and records summary.id on session error", async () => {
  const degraded = await recoverSessionCatalog({
    sessions: [],
    workspaceCatalog: { list: async () => { throw Object.assign(new Error("catalog broken"), { code: "catalog_err" }); } },
    openSession: async () => {},
    isClosed: () => false,
  });
  assert.equal(degraded.state, "degraded");
  assert.equal(degraded.failures.length, 1);
  assert.equal(degraded.failures[0].code, "catalog_err");

  const sessionFail = await recoverSessionCatalog({
    sessions: [{ workspaceId: "ws-1", id: "sess-1" }],
    workspaceCatalog: { list: async () => [{ workspace_id: "ws-1" }] },
    openSession: async () => { throw Object.assign(new Error("boom"), { code: "open_failed" }); },
    isClosed: () => false,
  });
  assert.equal(sessionFail.state, "degraded");
  assert.equal(sessionFail.failures[0].workspace_id, "ws-1");
  assert.equal(sessionFail.failures[0].session_id, "sess-1");
});
