import assert from "node:assert/strict";
import test from "node:test";
import { TOOL_CONTRACTS, formatToolJson, toolResult } from "../../../apps/agent/tools/shared.mjs";
import { wrapToolForHarness } from "../../../apps/agent/tools/envelope.mjs";
import { createJobTools, formatJobCollectResult, formatJobLogsResult, formatJobStartResult } from "../../../apps/agent/tools/jobs/tools.mjs";
import { formatTaskMutationResult, readTask } from "../../../apps/agent/tasks/read.mjs";
import { createResearchTools } from "../../../apps/agent/tools/research/tools.mjs";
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
      schema_version: "job-result/2",
      receipt_id: "job_result_9",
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
  assert.equal(parsed.result_receipt, undefined);
  assert.deepEqual(parsed.receipt_summary, { receipt_id: "job_result_9", collection_state: "complete", artifact_count: 13 });
  assert.equal(raw.result_receipt.schema_version, "job-result/2");
  assert.deepEqual(raw.result_receipt.artifact_refs, artifacts.map(a => a.artifact_id));
  assert.equal(raw.result_receipt.artifact_count, undefined);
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

test("formatTaskMutationResult and formatJobStartResult retain canonical field shapes while stripping bulky metadata", () => {
  const bigTask = {
    user_task_id: "task_1",
    revision: 5,
    state: "active",
    requirements_revision: 1,
    next_action: "Run TS opt",
    execution_target: { platform: "Com30", scheduler_entry: "qrun" },
    execution_selection: { target: { platform: "Com30", scheduler_entry: "qrun" }, executor: "qrun", selection_mode: "explicit" },
    execution_policy: { max_active_jobs: 4, max_total_submissions: 32 },
    execution_plan: { revision: 2, items: Array.from({ length: 10 }, (_, i) => ({ id: `it_${i}`, title: "x".repeat(400), completion: i < 3 ? {} : null })) },
    progress: { summary: "Finished IRC check", evidence_refs: ["result_1"], at: "2026-12-13T00:00:00Z" },
    research: { entry_node_ids: ["node_1"], focus_node_ids: ["node_1"] },
    sources: [{ submission_id: "1", text: "y".repeat(2000) }],
    audit: Array.from({ length: 30 }, (_, i) => ({ action: "progress", reason: "z".repeat(200), revision: i })),
  };
  const compactTaskText = formatTaskMutationResult(readTask(bigTask, {}), "select_execution_item");
  assert.ok(compactTaskText.length < 500, `expected compact task receipt, got ${compactTaskText.length}`);
  const parsedTask = JSON.parse(compactTaskText);
  assert.equal(parsedTask.user_task_id, "task_1");
  assert.equal(parsedTask.revision, 5);
  assert.equal(parsedTask.execution_plan, undefined);
  assert.equal(parsedTask.execution_policy, undefined);
  assert.equal(parsedTask.execution_selection, undefined);
  assert.equal(parsedTask.progress, undefined);
  assert.equal(parsedTask.read_more, undefined);
  assert.equal(parsedTask.audit, undefined);
  assert.equal(parsedTask.sources, undefined);
  assert.equal(parsedTask.action, undefined);

  // bind_execution and refine echo Core-resolved execution_selection + execution_policy
  for (const act of ["bind_execution", "refine"]) {
    const parsed = JSON.parse(formatTaskMutationResult(readTask(bigTask, {}), act));
    assert.deepEqual(parsed.execution_selection, bigTask.execution_selection);
    assert.deepEqual(parsed.execution_policy, bigTask.execution_policy);
    assert.equal(parsed.execution_plan, undefined);
  }

  // set_execution_plan echoes Core-resolved execution_plan, and carries read_more when oversized
  const planParsed = JSON.parse(formatTaskMutationResult(readTask(bigTask, {}), "set_execution_plan"));
  assert.equal(planParsed.execution_plan.revision, 2);
  assert.equal(planParsed.execution_plan.items.length, 10);
  assert.deepEqual(planParsed.execution_policy, bigTask.execution_policy);

  const hugePlanTask = {
    ...bigTask,
    execution_plan: { revision: 3, items: Array.from({ length: 80 }, (_, i) => ({ id: `it_${i}`, title: "p".repeat(500) })) },
  };
  const boundedHugePlan = readTask(hugePlanTask, {});
  const hugePlanParsed = JSON.parse(formatTaskMutationResult(boundedHugePlan, "set_execution_plan"));
  assert.equal(hugePlanParsed.execution_plan, undefined);
  assert.ok(hugePlanParsed.read_more?.execution_plan?.expected_digest);
  assert.equal(hugePlanParsed.read_more?.audit, undefined);

  // set_research confirms cleared empty bindings; progress and propose_completion echo their mutated fields
  const clearedResearch = JSON.parse(formatTaskMutationResult(
    readTask({ ...bigTask, research: { entry_node_ids: [], focus_node_ids: [] } }, {}),
    "set_research",
  ));
  assert.deepEqual(clearedResearch.research, { entry_node_ids: [], focus_node_ids: [] });

  const progressParsed = JSON.parse(formatTaskMutationResult(readTask(bigTask, {}), "progress"));
  assert.deepEqual(progressParsed.progress, bigTask.progress);

  const partialParsed = JSON.parse(formatTaskMutationResult(
    readTask({ ...bigTask, state: "completing", completion_outcome: "partial", completion_stop_basis: { kind: "user_requested", source_submission_ids: ["2"] } }, {}),
    "propose_completion",
  ));
  assert.equal(partialParsed.completion_outcome, "partial");
  assert.deepEqual(partialParsed.completion_stop_basis, { kind: "user_requested", source_submission_ids: ["2"] });

  // apply_user_control preserves { task, jobs_policy } canonical shape without leaking audit[]
  const wrappedText = formatTaskMutationResult({ task: readTask({ ...bigTask, state: "paused" }, {}), jobs_policy: "keep" }, "apply_user_control");
  const parsedWrapped = JSON.parse(wrappedText);
  assert.equal(parsedWrapped.task.state, "paused");
  assert.equal(parsedWrapped.jobs_policy, "keep");
  assert.equal(parsedWrapped.task.audit, undefined);

  const bigJob = {
    job_id: "job_7",
    platform: "Com30/qrun",
    prepared_ref: "prepared_7",
    cwd: "/ws/runs/jobs/job_7",
    submitted_at: "2026-12-13T00:00:00Z",
    pid: null,
    workspace_id: "ws_1",
    command: ["/bin/bash", "-c", "x".repeat(4000)],
    metadata: {
      work_id: "ts_opt_1",
      scheduler_id: "42",
      resources_sha256: Object.fromEntries(Array.from({ length: 40 }, (_, i) => [`file_${i}`, "a".repeat(64)])),
      execution_environment: { PATH: "p".repeat(1500) },
      execution_binding: { bin: "b".repeat(1000) },
    },
  };
  const compactJobText = formatJobStartResult(bigJob);
  assert.ok(compactJobText.length < 500, `expected compact job_start receipt, got ${compactJobText.length}`);
  const parsedJob = JSON.parse(compactJobText);
  assert.equal(parsedJob.job_id, "job_7");
  assert.equal(parsedJob.metadata.scheduler_id, "42");
  assert.equal(parsedJob.metadata.work_id, "ts_opt_1");
  assert.equal(parsedJob.metadata.resources_sha256, undefined);
  assert.equal(parsedJob.metadata.execution_environment, undefined);
  assert.equal(parsedJob.command, undefined);

  // JobAdmissionDeferred and JobDuplicate (non-receipt variants) pass through intact
  const deferred = {
    accepted: false,
    code: "execution_task_capacity_reached",
    scope: "task",
    used: 4,
    limit: 4,
    job_ids: ["job_1", "job_2", "job_3", "job_4"],
    retryable: true,
    recovery: "Wait for an active Job to finish.",
  };
  assert.deepEqual(JSON.parse(formatJobStartResult(deferred)), deferred);

  const duplicate = {
    accepted: false,
    code: "duplicate_execution",
    job_id: "job_1",
    execution_fingerprint: "sha256:abc",
    recovery: "Inspect job_1 or pass repeat.",
  };
  assert.deepEqual(JSON.parse(formatJobStartResult(duplicate)), duplicate);
});

