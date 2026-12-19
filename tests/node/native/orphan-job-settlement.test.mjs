import assert from "node:assert/strict";
import test from "node:test";

import { createHostMonitor } from "../../../apps/agent/host/monitor/api.mjs";

test("Host operator orphan settlement validates identity and forwards an audited action", async () => {
  const calls = [];
  const monitor = createHostMonitor({
    workspace: async workspaceId => `/workspaces/${workspaceId}`,
    workspaceCatalog: {
      settleOrphan: async (workspaceId, params) => {
        calls.push({ workspaceId, params });
        return { job_id: params.job_id, settled: true };
      },
    },
  });
  const result = await monitor("monitor/job/settle-orphan", {
    workspace_id: "project-a", job_id: "job_1", request_id: "operator-1", reason: "dispatch owner retired",
  });
  assert.deepEqual(result, { job_id: "job_1", settled: true });
  assert.deepEqual(calls, [{ workspaceId: "project-a", params: {
    job_id: "job_1", request_id: "operator-1", reason: "dispatch owner retired",
  } }]);
  await assert.rejects(
    monitor("monitor/job/settle-orphan", { workspace_id: "project-a", job_id: "job_1", request_id: "operator-1", reason: " " }),
    { code: "invalid_params" },
  );
  await assert.rejects(
    monitor("monitor/job/settle-orphan", { workspace_id: "project-a", job_id: "job_1", request_id: "operator-1", reason: "ok", extra: true }),
    { code: "invalid_params" },
  );
});

