import test from "node:test";
import assert from "node:assert/strict";
import { resolveExecutionPolicy, resolveExecutionPlan as resolvePlan, executionItemContext, projectExecutionPlan,
  resolveTaskExecution, executionLimits, validateExecutionLimits, hasPendingExecutionWork, pendingExecutionWork } from "../../../apps/agent/tasks/execution-plan.mjs";

const selection = platform => ({ target: { platform, scheduler_entry: "main" }, executor: "qrun",
  route_digest: "sha256:" + "a".repeat(64), selection_mode: "explicit" });
const kernel = { async execute_command(command, params) {
  assert.equal(command, "job_resolve_target");
  return selection(params.target.platform);
} };
const policy = { selections: [selection("FEDCluster"), selection("Com30")], max_in_flight: 2, max_attempts: 10 };
const resolveExecutionPlan = (kernel, draft, policy, previous, jobs) => resolvePlan(kernel, draft, policy, previous, jobs,
  { workflow_policy: "research-evidence/1" });
const item = (id, platform, depends_on = []) => ({ id, work_id: id, target: { platform }, depends_on,
  resources: { cpus: 2, memory_mb: 1024 } });

test("new tasks have no hidden task caps and existing numeric policies survive refinement", async () => {
  const initial = await resolveExecutionPolicy(kernel, undefined, selection("Com30"), []);
  assert.deepEqual(executionLimits(initial), { max_in_flight: null, max_attempts: null, max_retries_per_work: null });
  const previous = { execution_target: selection("Com30").target, execution_selection: selection("Com30"),
    execution_policy: { ...initial, max_in_flight: 1, max_attempts: 100 } };
  const resolved = await resolveTaskExecution(kernel, {}, [], previous);
  assert.deepEqual(executionLimits(resolved.policy), { max_in_flight: 1, max_attempts: 100, max_retries_per_work: null });
  assert.deepEqual(validateExecutionLimits({ max_attempts: null, max_retries_per_work: 0 }),
    { max_attempts: null, max_retries_per_work: 0 });
  for (const limits of [{}, { max_attempts: 0 }, { max_in_flight: -1 }, { max_retries_per_work: 1.5 }, { placements: [] }])
    assert.throws(() => validateExecutionLimits(limits), { code: "execution_plan_invalid" });
});

test("one task resolves independent items on multiple platforms", async () => {
  const plan = await resolveExecutionPlan(kernel, { items: [item("a", "FEDCluster"), item("b", "Com30")] }, policy, null, []);
  assert.deepEqual(plan.items.map(row => row.selection.target.platform), ["FEDCluster", "Com30"]);
  assert.equal(plan.revision, 1);
});

test("plan rejects cycles and unknown dependencies before dispatch", async () => {
  await assert.rejects(resolveExecutionPlan(kernel, { items: [item("a", "Com30", ["b"]), item("b", "Com30", ["a"])] }, policy, null, []), /cycle/);
  await assert.rejects(resolveExecutionPlan(kernel, { items: [item("a", "Com30", ["missing"])] }, policy, null, []), /Unknown dependency/);
});

test("plan cannot expand destinations beyond the pinned user policy", async () => {
  await assert.rejects(resolveExecutionPlan(kernel, { items: [item("a", "1WCluster")] }, policy, null, []), /outside/);
});

test("dependency handoff requires completion and carries exact artifact references", async () => {
  const plan = await resolveExecutionPlan(kernel, { items: [item("a", "FEDCluster"), item("b", "Com30", ["a"])] }, policy, null, []);
  const task = { execution_selection: policy.selections[0], execution_policy: policy, execution_plan: plan };
  assert.throws(() => executionItemContext(task, "b"), /not been collected/);
  plan.items[0].completion = { artifact_ids: ["art_1"], evidence_refs: ["result_1"] };
  const context = executionItemContext(task, "b");
  assert.deepEqual(context.item.input_artifact_ids, ["art_1"]);
  assert.equal(context.selection.target.platform, "Com30");
});

