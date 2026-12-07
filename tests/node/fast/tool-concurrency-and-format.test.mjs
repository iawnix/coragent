import assert from "node:assert/strict";
import test from "node:test";
import { TOOL_CONTRACTS, formatToolJson, toolResult } from "../../../apps/agent/tools/shared.mjs";
import { wrapToolForHarness } from "../../../apps/agent/tools/envelope.mjs";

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