test("research write tools omit bulky workspace relations from model text while preserving details.result", async () => {
  const raw = {
    accepted: true,
    ref: "rec_5",
    read_basis: "read_" + "a".repeat(64),
    node: { id: "node_1", revision: 2, status: "open" },
    relations: Array.from({ length: 40 }, (_, i) => ({ id: `link_${i}`, source: "node_1", target: `node_${i + 2}`, kind: "part_of" })),
  };
  const tools = createResearchTools({
    commandBridge: { async execute_command(cmd) { return cmd === "research_observe" ? { ok: true } : raw; } },
  });
  const updateTool = tools.find(t => t.name === "research_update");
  const out = await updateTool.execute(
    { node_id: "node_1", note: "Observed convergence" },
    { callId: "c1", coragent: { workspace_root: "/tmp/ws", session_id: "s1", operation_id: "op1", principal: "root_agent" } },
  );
  const textParsed = JSON.parse(out.content[0].text);
  assert.equal(textParsed.relations, undefined);
  assert.equal(textParsed.relations_omitted, 40);
  assert.equal(out.details.result.relations.length, 40);
});

test("job_status polling guidance tells already-waiting tasks to end the turn instead of repeating wait", async () => {
  const ctx = { callId: "c1", coragent: { workspace_root: "/tmp/ws", session_id: "s1", operation_id: "op1", principal: "root_agent" } };
  const runningResult = { job_id: "job_2", state: "running", platform: "colab/qrun" };
  let waited = [];
  const tools = createJobTools({
    commandBridge: { async execute_command() { return runningResult; } },
    getWaitedJobIds: async () => waited,
  });
  const statusTool = tools.find(t => t.name === "job_status");

  const first = JSON.parse((await statusTool.execute({ job_id: "job_2" }, ctx)).content[0].text);
  assert.match(first.polling.guidance, /task_update action=wait/);

  waited = ["job_2"];
  const second = JSON.parse((await statusTool.execute({ job_id: "job_2" }, ctx)).content[0].text);
  assert.match(second.polling.guidance, /already waiting/i);
  assert.match(second.polling.guidance, /Do not call job_status or task_update\(wait\) again/i);
});