test("submitted items are immutable while independent unsubmitted work can be extended", async () => {
  const draft = { items: [item("a", "Com30")] };
  const plan = await resolveExecutionPlan(kernel, draft, policy, null, []);
  const jobs = [{ job_id: "job_1", execution_item: { id: "a" }, state: "unknown" }];
  await assert.rejects(resolveExecutionPlan(kernel, { items: [item("a", "FEDCluster")] }, policy, plan, jobs), /cannot be changed/);
  const extended = await resolveExecutionPlan(kernel, { items: [item("b", "FEDCluster")] }, policy, plan, jobs);
  assert.equal(extended.revision, 2);
  assert.deepEqual(extended.items.map(row => row.id), ["b", "a"]);
  assert.equal(projectExecutionPlan({ execution_plan: extended }, jobs).items[1].state, "unknown");
});

test("scientific dead-end checks distinguish pending work from a settled failed candidate", () => {
  const task = { execution_plan: { items: [
    { id: "failed", depends_on: [], completion: null },
    { id: "ready", depends_on: [], completion: null },
  ] } };
  assert.match(pendingExecutionWork(task, [])[0].action, /execution_plan.withdrawal/);
  const singleFailed = { execution_plan: { items: [task.execution_plan.items[0]] } };
  assert.equal(hasPendingExecutionWork(task, [{ job_id: "job_1", state: "failed", collection_state: "complete", execution_item: { id: "failed" } }]), true);
  assert.equal(hasPendingExecutionWork(singleFailed,
    [{ job_id: "job_1", state: "failed", collection_state: "complete", execution_item: { id: "failed" } }]), false);
  assert.equal(hasPendingExecutionWork(singleFailed,
    [{ job_id: "job_1", state: "failed", collection_state: "not_collected", execution_item: { id: "failed" } }]), true);
  assert.equal(hasPendingExecutionWork(singleFailed,
    [{ job_id: "job_1", state: "failed", collection_state: "partial", execution_item: { id: "failed" } }]), true);
  assert.equal(hasPendingExecutionWork(singleFailed,
    [{ job_id: "job_1", state: "failed", collection_state: "partial",
      output_validation: { complete: false, errors: [{ path: "ts.chk", error: "missing" }] },
      execution_item: { id: "failed" } }]), false);
  assert.equal(hasPendingExecutionWork(singleFailed,
    [{ job_id: "job_1", state: "failed", collection_state: "partial",
      output_validation: { complete: false, errors: [{ path: "ts.chk", error: "transport" }] },
      execution_item: { id: "failed" } }]), true);
  assert.equal(hasPendingExecutionWork(singleFailed,
    [{ job_id: "job_1", state: "failed", collection_state: "complete", execution_conflict: { code: "conflict" }, execution_item: { id: "failed" } }]), true);
  assert.equal(hasPendingExecutionWork(singleFailed,
    [{ job_id: "job_1", state: "succeeded", collection_state: "complete", execution_item: { id: "failed" } }]), true);
  assert.equal(hasPendingExecutionWork(singleFailed,
    [{ job_id: "job_1", state: "succeeded", collection_state: "complete",
      execution_conflict: { code: "conflict" }, execution_item: { id: "failed" } }]), true);
  assert.equal(hasPendingExecutionWork(singleFailed,
    [{ job_id: "job_1", state: "timed_out", collection_state: "not_collected", execution_item: { id: "failed" } }]), true);
  assert.equal(hasPendingExecutionWork(singleFailed,
    [{ job_id: "job_1", state: "cancelled", collection_state: "partial", execution_item: { id: "failed" } }]), true);
  assert.equal(hasPendingExecutionWork(task, [{ job_id: "job_2", state: "running", execution_item: { id: "failed" } }]), true);
});

