import assert from "node:assert/strict";
import test from "node:test";
import { TOOL_CONTRACTS, formatToolJson, toolResult } from "../../../apps/agent/tools/shared.mjs";
import { wrapToolForHarness } from "../../../apps/agent/tools/envelope.mjs";
import { formatJobCollectResult } from "../../../apps/agent/tools/jobs/tools.mjs";
import { contextPolicy } from "../../../apps/agent/context/manager.mjs";

test("formatToolJson keeps small payloads readable and compacts large payloads", () => {
  const small = { ok: true, id: "job_1" };
  const smallText = formatToolJson(small);
  assert.ok(smallText.includes("\n"), "small payloads stay pretty-printed");
  assert.deepEqual(JSON.parse(smallText), small);

  const large = { artifacts: Array.from({ length: 40 }, (_, i) => ({ artifact_id: `art_${i}`, sha256: "a".repeat(64) })) };
  const largeText = formatToolJson(large);
  assert.equal(largeText.includes("\n"), false, "large payloads use compact JSON to reduce token bloat");
  assert.deepEqual(JSON.parse(largeText), large);
  assert.equal(toolResult(large).content[0].text, largeText);
});

test("wrapToolForHarness preserves parallel executionMode on read-only tools and job_start only", () => {
  const parallelExpected = [
    "task_read", "research_read", "research_search",
    "job_status", "job_logs", "job_platforms", "job_resources",
    "artifact_read", "job_start",
  ];
  const sequentialExpected = [
    "task_begin", "task_update",
    "research_create", "research_update", "research_result",
    "job_collect", "job_cancel", "job_probe", "job_reconcile",
    "artifact_register", "artifact_create",
  ];

  for (const name of parallelExpected) {
    const wrapped = wrapToolForHarness({ ...TOOL_CONTRACTS[name], async execute() { return { content: [] }; } });
    assert.equal(wrapped.executionMode, "parallel", `${name} must preserve executionMode=parallel`);
  }
  for (const name of sequentialExpected) {
    const wrapped = wrapToolForHarness({ ...TOOL_CONTRACTS[name], async execute() { return { content: [] }; } });
    assert.equal(wrapped.executionMode, "sequential", `${name} must remain executionMode=sequential`);
  }
  assert.equal(TOOL_CONTRACTS.job_start.replay, "never");
});

test("formatJobCollectResult emits one consistent compact schema for both small and large collections", () => {
  const small = {
    job_id: "job_1",
    artifacts: [{ artifact_id: "art_1", location: "/ws/artifacts/art_1/payload", size_bytes: 10, provenance: { job_id: "job_1", source_path: "runs/jobs/job_1/a.bin" } }],
  };
  const smallParsed = JSON.parse(formatJobCollectResult(small));
  assert.equal(smallParsed.job_id, "job_1");
  assert.deepEqual(smallParsed.artifacts, [{ artifact_id: "art_1", path: "a.bin", size_bytes: 10 }]);
  assert.deepEqual(smallParsed.shared_provenance, { job_id: "job_1" });

  const artifacts = [
    ...Array.from({ length: 12 }, (_, i) => ({
      artifact_id: `art_${i + 1}`,
      location: `/very/long/workspace/path/live-ws/artifacts/art_${i + 1}/payload`,
      media_type: "application/octet-stream",
      sha256: "b".repeat(64),
      size_bytes: 100 + i,
      provenance: { job_id: "job_9", node_id: "node_2", node_revision: 3, source_path: `runs/jobs/job_9/sub/deep/file_${i + 1}.dat` },
    })),
    {
      artifact_id: "art_99",
      location: "/very/long/workspace/path/live-ws/artifacts/art_99/payload",
      media_type: "application/octet-stream",
      sha256: "c".repeat(64),
      size_bytes: 42,
      provenance: { job_id: "job_9", node_id: "node_2", node_revision: 3, source_path: "runs/jobs/job_9/top.out" },
    },
  ];
  const raw = {
    job_id: "job_9",
    status: { state: "succeeded", exit_code: 0 },
    outputs: [{ path: "missing.bin", required: false, exists: false }],
    output_validation: { complete: true, errors: [] },
    artifacts,
    result_receipt: {
      receipt_id: "res_9",
      collection_state: "complete",
      artifact_refs: artifacts.map(a => a.artifact_id),
    },
  };
  const compactedText = formatJobCollectResult(raw);
  const rawText = JSON.stringify(raw);
  assert.ok(compactedText.length < rawText.length * 0.4, `expected >60% shrinkage, got ${compactedText.length} vs ${rawText.length}`);
  const parsed = JSON.parse(compactedText);
  assert.equal(parsed.job_id, "job_9");
  assert.deepEqual(parsed.shared_provenance, { job_id: "job_9", node_id: "node_2", node_revision: 3 });
  assert.equal(parsed.result_receipt.artifact_count, 13);
  assert.equal(parsed.result_receipt.artifact_refs, undefined);
  assert.equal(parsed.artifacts[0].artifact_id, "art_99", "shallower paths sort before deeply nested paths without extension bias");
  assert.equal(parsed.artifacts[0].path, "top.out");
  assert.equal(parsed.artifacts.length, 13);
  assert.deepEqual(parsed.missing_outputs, [{ path: "missing.bin", required: false }]);
});

test("contextPolicy tightens keepRecentTokens on low budgets while preserving standard headroom above 40k", () => {
  const tight = contextPolicy({}, "28000");
  assert.equal(tight.compaction.maxInputTokens, 28000);
  assert.equal(tight.compaction.keepRecentTokens, 7000);

  const normal = contextPolicy({}, "60000");
  assert.equal(normal.compaction.maxInputTokens, 60000);
  assert.equal(normal.compaction.keepRecentTokens, 20000);
});