test("formatJobLogsResult emits compact metadata header plus unescaped verbatim log text", async () => {
  const raw = {
    job_id: "job_5",
    platform: "colab/qrun",
    stream: "stderr",
    source: "staged",
    available: true,
    text: 'Step 1\nTraceback:\n  ValueError: "bad shape"\n',
    offset: 4096,
    size_bytes: 8192,
    identity: "1:42",
    reset: false,
    truncated: true,
    eof: true,
    state: "failed",
    finished: true,
  };
  const formatted = formatJobLogsResult(raw);
  const newline = formatted.indexOf("\n");
  assert.ok(newline > 0);
  const header = JSON.parse(formatted.slice(0, newline));
  const body = formatted.slice(newline + 1);
  assert.equal(header.job_id, "job_5");
  assert.equal(header.offset, 4096);
  assert.equal(header.truncated, true);
  assert.equal(header.text, undefined);
  assert.equal(body, raw.text);
  assert.ok(!body.includes("\\n"), "log newlines must not be JSON-escaped");

  const empty = formatJobLogsResult({ ...raw, text: "", available: false });
  assert.equal(empty.includes("\n"), false);
  assert.equal(JSON.parse(empty).available, false);

  const tools = createJobTools({ commandBridge: { async execute_command() { return raw; } } });
  const logsTool = tools.find(t => t.name === "job_logs");
  assert.match(logsTool.parameters.properties.limit.description, /default 4096/);
  const out = await logsTool.execute(
    { job_id: "job_5", stream: "stderr" },
    { callId: "c2", coragent: { workspace_root: "/tmp/ws", session_id: "s1", operation_id: "op1", principal: "root_agent" } },
  );
  assert.equal(out.content[0].text, formatted);
  assert.deepEqual(out.details.result, raw);
});