test("pending execution details identify the blocked Job and recovery action", () => {
  const task = { execution_plan: { items: [{ id: "failed", depends_on: [], completion: null }] } };
  const blockers = pendingExecutionWork(task, [{ job_id: "job_17", state: "failed", collection_state: "partial",
    output_validation: { complete: false, errors: [{ path: "ts.chk", error: "transport" }] },
    execution_item: { id: "failed" } }]);
  assert.deepEqual(blockers.map(item => ({ item_id: item.item_id, job_id: item.job_id, reason: item.reason, action: item.action })), [
    { item_id: "failed", job_id: "job_17", reason: "Job collection has transport or permission errors",
      action: "retry collection or reconcile this Job" },
  ]);
});

test("item acceptance survives plan extension and cannot be weakened after submission or completion", async () => {
  const acceptance = { mode: "artifact_integrity", reason: "Prepare input files without a scientific claim." };
  const draft = { items: [{ ...item("a", "Com30"), acceptance }] };
  const plan = await resolveExecutionPlan(kernel, draft, policy, null, []);
  const jobs = [{ job_id: "job_1", execution_item: { id: "a" }, state: "succeeded" }];
  // Omission means retain, not reset the already pinned gate.
  const extended = await resolveExecutionPlan(kernel, { items: [item("a", "Com30"), item("b", "Com30", ["a"])] }, policy, plan, jobs);
  assert.deepEqual(extended.items[0].acceptance, acceptance);
  assert.equal(extended.items[1].acceptance.mode, "scientific_result");
  assert.equal(projectExecutionPlan({ execution_plan: extended }, jobs).items[0].acceptance.mode, "artifact_integrity");
  await assert.rejects(resolveExecutionPlan(kernel, { items: [{ ...draft.items[0],
    acceptance: { mode: "scientific_result", reason: "Changed gate" } }] }, policy, plan, jobs), /cannot be changed/);
  const scientific = await resolveExecutionPlan(kernel, { items: [item("a", "Com30")] }, policy, null, []);
  await assert.rejects(resolveExecutionPlan(kernel, draft, policy, scientific, jobs), /cannot be changed/);
  scientific.items[0].completion = { artifact_ids: ["art_1"], evidence_refs: ["result_1"] };
  await assert.rejects(resolveExecutionPlan(kernel, draft, policy, scientific, []), /cannot be changed/);
});

test("persisted plans missing acceptance are rejected rather than normalized on read or revision", async () => {
  const draft = { items: [item("a", "Com30")] };
  const legacy = await resolveExecutionPlan(kernel, draft, policy, null, []);
  delete legacy.items[0].acceptance;
  const task = { execution_selection: policy.selections[0], execution_policy: policy, execution_plan: legacy };
  assert.throws(() => executionItemContext(task, "a"), { code: "execution_plan_invalid" });
  assert.throws(() => projectExecutionPlan(task, []), { code: "execution_plan_invalid" });
  await assert.rejects(resolveExecutionPlan(kernel, { items: [...draft.items, item("b", "Com30")] },
    policy, legacy, [{ execution_item: { id: "a" } }]), { code: "execution_plan_invalid" });
  await assert.rejects(resolveExecutionPlan(kernel, { items: [item("b", "Com30")] },
    policy, legacy, []), { code: "execution_plan_invalid" });
  assert.equal(Object.hasOwn(legacy.items[0], "acceptance"), false);
});

test("policy placement evidence must cite actual user text", async () => {
  const sources = [{ submission_id: "1", text: "Use Com30 with Qrun" }];
  const draft = { placements: [{ target: { platform: "Com30" }, intent: { source_submission_id: "1", source_text: "Use Com30 with Qrun" } }], max_in_flight: 2, max_attempts: 5 };
  assert.equal((await resolveExecutionPolicy(kernel, draft, selection("Com30"), sources)).max_in_flight, 2);
  draft.placements[0].intent.source_text = "Invented destination permission";
  await assert.rejects(resolveExecutionPolicy(kernel, draft, selection("Com30"), sources), /actual cited user/);
});

test("automatic placement uses only permitted software and known unreserved capacity", async () => {
  const automatic = { ...policy, automatic_placement: true };
  const capacities = { Com30: { cpus: 2, memory_mb: 1024 }, FEDCluster: { cpus: 2, memory_mb: 1024 } };
  const resources = { async execute_command(command, params) {
    if (command === "job_resolve_target") return selection(params.target.platform);
    if (command === "job_platforms") return { platforms: Object.fromEntries(Object.keys(capacities).map(name =>
      [name, { schedulers: { main: { software: ["structure"] } } }])) };
    assert.equal(command, "job_resources");
    return { available: true, free: capacities[params.execution_target.platform], observed_at: "fixture" };
  } };
  const draft = { items: ["a", "b"].map(id => ({ id, work_id: id, backend: "structure",
    candidates: [{ platform: "Com30" }, { platform: "FEDCluster" }], resources: { cpus: 2, memory_mb: 1024 } })) };
  const plan = await resolveExecutionPlan(resources, draft, automatic, null, []);
  assert.deepEqual(plan.items.map(row => row.selection.target.platform), ["Com30", "FEDCluster"]);
  capacities.FEDCluster = null;
  await assert.rejects(resolveExecutionPlan(resources, draft, automatic, null, []), /No permitted candidate/);
  await assert.rejects(resolveExecutionPlan(resources, draft, policy, null, []), /requires permission/);
  draft.items[0].candidates = [{ platform: "1WCluster" }];
  await assert.rejects(resolveExecutionPlan(resources, draft, automatic, null, []), /outside the pinned policy/);
});

test("placement list order never overrides the task default", async () => {
  const sources = [{ submission_id: "1", text: "Use FEDCluster. Use Com30." }];
  const placements = ["FEDCluster", "Com30"].map(platform => ({ target: { platform },
    intent: { source_submission_id: "1", source_text: "Use " + platform } }));
  const permitted = await resolveExecutionPolicy(kernel, { placements, max_in_flight: 2, max_attempts: 4 }, selection("Com30"), sources);
  const draft = { items: [{ id: "a", work_id: "a", resources: { cpus: 1, memory_mb: 512 } }] };
  const plan = await resolveExecutionPlan(kernel, draft, permitted, null, []);
  assert.equal(plan.items[0].selection.target.platform, "Com30");
});

test("automatic placement supports GPU jobs and tracks per-target unreserved GPU capacity", async () => {
  const automatic = { ...policy, automatic_placement: true };
  const capacities = {
    Com30: { cpus: 16, memory_mb: 32768, gpus: 1 },
    FEDCluster: { cpus: 8, memory_mb: 16384, gpus: 2 },
  };
  const resources = { async execute_command(command, params) {
    if (command === "job_resolve_target") return selection(params.target.platform);
    if (command === "job_platforms") return { platforms: Object.fromEntries(Object.keys(capacities).map(name =>
      [name, { schedulers: { main: { software: ["trainer"] } } }])) };
    assert.equal(command, "job_resources");
    return { available: true, free: capacities[params.execution_target.platform], observed_at: "fixture" };
  } };
  const gpuItem = id => ({ id, work_id: id, backend: "trainer",
    candidates: [{ platform: "Com30" }, { platform: "FEDCluster" }],
    resources: { cpus: 4, memory_mb: 4096, gpus: 1 } });
  const plan = await resolveExecutionPlan(resources, { items: [gpuItem("g1"), gpuItem("g2"), gpuItem("g3")] }, automatic, null, []);
  // FEDCluster has 2 free GPUs (picked first), then Com30 & FEDCluster tie on 1 free GPU (Com30 has more free CPUs), then remaining GPU on FEDCluster.
  assert.deepEqual(plan.items.map(row => row.selection.target.platform), ["FEDCluster", "Com30", "FEDCluster"]);
  await assert.rejects(
    resolveExecutionPlan(resources, { items: [gpuItem("g1"), gpuItem("g2"), gpuItem("g3"), gpuItem("g4")] }, automatic, null, []),
    /No permitted candidate/
  );
});