test("job_collect preserves the full index and local base when files exceed the inline limit", () => {
  const output_dir = "/project/runs/jobs/job_1", artifact_index = "/project/operations/result-files/job_result_1.json";
  const artifacts = Array.from({ length: 70 }, (_, i) => ({ artifact_id: `art_${i + 1}`, size_bytes: i,
    provenance: { job_id: "job_1", source_path: `runs/jobs/job_1/nested/results/${i}.out` } }));
  const result_receipt = { schema_version: "job-result/2", receipt_id: "job_result_1",
    collection_state: "partial", artifact_refs: artifacts.map(row => row.artifact_id) };
  const visible = JSON.parse(formatJobCollectResult({ job_id: "job_1", artifacts, output_dir, artifact_index, result_receipt }));
  assert.equal(visible.receipt_summary.artifact_count, 70);
  assert.equal(visible.receipt_summary.collection_state, "partial");
  assert.equal(visible.artifacts.length, 64);
  assert.equal(visible.omitted_artifact_count, 6);
  assert.equal(visible.artifacts[0].path, "nested/results/0.out");
  assert.equal(visible.output_dir, output_dir);
  assert.equal(visible.artifact_index, artifact_index);
});

test("prepared job_start diagnoses conflicting fields before Pi validation without mutating requests", () => {
  const tools = createJobTools({ commandBridge: { execute_command: () => assert.fail("unexpected transport") } });
  const start = wrapToolForHarness(tools.find(t => t.name === "job_start"));
  const file = { node_id: "node_1", request_file: "private.json", request_sha256: "a".repeat(64) };
  const ref = { node_id: "node_1", prepared_ref: "prepared_1" };
  for (const extra of ["outputs", "execution_target", "work_id", "request_id", "command", "submission",
    "summary", "backend", "resources", "execution_argv", "input_roles", "resource_file_count"]) {
    for (const base of [file, ref]) {
      const args = Object.freeze({ ...base, [extra]: "sensitive-value" });
      assert.throws(() => start.prepareArguments(args), error => {
        assert.match(error.message, new RegExp("Conflicting fields: " + extra));
        assert.doesNotMatch(error.message, /sensitive-value|private.json/);
        return true;
      });
    }
  }
  const mixed = Object.freeze({ ...file, work_id: "private-work", backend: "private-backend",
    summary: { command: "private-command" }, resources: { cpus: 9876 } });
  assert.throws(() => start.prepareArguments(mixed), error => {
    for (const key of ["work_id", "backend", "summary", "resources"]) assert.ok(error.message.includes(key));
    assert.doesNotMatch(error.message, /private|9876/);
    return true;
  });
  assert.throws(() => start.prepareArguments({ request_file: "f" }), /Missing.*node_id, request_sha256/);
  assert.throws(() => start.prepareArguments({ ...file, ...ref }), /Conflicting fields: prepared_ref/);
  for (const args of [file, { ...file, timeout_seconds: 60, repeat: { predecessor_job_id: "job_1", reason: "retry", budget: "one" } },
    ref, { node_id: "node_1", command: ["true"] }, { validator_id: "check" }]) {
    assert.equal(start.prepareArguments(args), args);
  }
  assert.equal(start.replay, "unsafe");
});