test("automatic placement enforces per-node capacity for multi-node schedulers like TRI", async () => {
  const automatic = { ...policy, automatic_placement: true };
  const resources = { async execute_command(command, params) {
    if (command === "job_resolve_target") return selection(params.target.platform);
    if (command === "job_platforms") return { platforms: {
      Com30: { schedulers: { main: { software: ["solver"] } } },
      FEDCluster: { schedulers: { main: { software: ["solver"] } } },
    } };
    assert.equal(command, "job_resources");
    if (params.execution_target.platform === "FEDCluster") {
      return {
        available: true,
        free: { cpus: 16, memory_mb: 32768 },
        observed_at: "fixture",
        scheduler_observation: {
          placement_scope: "per_node",
          paused: false,
          stale: false,
          nodes: [
            { name: "fed1", online: true, held: false, schedulable: true, free: { cpus: 8, memory_mb: 16384 } },
            { name: "fed2", online: true, held: false, schedulable: true, free: { cpus: 8, memory_mb: 16384 } },
            { name: "fed3", online: true, held: true, schedulable: false, free: { cpus: 0, memory_mb: 0 } },
          ],
        },
      };
    }
    return { available: true, free: { cpus: 4, memory_mb: 8192 }, observed_at: "fixture" };
  } };
  // Two 8-CPU jobs fit across fed1 and fed2.
  const twoJobs = { items: [
    { id: "a", work_id: "a", backend: "solver", candidates: [{ platform: "FEDCluster" }], resources: { cpus: 8, memory_mb: 8192 } },
    { id: "b", work_id: "b", backend: "solver", candidates: [{ platform: "FEDCluster" }], resources: { cpus: 8, memory_mb: 8192 } },
  ] };
  const placed = await resolveExecutionPlan(resources, twoJobs, automatic, null, []);
  assert.deepEqual(placed.items.map(row => row.selection.target.platform), ["FEDCluster", "FEDCluster"]);

  // A single 12-CPU shared-memory job must NOT sum fed1 (8) + fed2 (8) = 16!
  const tooWide = { items: [
    { id: "wide", work_id: "wide", backend: "solver", candidates: [{ platform: "FEDCluster" }, { platform: "Com30" }], resources: { cpus: 12, memory_mb: 8192 } },
  ] };
  await assert.rejects(resolveExecutionPlan(resources, tooWide, automatic, null, []), /No permitted candidate/);

  // Fixed-target items consume target capacity so subsequent candidate items cannot oversubscribe the cluster.
  const mixedOverflow = { items: [
    { id: "fixed1", work_id: "fixed1", backend: "solver", target: { platform: "FEDCluster" }, resources: { cpus: 8, memory_mb: 8192 } },
    { id: "fixed2", work_id: "fixed2", backend: "solver", target: { platform: "FEDCluster" }, resources: { cpus: 8, memory_mb: 8192 } },
    { id: "auto3", work_id: "auto3", backend: "solver", candidates: [{ platform: "FEDCluster" }], resources: { cpus: 4, memory_mb: 4096 } },
  ] };
  await assert.rejects(resolveExecutionPlan(resources, mixedOverflow, automatic, null, []), /No permitted candidate/);
});

test("L02: completed and already-submitted items do not reduce scheduler free capacity regardless of item order", async () => {
  const automatic = { ...policy, automatic_placement: true };
  const free = { Com30: { cpus: 2, memory_mb: 1024, gpus: 1 } };
  const resources = { async execute_command(command, params) {
    if (command === "job_resolve_target") return selection(params.target.platform);
    if (command === "job_platforms") return { platforms: { Com30: { schedulers: { main: { software: ["solver"] } } } } };
    assert.equal(command, "job_resources");
    return { available: true, free: free[params.execution_target.platform], observed_at: "fixture" };
  } };
  const itemSpec = id => ({
    id,
    work_id: id,
    backend: "solver",
    candidates: [{ platform: "Com30" }],
    resources: { cpus: 2, memory_mb: 1024, gpus: 1 },
  });

  // Initial plan with item A, then mark A completed; scheduler now reports full 2 CPU / 1024 MiB / 1 GPU free.
  const initial = await resolveExecutionPlan(resources, { items: [itemSpec("a")] }, automatic, null, []);
  initial.items[0].completion = { artifact_ids: ["art_1"], evidence_refs: ["res_1"] };

  // Appending B must succeed in BOTH [a, b] and [b, a] order!
  const ab = await resolveExecutionPlan(resources, { items: [itemSpec("a"), itemSpec("b")] }, automatic, initial, []);
  assert.deepEqual(ab.items.map(row => row.selection.target.platform), ["Com30", "Com30"]);
  const ba = await resolveExecutionPlan(resources, { items: [itemSpec("b"), itemSpec("a")] }, automatic, initial, []);
  assert.deepEqual(ba.items.map(row => row.selection.target.platform), ["Com30", "Com30"]);

  // Omitting an already-submitted automatic-placement item must restore it verbatim
  // (including its original placement_reason) without triggering an immutability error.
  const submittedPlan = await resolveExecutionPlan(resources, { items: [itemSpec("a")] }, automatic, null, []);
  const submittedJobs = [{ job_id: "job_1", execution_item: { id: "a" }, state: "failed", collection_state: "complete" }];
  const extendedAuto = await resolveExecutionPlan(resources, { items: [itemSpec("b")] }, automatic, submittedPlan, submittedJobs);
  assert.equal(extendedAuto.revision, 2);
  assert.deepEqual(extendedAuto.items.map(row => row.id), ["b", "a"]);
  assert.equal(extendedAuto.items[1].placement_reason, submittedPlan.items[0].placement_reason);
  assert.match(extendedAuto.items[1].placement_reason, /Available capacity observed/);

  // Running item A already reflected in scheduler free (e.g. Com30 has 2 CPU / 1024 MiB / 1 GPU STILL free for B):
  // appending B must NOT double-deduct A!
  const runningPlan = await resolveExecutionPlan(resources, { items: [itemSpec("a")] }, automatic, null, []);
  const runningJobs = [{ job_id: "job_1", execution_item: { id: "a" }, state: "running" }];
  const withRunningAB = await resolveExecutionPlan(resources, { items: [itemSpec("a"), itemSpec("b")] }, automatic, runningPlan, runningJobs);
  assert.deepEqual(withRunningAB.items.map(row => row.selection.target.platform), ["Com30", "Com30"]);
  const withRunningBA = await resolveExecutionPlan(resources, { items: [itemSpec("b"), itemSpec("a")] }, automatic, runningPlan, runningJobs);
  assert.deepEqual(withRunningBA.items.map(row => row.selection.target.platform), ["Com30", "Com30"]);

  // Two brand-new unsubmitted items in the same plan still cannot oversubscribe Com30.
  await assert.rejects(
    resolveExecutionPlan(resources, { items: [itemSpec("a"), itemSpec("b"), itemSpec("c")] }, automatic, initial, []),
    /No permitted candidate/,
  );
});

test("a negative assessment settles only the reviewed collection and survives plan revision", async () => {
  const plan = await resolveExecutionPlan(kernel, { items: [item("a", "Com30"), item("b", "Com30", ["a"])] }, policy, null, []);
  const job = { job_id: "job_1", state: "succeeded", collection_state: "complete", execution_item: { id: "a" },
    latest_result_receipt_ref: "job_result_1" };
  plan.items[0].rejection = { job_id: "job_1", receipt_id: "job_result_1" };
  const task = { execution_plan: plan };
  assert.equal(hasPendingExecutionWork(task, [job]), false);
  assert.deepEqual(projectExecutionPlan(task, [job]).items.map(row => row.state), ["rejected", "blocked"]);
  for (const change of [{ execution_conflict: {} }, { latest_result_receipt_ref: "job_result_2" },
    { collection_state: "partial" }, { job_id: "job_2" }]) {
    assert.equal(hasPendingExecutionWork(task, [{ ...job, ...change }]), true);
  }
  task.execution_plan = await resolveExecutionPlan(kernel, { items: [item("a", "Com30"), item("c", "Com30")] },
    policy, plan, [job]);
  assert.deepEqual(pendingExecutionWork(task, [job]).map(row => row.item_id), ["c"]);
});
