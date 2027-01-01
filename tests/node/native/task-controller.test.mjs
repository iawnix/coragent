import { createHash } from "node:crypto";
import assert from "node:assert/strict";
import test from "node:test";
import { join } from "node:path";
import { pathToFileURL } from "node:url";
import { Harness, MemoryStorage, createRegistry, defineExtension, hook, GenerationTask, LiveDoc, InboxDoc } from "@earendil-works/pi-durable";
import { createModels, fauxProvider, fauxAssistantMessage, validateToolArguments } from "@earendil-works/pi-ai";
import { TODO_CONTEXT as context } from "@earendil-works/chord/context";
import { pinnedPiSource } from "./test-environment.mjs";
import { createInputAdmission, bindUserInputConversation } from "../../../apps/agent/runtime/admission/input.mjs";
import { createSessionAdmission } from "../../../apps/agent/runtime/admission/session.mjs";
import { createTaskController, UserTask } from "../../../apps/agent/tasks/controller.mjs";
import { UserTasks } from "../../../apps/agent/tasks/controller-store.mjs";
import { createMonitorService } from "../../../apps/agent/tasks/service.mjs";
import { createTaskTools } from "../../../apps/agent/tasks/tools.mjs";
import { createResearchTools } from "../../../apps/agent/tools/research/tools.mjs";
import { wrapToolForHarness } from "../../../apps/agent/tools/envelope.mjs";
import { createToolExecutionContext } from "../../../apps/agent/tools/context.mjs";
import { projectUserTask } from "../../../apps/agent/tasks/projection.mjs";
import { codingExecutionContext } from "../../../apps/agent/tasks/execution-plan.mjs";
import { sessionWorkReasons } from "../../../apps/agent/runtime/session-work.mjs";

const { admitSubmission } = await import(pathToFileURL(join(pinnedPiSource(), "packages/durable/src/harness/submissions.ts")).href);
async function fixture(t, storage = new MemoryStorage(), controllerOptions = {}, beforeRequest) {
  const faux = fauxProvider(), models = createModels(); models.setProvider(faux.provider);
  let harness, admission, controller;
  const registry = createRegistry();
  const toolContext = createToolExecutionContext({ workspace_root: "/workspace", session_id: "session", operation_id: null,
    allowed_authorities: ["task_control"], allowed_effects: ["read", "task_write"] });
  registry.install(defineExtension({ name: "test-task-tools", tools: createTaskTools(() => controller).map(tool =>
    wrapToolForHarness(tool, { toolContext, invocation: api => ({ workspaceRoot: "/workspace", sessionId: "session", operationId: String(api.taskId) }) })) }));
  registry.install(defineExtension({ name: "test-task-input", hooks: [hook(GenerationTask, {
    beforeRequest: async (_request, api, ctx) => {
      const live = await api.snapshot(LiveDoc, api.conversationId, ctx);
      for (const id of live.run.inputs) {
        const record = await (await harness.submission(id, ctx)).status(ctx);
        const origin = await admission.origin(record, ctx);
        if (origin.producer !== "user") await controller.validateConsumption(record, origin, ctx);
      }
      await controller.ensureRuntime(ctx);
      return beforeRequest?.(_request, api, ctx);
    },
  })] }));
  harness = await Harness.open(storage, { models, registry, settings: { retry: { enabled: false } } }, context);
  const conversation = await harness.root(context, { agent: { model: { provider: "faux", modelId: "faux-1" } } });
  admission = createInputAdmission({ harness, conversation, LiveDoc, InboxDoc, admitSubmission });
  const jobStates = new Map(), calls = [], artifacts = new Map();
  const allocatedTasks = new Map();
  const kernel = { execute_command: async (command, params) => {
    if (command === "research_allocate_task") {
      const key = JSON.stringify([params.session_id, params.request_id]);
      if (!allocatedTasks.has(key)) allocatedTasks.set(key, `task_${allocatedTasks.size + 1}`);
      return { identifier: allocatedTasks.get(key) };
    }
    calls.push({ command, params });
    if (command === "job_resolve_target") return { target: params.target || { platform: "local", scheduler_entry: "main" }, executor: params.target?.platform === "cluster_a" ? "slurm" : "qrun", route_digest: "sha256:" + "a".repeat(64), selection_mode: params.target ? "explicit" : "default" };
    if (command === "job_list") return { jobs: [...jobStates].map(([job_id, value]) =>
      typeof value === "string" ? { job_id, state: value } : { job_id, ...value }), next_cursor: null };
    if (command === "job_status") return { job_id: params.job_id, state: jobStates.get(params.job_id) };
    if (command === "job_cancel") { jobStates.set(params.job_id, "cancelled"); return { job_id: params.job_id, state: "cancelled" }; }
    if (command === "research_read") { if (params.ref === "missing" || params.ref === "result_999") throw new Error("unknown evidence"); return { ref: params.ref, node_id: params.ref }; }
    if (command === "artifact_read") return { artifact_id: params.artifact_id,
      ...(typeof artifacts.get(params.artifact_id) === "object" ? artifacts.get(params.artifact_id) : { sha256: artifacts.get(params.artifact_id) }) };
    throw new Error(`Unexpected test command ${command}`);
  } };
  const openController = () => createTaskController({ harness, conversation, admission, LiveDoc, InboxDoc, kernel, queryKernel: kernel, workspaceId: "workspace", sessionId: "session", context, ...controllerOptions });
  controller = openController();
  const session = createSessionAdmission({ harness, conversation, LiveDoc, taskController: controller });
  const native = bindUserInputConversation(conversation, admission, harness, session);
  t.after(async () => { await controller.close(); await harness.close(context); });
  const begin = async (overrides = {}) => {
    faux.setResponses([fauxAssistantMessage("Starting the research")]);
    const source = await admission.submitUser({ requestId: "user-research", content: "Research this mechanism and deliver an evidence-backed report" }, context);
    await conversation.waitForIdle(context);
    const task = await controller.begin({ title: "Research mechanism", objective: "Deliver the mechanism report",
      source_submission_ids: [String(source.id)], criteria: [{ id: "report", description: "Report supported by evidence" }],
      next_action: "Inspect the available mechanism inputs.", ...overrides }, "begin", context);
    return task;
  };
  const assess = (task, refs, status = "met") => {
    const assessment_ref = `art_${100 + artifacts.size}`;
    const content = JSON.stringify({ schema_version: "task-assessment/1", workspace_id: "workspace",
      user_task_id: task.user_task_id, requirements_revision: task.requirements_revision, criterion_id: "report",
      status, reason: "Assess the requested report against the retained evidence", conflicts: [],
      checks: [{ method: "reasoned", status, reason: "Report evidence inspected", evidence_refs: refs.filter(ref => /^(art|result)_/.test(ref)) }] });
    artifacts.set(assessment_ref, { content, sha256: createHash("sha256").update(content).digest("hex") });
    return { criterion_id: "report", status, assessment_ref, evidence_refs: refs };
  };
  return { assess, harness, conversation, admission, get controller() { return controller; }, native, faux, begin, jobStates, calls, kernel, session, artifacts,
    reopen: async () => { await controller.close(); controller = openController(); } };
}

test('backend failure persists without Python and stops continuations until explicit resume', async t => {
  const f = await fixture(t);
  await f.begin();
  const execute = f.kernel.execute_command;
  f.kernel.execute_command = async () => { throw new Error('Python runtime transport is closed'); };
  f.kernel.ensureReady = async () => { throw Object.assign(new Error('Recovery exhausted'), { code: 'kernel_recovery_exhausted' }); };
  await assert.rejects(f.controller.ensureRuntime(context), { code: 'kernel_recovery_exhausted' });
  for (let i = 0; i < 3; i++) await f.controller.reconcile();
  let task = await f.controller.current(context, { includeExecution: false });
  assert.equal(task.execution_recovery.reason, 'runtime_transport');
  assert.equal(task.execution_recovery.state, 'attention_required');
  assert.equal(task.continuation.sequence, 0);
  f.kernel.ensureReady = async () => {};
  f.kernel.execute_command = execute;
  await f.controller.reconcile();
  assert.equal((await f.controller.current(context)).continuation.sequence, 0);
  f.faux.setResponses([fauxAssistantMessage('Inspect original receipts before continuing')]);
  task = await f.controller.current(context);
  await f.controller.control({ user_task_id: task.user_task_id, expected_revision: task.revision,
    request_id: 'resume-repaired-backend', action: 'resume' }, context);
  await f.controller.reconcile();
  await f.conversation.waitForIdle(context);
  assert.equal((await f.controller.current(context)).continuation.sequence, 1);
});

test('deliberate transport_closed during shutdown does not poison the task with runtime_transport', async t => {
  const f = await fixture(t);
  await f.begin();
  f.kernel.ensureReady = async () => {
    throw Object.assign(new Error('Python runtime is stopped'), { code: 'transport_closed' });
  };
  await assert.rejects(f.controller.ensureRuntime(context), { code: 'transport_closed' });
  const task = await f.controller.current(context, { includeExecution: false });
  assert.equal(task.execution_recovery, null);
});

test('orphaned execution_recovery in running state without live run reschedules instead of deadlocking', async t => {
  let clock = 100_000;
  const f = await fixture(t, new MemoryStorage(), {
    now: () => clock,
    recoveryPolicy: { maxRetries: 3, baseDelayMs: 1000, maxDelayMs: 5000 },
  });
  await f.begin();
  const task = await f.controller.current(context, { includeExecution: false });
  // Simulate a task left with execution_recovery.state === "running" after an orphaned retry run.
  await f.conversation.commit(async tx => {
    const doc = await tx.doc(UserTask, f.conversation.id, task.user_task_id, null);
    doc.execution_recovery = {
      state: "running",
      phase: "research",
      failures: 1,
      submission_id: 99,
      control_epoch: doc.control_epoch,
      reason: "model_error",
      detail: "Concurrency limit exceeded for user, please retry later",
      failure_domain: "agent_runtime",
      failure_kind: "provider_error",
      next_retry_at: null,
    };
  }, context);

  await f.controller.reconcile();
  const rescheduled = await f.controller.current(context, { includeExecution: false });
  assert.equal(rescheduled.execution_recovery.state, "retrying");
  assert.equal(rescheduled.execution_recovery.failures, 2);
  assert.ok(rescheduled.execution_recovery.next_retry_at);

  // Once backoff elapses, reconcile submits a recovery continuation and completes.
  clock += 5000;
  f.faux.setResponses([fauxAssistantMessage("Recovered from orphaned running state")]);
  await f.controller.reconcile();
  await f.conversation.waitForIdle(context);
  await f.controller.reconcile();
  const after = await f.controller.current(context, { includeExecution: false });
  assert.equal(after.execution_recovery, null);
  assert.ok(after.continuation.sequence >= 1);
});

test('transient model failure on initial submission before task_begin retries automatically after backoff', async t => {
  let clock = 200_000;
  const f = await fixture(t, new MemoryStorage(), {
    now: () => clock,
    recoveryPolicy: { maxRetries: 2, baseDelayMs: 1000, maxDelayMs: 5000 },
  });
  f.faux.setResponses([
    () => { throw new Error("Concurrency limit exceeded for user, please retry later"); },
    fauxAssistantMessage("Initial request processed after transient retry"),
  ]);
  await f.admission.submitUser({ requestId: "initial-1", content: "Run initial calculation", whenBusy: "followUp" }, context);
  await f.conversation.waitForIdle(context);

  // First reconcile records initial_recovery with backoff.
  await f.controller.reconcile();
  const indexBefore = await f.harness.snapshot(UserTasks, f.conversation.id, context);
  assert.equal(indexBefore.initial_recovery.failures, 1);
  assert.ok(indexBefore.initial_recovery.next_retry_at);

  // After backoff elapses, reconcile submits initial_submission_retry and settles cleanly.
  clock += 2000;
  await f.controller.reconcile();
  await f.conversation.waitForIdle(context);
  await f.controller.reconcile();
  const indexAfter = await f.harness.snapshot(UserTasks, f.conversation.id, context);
  assert.equal(indexAfter.initial_recovery, null);

  // L03: subsequent reconcile rounds after a task-less initial recovery must NOT re-enter recovery.
  clock += 5000;
  await f.controller.reconcile();
  await f.controller.reconcile();
  const indexStable = await f.harness.snapshot(UserTasks, f.conversation.id, context);
  assert.equal(indexStable.initial_recovery, null);
  assert.equal(indexStable.resolved_initial_submission_id, indexStable.latest_user_submission_id);

  // A subsequent new user submission with a transient failure still recovers cleanly (even on retry #2).
  f.faux.setResponses([
    () => { throw new Error("429 Too Many Requests"); },
    () => { throw new Error("503 Service Unavailable"); },
    fauxAssistantMessage("Second user question answered on second retry"),
  ]);
  await f.admission.submitUser({ requestId: "initial-2", content: "Second question", whenBusy: "followUp" }, context);
  await f.conversation.waitForIdle(context);
  await f.controller.reconcile();
  clock += 2000;
  await f.controller.reconcile();
  await f.conversation.waitForIdle(context);
  await f.controller.reconcile();
  clock += 4000;
  await f.controller.reconcile();
  await f.conversation.waitForIdle(context);
  await f.controller.reconcile();
  const indexSecond = await f.harness.snapshot(UserTasks, f.conversation.id, context);
  assert.equal(indexSecond.initial_recovery, null);
  clock += 5000;
  await f.controller.reconcile();
  assert.equal((await f.harness.snapshot(UserTasks, f.conversation.id, context)).initial_recovery, null);
});

test("model task tools bound long histories while preserving durable control and field access", async t => {
  const { controller, conversation, begin } = await fixture(t);
  const task = await begin();
  await conversation.commit(async tx => {
    const current = await tx.doc(UserTask, conversation.id, task.user_task_id, null);
    current.audit.push(...Array.from({ length: 800 }, () => ({ action: "progress", reason: "Retained historical observation. ".repeat(20) })));
  }, context);
  const read = createTaskTools(() => controller).find(tool => tool.name === "task_read");
  const result = await read.execute({}, { taskId: 99999 }, context);
  const view = JSON.parse(result.content[0].text);
  assert.ok(Buffer.byteLength(result.content[0].text) < 24000);
  assert.deepEqual(view.criteria, task.criteria);
  assert.equal(view.revision, task.revision);
  assert.equal(view.audit, undefined);
  const full = await controller.current(context);
  assert.ok(full.audit.length >= 800);
  const page = await read.execute({ field: "audit", limit: 1000 }, { taskId: 99999 }, context);
  assert.equal(page.details.result.content, JSON.stringify(full.audit, null, 2).slice(0, 1000));
  assert.ok(page.details.result.next_offset > 0);
  const update = createTaskTools(() => controller).find(tool => tool.name === "task_update");
  const changed = await update.execute({ action: "progress", expected_revision: view.revision, evidence_refs: ["result_1"],
    next_action: "Compare endpoint connectivity with the retained original requirements." }, { taskId: 99998 }, context);
  assert.equal(changed.details.result.revision, view.revision + 1);
  assert.equal(changed.details.result.audit, undefined);
  assert.deepEqual((await controller.current(context)).criteria, task.criteria);
});

test("idle active tasks continue beyond three evidence-free runs and explicit blockers remain recoverable", async t => {
  const { controller, conversation, faux, begin, admission } = await fixture(t);
  const task = await begin();
  assert.match(task.user_task_id, /^task_/);
  assert.equal(task.schema_version, "coragent-user-task/7");
  assert.deepEqual(task.research, { entry_node_ids: [], focus_node_ids: [] });
  assert.match(task.sources[0].text, /evidence-backed/);
  assert.equal("initial_plan" in task, false);
  assert.equal(projectUserTask(task).next_action, "Inspect the available mechanism inputs.");
  for (let round = 0; round < 4; round++) {
    faux.setResponses([fauxAssistantMessage("Another partial summary")]);
    await Promise.all([controller.reconcile(), controller.reconcile()]);
    await conversation.waitForIdle(context);
    assert.equal((await controller.current(context)).continuation.sequence, round + 1);
    const input = await admission.status(`task:${task.user_task_id}:continue:${round + 1}`, context);
    assert.equal((await admission.origin(input, context)).producer, "task_controller");
  }
  let blocking = await controller.current(context);
  assert.equal(blocking.state, "active");
  await controller.update({ action: "block", expected_revision: blocking.revision,
    block_kind: "missing_user_input", resume_when: "The user supplies the required boundary data.",
    reason: "The required boundary data must be supplied before further analysis" }, "explicit-block", context);
  await controller.reconcile();
  assert.equal((await controller.current(context)).state, "blocked");
  assert.equal((await controller.current(context)).continuation.no_progress, 3);

  faux.setResponses([fauxAssistantMessage("The previous approach produced no new evidence")]);
  await admission.submitUser({ requestId: "ask-blocker", content: "Why did the research stop?" }, context);
  await conversation.waitForIdle(context);
  await controller.reconcile();
  let current = await controller.current(context);
  assert.equal(current.state, "blocked", "ordinary input must not restart automatic work");
  assert.equal(current.continuation.sequence, 4);
  await assert.rejects(controller.update({ action: "refine", expected_revision: current.revision,
    source_submission_ids: [task.sources[0].submission_id] }, "old-sources", context), { code: "task_source_required" });

  faux.setResponses([fauxAssistantMessage("I will use the revised method")]);
  const source = await admission.submitUser({ requestId: "revise-method", content: "Use the supplied geometry to continue the study" }, context);
  await conversation.waitForIdle(context);
  current = await controller.current(context);
  const params = { action: "refine", expected_revision: current.revision,
    source_submission_ids: [String(source.id)], objective: "Study the supplied geometry" };
  const revised = await controller.update(params, "revise-blocked", context);
  assert.equal(revised.state, "active");
  assert.equal(revised.reason, null);
  assert.equal(revised.wait, null);
  assert.equal(revised.continuation.no_progress, 0);
  assert.equal(revised.progress_version, current.progress_version, "new instructions are not scientific evidence");
  assert.deepEqual(await controller.update(params, "revise-blocked", context), revised);
  assert.ok(revised.audit.some(item => item.actor === "agent" && item.action === "block"));

  faux.setResponses([fauxAssistantMessage("Continuing with the revised method")]);
  await controller.reconcile();
  await conversation.waitForIdle(context);
  current = await controller.current(context);
  assert.equal(current.state, "active");
  assert.equal(current.continuation.sequence, 5);
  await controller.control({ user_task_id: task.user_task_id, action: "pause", expected_revision: current.revision,
    request_id: "pause-revised" }, context);
  current = await controller.current(context);
  await assert.rejects(controller.update({ action: "refine", expected_revision: current.revision,
    source_submission_ids: [String(source.id)] }, "refine-paused", context), { code: "task_paused" });
});

test("structured blockers require a concrete resume condition and evidence when applicable", async t => {
  const { controller, begin, reopen } = await fixture(t);
  const task = await begin();
  const blocker = { action: "block", expected_revision: task.revision,
    block_kind: "scientific_dead_end", resume_when: "A new independent route is identified.",
    reason: "The tested route cannot satisfy the stated constraint." };
  for (const block_kind of ["scientific_dead_end", "execution_failure", "resource_unavailable", "budget_exhausted"]) {
    await assert.rejects(controller.update({ ...blocker, block_kind }, `premature-${block_kind}`, context), { code: "task_block_evidence_required" });
    await assert.rejects(controller.update({ ...blocker, block_kind, evidence_refs: ["node_1"] }, `node-${block_kind}`, context), { code: "task_block_evidence_required" });
  }
  await assert.rejects(controller.update({ ...blocker, block_kind: "missing_user_input", resume_when: " " }, "blank-condition", context), { code: "task_block_invalid" });
  await assert.rejects(controller.update({ ...blocker, block_kind: "missing_user_input", reason: " " }, "blank-reason", context), { code: "task_reason_required" });
  await assert.rejects(controller.update({ ...blocker, evidence_refs: ["missing"] }, "missing-evidence", context), /unknown evidence/);
  assert.equal((await controller.current(context)).state, "active");
  const search_review = { attempts: [{ hypothesis: "Lower cost route", finding: "Violates fixed bounds", evidence_ref: "result_1" }],
    alternatives: "Other inputs require changing scope", budget: "Two attempts left", viable_routes: [] };
  const stop = { ...blocker, evidence_refs: ["result_1"] };
  await assert.rejects(controller.update(stop, "missing-review", context), { code: "task_search_review_required" });
  await assert.rejects(controller.update({ ...stop, evidence_refs: ["result_2"], search_review },
    "unlinked-review", context), { code: "task_search_review_invalid" });
  const first = search_review.attempts[0];
  for (const repeat of [{ ...first, hypothesis: " Lower   cost route ", finding: "Retried" },
    { ...first, hypothesis: "Lower cost route.", finding: "Retried" },
    { ...first, hypothesis: " 「Lower  cost route」！", finding: "New attempt" },
    { ...first, hypothesis: "Renamed retry", finding: "Violates fixed bounds。" },
    { ...first, hypothesis: "No observation", finding: " …！ " },
    { ...first, hypothesis: "Renamed retry" }]) {
    await assert.rejects(controller.update({ ...stop, search_review: { ...search_review, attempts: [first, repeat] } },
      "duplicate-" + repeat.hypothesis, context), { code: "task_search_review_invalid" });
  }
  const viable = { ...search_review, viable_routes: ["Test another input"] };
  await assert.rejects(controller.update({ ...stop, search_review: viable },
    "premature-stop", context), { code: "task_replan_required" });
  const blocked = await controller.update({ ...stop, search_review }, "evidenced-block", context);
  assert.equal(blocked.state, "blocked");
  assert.deepEqual(blocked.block_details, { kind: "scientific_dead_end",
    resume_when: "A new independent route is identified.", evidence_refs: ["result_1"], search_review });
  const progressed = await controller.update({ action: "progress", expected_revision: blocked.revision,
    evidence_refs: ["result_2"], next_action: "Inspect another route once the blocker is resolved." }, "blocked-progress", context);
  assert.equal(progressed.state, "blocked");
  assert.equal(progressed.next_action, "Inspect another route once the blocker is resolved.");
  assert.deepEqual(progressed.block_details, blocked.block_details, "progress alone must not erase the blocker");
  await reopen();
  const resumed = await controller.control({ user_task_id: task.user_task_id, action: "resume",
    expected_revision: progressed.revision, request_id: "user-resume" }, context);
  assert.equal(resumed.task.state, "active");
  assert.equal(resumed.task.block_details, null);
});

test("search review preserves scientific case and charge distinctions", async t => {
  const { controller, begin } = await fixture(t);
  const task = await begin();
  const attempts = ["CO", "Co", "Co+", "Co-"].map(label => ({
    hypothesis: "Investigate " + label, finding: "Excluded " + label, evidence_ref: "result_1",
  }));
  const blocked = await controller.update({ action: "block", expected_revision: task.revision,
    block_kind: "scientific_dead_end", reason: "All candidates excluded", resume_when: "New candidate",
    evidence_refs: ["result_1"], search_review: { attempts, alternatives: "None in scope",
      budget: "One run remaining", viable_routes: [] } }, "distinct-species", context);
  assert.deepEqual(blocked.block_details.search_review.attempts, attempts);
});

test("partial search closure cannot bypass the independent route review", async t => {
  const f = await fixture(t);
  const task = await f.begin();
  const params = { action: "propose_completion", expected_revision: task.revision, completion_outcome: "partial",
    completion: [f.assess(task, ["result_1"], "unmet")],
    stop_basis: { kind: "search_exhausted", reason: "Current plan finished", evidence_refs: ["result_1"] } };
  await assert.rejects(f.controller.update(params, "partial-without-review", context), { code: "task_search_review_required" });
  const search_review = { attempts: [{ hypothesis: "First route", finding: "Failed", evidence_ref: "result_1" }],
    alternatives: "Second route untested", budget: "Two attempts left", viable_routes: ["Second route"] };
  const assessment = params.completion[0].assessment_ref;
  await assert.rejects(f.controller.update({ ...params, stop_basis: { ...params.stop_basis, evidence_refs: [assessment] },
    search_review: { ...search_review, attempts: [{ ...search_review.attempts[0], evidence_ref: assessment }], viable_routes: [] } },
    "circular-review", context), { code: "task_search_review_invalid" });
  await assert.rejects(f.controller.update({ ...params, search_review }, "partial-with-route", context),
    { code: "task_replan_required" });
  assert.equal((await f.controller.current(context)).state, "active");
});

test("search exhaustion requires a settled managed job", async t => {
  const f = await fixture(t);
  const task = await f.begin();
  const assessment = f.assess(task, ["result_1"], "unmet");
  await assert.rejects(f.controller.update({
    action: "propose_completion",
    expected_revision: task.revision,
    completion_outcome: "partial",
    completion: [assessment],
    stop_basis: { kind: "search_exhausted", reason: "The only route was checked", evidence_refs: ["result_1"] },
    search_review: {
      attempts: [{ hypothesis: "Endpoint validation", finding: "No usable endpoint", evidence_ref: "result_1" }],
      alternatives: "Run the deterministic endpoint preflight as a managed Job",
      budget: "No calculation job was submitted",
      viable_routes: [],
    },
  }, "partial-without-managed-job", context), { code: "task_search_without_execution" });
});

test("search exhaustion accepts a collected terminal managed job and rejects cancelled or uncollected jobs", async t => {
  const f = await fixture(t);
  const task = await f.begin();
  let entered, finish;
  const ready = new Promise(resolve => { entered = resolve; });
  f.faux.setResponses([() => new Promise(resolve => { entered(); finish = () => resolve(fauxAssistantMessage("Closing the reviewed search")); })]);
  await f.controller.reconcile(); await ready;
  const assessment = f.assess(task, ["result_1"], "unmet");
  const params = {
    action: "propose_completion", expected_revision: task.revision, completion_outcome: "partial",
    completion: [assessment],
    stop_basis: { kind: "search_exhausted", reason: "The route was checked", evidence_refs: ["result_1"] },
    search_review: { attempts: [{ hypothesis: "Route", finding: "Failed", evidence_ref: "result_1" }],
      alternatives: "None", budget: "No remaining route", viable_routes: [] },
  };
  try {
    for (const value of [
      { state: "cancelled", collection_state: "complete" },
      { state: "failed", collection_state: "not_collected" },
      { state: "succeeded", collection_state: "partial" },
      { state: "failed", collection_state: "partial", output_validation: { errors: [{ error: "transport" }] } },
    ]) {
      f.jobStates.set("job_1", value);
      await assert.rejects(f.controller.update(params, `invalid-${value.state}-${value.collection_state}`, context),
        { code: "task_search_without_execution" });
    }
    f.jobStates.set("job_1", { state: "failed", collection_state: "partial" });
    const closed = await f.controller.update(params, "collected-terminal-job", context);
    assert.equal(closed.completion_outcome, "partial");
  } finally { finish(); }
  await f.conversation.waitForIdle(context);
});

test("withdraw a failed preflight without submitting a placeholder or dropping committed work", async t => {
  const f = await fixture(t);
  let task = await f.begin();
  const item = id => ({ id, work_id: id, resources: { cpus: 1, memory_mb: 512 } });
  const revise = (items, withdrawal, id) => f.controller.update({ action: "set_execution_plan",
    expected_revision: task.revision, execution_plan: { items, ...(withdrawal ? { withdrawal } : {}) } }, id, context);
  const withdrawal = { reason: "Constructed input failed preflight", evidence_ref: "result_1" };
  await assert.rejects(revise([], withdrawal, "no-previous"), { code: "execution_plan_invalid" });
  task = await revise([item("draft")], null, "initial");
  await assert.rejects(revise([], null, "no-proof"), { code: "execution_plan_invalid" });
  await assert.rejects(revise([], { ...withdrawal, evidence_ref: "result_999" }, "unknown-proof"), /unknown evidence/);
  task = await revise([], withdrawal, "retire-only");
  assert.deepEqual(task.execution_plan.items, []);
  assert.deepEqual(task.audit.at(-1).withdrawal.item_ids, ["draft"]);
  assert.equal(task.audit.at(-1).withdrawal.evidence_ref, "result_1");
  assert.equal(task.state, "active");
  task = await revise([item("submitted"), item("invalid")], null, "replan");
  f.jobStates.set("job_1", { state: "failed", collection_state: "complete", execution_item: { id: "submitted" } });
  task = await revise([item("alternative")], withdrawal, "replace");
  assert.deepEqual(task.audit.at(-1).withdrawal.item_ids, ["invalid"]);
  assert.deepEqual(task.execution_plan.items.map(row => row.id), ["alternative", "submitted"]);
  await assert.rejects(revise([item("alternative")], withdrawal, "cannot-retire-job"), { code: "execution_plan_invalid" });
});

test("scientific dead-end is rejected while the execution plan still has independent work", async t => {
  const f = await fixture(t);
  const task = await f.begin();
  await f.conversation.commit(async tx => {
    const doc = await tx.doc(UserTask, f.conversation.id, task.user_task_id, null);
    doc.execution_plan = { revision: 1, items: [
      { id: "failed", work_id: "failed", depends_on: [], input_artifact_ids: [], resources: { cpus: 1, memory_mb: 512 },
        selection: { target: { platform: "local", scheduler_entry: "main" }, route_digest: "sha256:" + "a".repeat(64) },
        placement_reason: "fixture", backend: null, acceptance: { mode: "scientific_result", reason: "Validate the candidate." }, completion: null },
      { id: "independent", work_id: "independent", depends_on: [], input_artifact_ids: [], resources: { cpus: 1, memory_mb: 512 },
        selection: { target: { platform: "local", scheduler_entry: "main" }, route_digest: "sha256:" + "a".repeat(64) },
        placement_reason: "fixture", backend: null, acceptance: { mode: "scientific_result", reason: "Validate the independent candidate." }, completion: null },
    ] };
  }, context);
  f.jobStates.set("job_failed", { state: "failed", execution_item: { id: "failed" } });
  const current = await f.controller.current(context);
  await assert.rejects(f.controller.update({ action: "block", expected_revision: current.revision,
    block_kind: "scientific_dead_end", reason: "The first candidate failed", resume_when: "A new route is identified.",
    evidence_refs: ["result_1"] }, "premature-dead-end", context), { code: "task_replan_required" });
  assert.equal((await f.controller.current(context)).state, "active");

  await assert.rejects(f.controller.update({
    action: "propose_completion",
    expected_revision: current.revision,
    completion_outcome: "partial",
    stop_basis: { kind: "search_exhausted", reason: "The first candidate failed", evidence_refs: ["result_1"] },
    completion: [f.assess(current, ["result_1"], "unmet")],
  }, "premature-partial", context), { code: "task_replan_required" });
  assert.equal((await f.controller.current(context)).state, "active");
});

test("uncollected or conflicted failed items keep scientific_dead_end and search_exhausted blocked until settled", async t => {
  for (const jobPatch of [
    { state: "failed", collection_state: "not_collected" },
    { state: "failed", collection_state: "partial" },
    { state: "failed", collection_state: "complete", execution_conflict: { code: "ambiguous_dispatch" } },
  ]) {
    const f = await fixture(t);
    const task = await f.begin();
    await f.conversation.commit(async tx => {
      const doc = await tx.doc(UserTask, f.conversation.id, task.user_task_id, null);
      doc.execution_plan = { revision: 1, items: [
        { id: "only", work_id: "only", depends_on: [], input_artifact_ids: [], resources: { cpus: 1, memory_mb: 512 },
          selection: { target: { platform: "local", scheduler_entry: "main" }, route_digest: "sha256:" + "a".repeat(64) },
          placement_reason: "fixture", backend: null, acceptance: { mode: "scientific_result", reason: "Validate the candidate." }, completion: null },
      ] };
    }, context);
    f.jobStates.set("job_only", { ...jobPatch, execution_item: { id: "only" } });
    const current = await f.controller.current(context);
    await assert.rejects(f.controller.update({
      action: "block",
      expected_revision: current.revision,
      block_kind: "scientific_dead_end",
      reason: "Candidate failed before collection/reconciliation",
      resume_when: "A new route is authorized.",
      evidence_refs: ["result_1"],
    }, `unsettled-block-${jobPatch.collection_state}-${Boolean(jobPatch.execution_conflict)}`, context), { code: "task_replan_required" });
    await assert.rejects(f.controller.update({
      action: "propose_completion",
      expected_revision: current.revision,
      completion_outcome: "partial",
      stop_basis: { kind: "search_exhausted", reason: "Candidate failed before collection/reconciliation", evidence_refs: ["result_1"] },
      completion: [f.assess(current, ["result_1"], "unmet")],
    }, `unsettled-partial-${jobPatch.collection_state}-${Boolean(jobPatch.execution_conflict)}`, context), { code: "task_replan_required" });
  }
});

test("appending an execution item during user recovery clears attention_required despite control_epoch bump", async t => {
  const clock = { value: 1000 }, env = await fixture(t, new MemoryStorage(), recoveryOptions(clock));
  await env.begin();
  env.faux.setResponses([transientFailure()]);
  await env.controller.reconcile(); await env.conversation.waitForIdle(context); await env.controller.reconcile();
  const entered = Promise.withResolvers(), finish = Promise.withResolvers();
  env.faux.setResponses([async () => {
    entered.resolve(); await finish.promise;
    return fauxAssistantMessage("Appended a fresh execution item");
  }]);
  await env.admission.submitUser({ requestId: "user-replan-recovery", content: "Continue and append a new candidate" }, context);
  await entered.promise;
  try {
    const current = await env.controller.current(context);
    assert.equal(current.execution_recovery.state, "attention_required");
    await env.controller.update({
      action: "set_execution_plan",
      expected_revision: current.revision,
      execution_plan: {
        items: [{
          id: "candidate_b",
          work_id: "candidate_b",
          depends_on: [],
          input_artifact_ids: [],
          resources: { cpus: 1, memory_mb: 512 },
          placement_reason: "Try an independent candidate after recovery",
          acceptance: { mode: "scientific_result", reason: "Validate candidate B." },
        }],
      },
    }, "append-candidate-b", context);
  } finally { finish.resolve(); }
  await env.conversation.waitForIdle(context);
  env.faux.setResponses([fauxAssistantMessage("Continuing after plan update")]);
  await env.controller.reconcile(); await env.conversation.waitForIdle(context);
  const task = await env.controller.current(context);
  assert.equal(task.execution_recovery, null);
  assert.ok(task.audit.some(item => item.action === "user_execution_recovered"));
});

test("historical request-blocked recovery also rejects non-quota resource_unavailable blockers", async t => {
  let blocked = false;
  const env = await fixture(t, new MemoryStorage(), {}, async () => blocked
    ? { block: "context_budget_exceeded: recovery fixture" }
    : undefined);
  await env.begin();
  blocked = true;
  await env.controller.reconcile();
  await env.conversation.waitForIdle(context);
  await env.controller.reconcile();
  await env.conversation.waitForIdle(context);
  blocked = false;
  env.faux.setResponses([
    async () => {
      const current = await env.controller.current(context);
      return taskControlCall({ action: "block", expected_revision: current.revision,
        block_kind: "resource_unavailable", reason: "The previous request was blocked.",
        resume_when: "The request is accepted.", evidence_refs: ["result_old"] });
    },
    fauxAssistantMessage("The recovery turn completed without blocking."),
  ]);
  await env.admission.submitUser({ requestId: "resume-blocked-resource", content: "Continue the existing research." }, context);
  await env.conversation.waitForIdle(context);
  const task = await env.controller.current(context);
  assert.equal(task.state, "active");
  assert.equal(task.block_details, null);
  assert.equal(task.audit.some(item => item.action === "block"), false);
});

test("the first created research Node becomes the task focus when no scope was set", async t => {
  const { controller, begin } = await fixture(t);
  const task = await begin();
  assert.deepEqual(task.research, { entry_node_ids: [], focus_node_ids: [] });
  const bound = await controller.bindResearchNode("node_1", context, task.user_task_id);
  assert.deepEqual(bound, { user_task_id: task.user_task_id,
    research: { entry_node_ids: ["node_1"], focus_node_ids: ["node_1"] }, auto_bound: true });
  assert.deepEqual((await controller.current(context)).research,
    { entry_node_ids: ["node_1"], focus_node_ids: ["node_1"] });
  assert.equal(await controller.bindResearchNode("node_2", context, task.user_task_id), null);
  assert.equal((await controller.current(context)).revision, task.revision, "automatic focus must not invalidate same-turn updates");
  const explicit = await controller.update({ action: "set_research", expected_revision: task.revision,
    research: { entry_node_ids: [], focus_node_ids: [] } }, "clear-scope", context);
  assert.equal(await controller.bindResearchNode("node_3", context, task.user_task_id), null, "explicit scope clearing takes precedence");
  assert.deepEqual((await controller.current(context)).research, explicit.research);
});

test("a Node creation finishing after task replacement cannot bind the new task", async t => {
  const { controller, begin } = await fixture(t);
  const task = await begin();
  const entered = Promise.withResolvers(), finish = Promise.withResolvers();
  const tools = createResearchTools({
    commandBridge: { async execute_command() { entered.resolve(); return finish.promise; } },
    getResearchTaskId: async ctx => (await controller.current(ctx))?.user_task_id ?? null,
    bindResearchNode: (nodeId, ctx, taskId) => controller.bindResearchNode(nodeId, ctx, taskId),
  });
  const pending = tools.find(tool => tool.name === "research_create").execute({ goal: "Inspect the old task route" },
    { callId: "race", coragent: { workspace_root: "/workspace", session_id: "session", operation_id: "create", principal: "root_agent" } }, context);
  await entered.promise;
  try {
    await controller.control({ user_task_id: task.user_task_id, action: "cancel", expected_revision: task.revision,
      request_id: "cancel-before-create", jobs: "keep" }, context);
    await controller.begin({ title: "New study", objective: "Investigate another route", source_submission_ids: [task.sources[0].submission_id],
      criteria: [{ id: "report", description: "Deliver the new study" }],
      next_action: "Read the new inputs." }, "replace-before-create", context);
  } finally { finish.resolve({ node: { id: "node_1", revision: 1 } }); }
  const reply = await pending;
  assert.equal(reply.details.result.task_research_binding, undefined);
  assert.deepEqual((await controller.current(context)).research, { entry_node_ids: [], focus_node_ids: [] });
});

const nodeId = n => `node_${n + 1}`;
const observed = (toolName, result) => [{ id: 200, model: [{ role: "toolResult", toolName, content: [], details: { result } }] }];

test("Research Brief lifecycle is an idempotent Task pointer and does not advance revision", async t => {
  const { controller, begin, conversation } = await fixture(t);
  let task = await begin();
  const review = { schema_version: "research-context/1", brief_id: "brief_state",
    state_digest: "sha256:state", brief_digest: "sha256:brief", availability: "available",
    projection_status: "complete", refresh_reason: "initial" };
  const revision = task.revision;
  task = await controller.recordResearchContext(review, context, task.user_task_id);
  assert.equal(task.revision, revision);
  const { schema_version, ...pointer } = review;
  assert.deepEqual(task.research_context, { ...pointer, updated_at: task.research_context.updated_at });
  const again = await controller.recordResearchContext(review, context, task.user_task_id);
  assert.equal(again.revision, revision);
  assert.deepEqual(projectUserTask(again).research_context, task.research_context);
  await conversation.commit(async tx => {
    const stored = await tx.doc(UserTask, conversation.id, task.user_task_id, null);
    stored.research_context.internal_metadata = { trace: "private-context-trace" };
  }, context);
  const saved = await controller.current(context);
  assert.ok(saved.research_context.internal_metadata);
  assert.deepEqual(projectUserTask(saved).research_context, task.research_context,
    "public context metadata must not expose extra fields from durable storage");
});

test("research binding has one bounded write path, preserves task control and allows shared Nodes", async t => {
  const { controller, begin, kernel, calls } = await fixture(t);
  let task = await begin();
  const research = { entry_node_ids: Array.from({ length: 128 }, (_, n) => nodeId(n)), focus_node_ids: [nodeId(999)] };
  const request = { action: "set_research", expected_revision: task.revision, research };
  task = await controller.update(request, "bind", context);
  assert.deepEqual(await controller.update(request, "bind", context), task);
  assert.equal(task.progress_version, 0);
  assert.equal(task.state, "active");
  assert.deepEqual((await controller.read({ user_task_id: task.user_task_id }, context)).research, research);
  const projection = projectUserTask(task);
  assert.equal(projection.research.entry_node_ids.length, 8);
  assert.equal(projection.research.entry_nodes_omitted, 120);
  for (const invalid of [undefined, {}, { ...research, entry_node_ids: [nodeId(1), nodeId(1)] },
    { ...research, entry_node_ids: [...research.entry_node_ids, nodeId(128)] },
    { ...research, focus_node_ids: Array.from({ length: 17 }, (_, n) => nodeId(n)) },
    { ...research, focus_node_ids: ["result_1"] }]) {
    await assert.rejects(controller.update({ action: "set_research", expected_revision: task.revision, research: invalid }, "invalid", context), { code: "task_research_invalid" });
  }
  await assert.rejects(controller.update({ action: "progress", expected_revision: task.revision, research, evidence_refs: ["result_1"] }, "wrong-action", context), { code: "task_research_invalid" });
  const original = kernel.execute_command;
  kernel.execute_command = async (method, params) => {
    if (method === "research_read" && params.ref === nodeId(404)) throw new Error("Node not found in this workspace");
    return original(method, params);
  };
  await assert.rejects(controller.update({ action: "set_research", expected_revision: task.revision,
    research: { entry_node_ids: [nodeId(404)], focus_node_ids: [] } }, "foreign", context), /not found/);
  assert.equal((await controller.current(context)).revision, task.revision);
  await controller.control({ user_task_id: task.user_task_id, expected_revision: task.revision, action: "cancel", jobs: "keep", request_id: "finish-first" }, context);
  const next = await controller.begin({ title: "Reuse", objective: "A different question", source_submission_ids: [task.sources[0].submission_id], criteria: [{ id: "answer", description: "Answer" }] }, "next", context);
  await controller.update({ action: "set_research", expected_revision: next.revision, research }, "bind-shared", context);
  assert.deepEqual((await controller.read({ user_task_id: task.user_task_id }, context)).research, research);
  assert.ok(calls.filter(call => call.command === "research_read").every(call => call.params.field === "status"));
});

test("fixed evidence is counted once across tools, reference combinations, content aliases and restart", async t => {
  const { controller, begin, artifacts, harness, conversation, admission, kernel } = await fixture(t);
  await begin();
  const progress = async (refs, id) => controller.update({ action: "progress", expected_revision: (await controller.current(context)).revision, evidence_refs: refs }, id, context);
  await controller.observeToolResults(observed("research_result", { result: { id: "result_1" } }), context);
  await progress(["result_1"], "same");
  await progress(["result_1", "result_2"], "combination");
  await progress(["result_2"], "subset");
  assert.equal((await controller.current(context)).progress_version, 2);
  artifacts.set("art_1", "ab".repeat(32)); artifacts.set("art_2", "sha256:" + "ab".repeat(32));
  await controller.observeToolResults(observed("artifact_create", { artifact_id: "art_1", sha256: "ab".repeat(32) }), context);
  await progress(["art_2"], "alias");
  assert.equal((await controller.current(context)).progress_version, 3);
  for (let n = 3; n < 140; n++) await controller.observeToolResults(observed("research_result", { result: { id: `result_${n}` } }), context);
  const task = await controller.current(context);
  assert.equal(task.progress_identities.length, 140);
  await controller.close();
  const reopened = createTaskController({ harness, conversation, admission, LiveDoc, InboxDoc, kernel, queryKernel: kernel, workspaceId: "workspace", sessionId: "session", context });
  t.after(() => reopened.close());
  await reopened.update({ action: "progress", expected_revision: task.revision, evidence_refs: ["result_1", "result_2", "art_2"] }, "after-restart", context);
  await reopened.observeToolResults(observed("research_result", { result: { id: "result_1" } }), context);
  assert.equal((await reopened.current(context)).progress_version, task.progress_version);
});

test("committed updates replay before external validation, even after another task replaces their owner", async t => {
  const { controller, begin, kernel, jobStates } = await fixture(t);
  const original = await begin();
  const binding = { action: "set_research", expected_revision: original.revision,
    research: { entry_node_ids: [nodeId(1)], focus_node_ids: [] } };
  const bound = await controller.update(binding, "bind-replay", context);
  jobStates.set("job_original", "running");
  const progress = { action: "progress", expected_revision: bound.revision, evidence_refs: ["job_original"] };
  const progressed = await controller.update(progress, "progress-replay", context);
  await controller.control({ user_task_id: progressed.user_task_id, expected_revision: progressed.revision,
    action: "cancel", jobs: "keep", request_id: "cancel-original" }, context);
  jobStates.clear();
  const next = await controller.begin({ title: "New assignment", objective: "Investigate a separate question",
    source_submission_ids: [original.sources[0].submission_id], criteria: [{ id: "new", description: "New evidence" }] }, "next-assignment", context);
  let externalReads = 0;
  kernel.execute_command = async () => { externalReads += 1; throw new Error("Memory temporarily unavailable"); };
  assert.deepEqual(await controller.update(binding, "bind-replay", context), bound);
  assert.deepEqual(await controller.update(progress, "progress-replay", context), progressed);
  await assert.rejects(controller.update({ ...binding, research: { entry_node_ids: [], focus_node_ids: [] } }, "bind-replay", context), { code: "request_id_reused" });
  await assert.rejects(controller.update({ ...progress, evidence_refs: ["job_other"] }, "progress-replay", context), { code: "request_id_reused" });
  assert.equal(externalReads, 0);
  assert.deepEqual(await controller.current(context), next);
  await assert.rejects(controller.update({ ...binding, expected_revision: next.revision }, "new-binding", context), /Memory temporarily unavailable/);
  assert.equal(externalReads, 1, "new operations still perform their required validation");
});

test("a combined assessment identifies the missing top-level criterion without changing the task", async t => {
  const { controller, begin, artifacts, assess } = await fixture(t);
  const task = await begin();
  const item = assess(task, ["result_1"]);
  const artifact = artifacts.get(item.assessment_ref);
  const assessment = JSON.parse(artifact.content);
  delete assessment.criterion_id;
  assessment.criteria = [{ criterion_id: item.criterion_id }];
  artifact.content = JSON.stringify(assessment);
  artifact.sha256 = createHash("sha256").update(artifact.content).digest("hex");
  await assert.rejects(controller.update({ action: "propose_completion", expected_revision: task.revision,
    completion_outcome: "full", completion: [item] }, "combined-assessment", context),
  { code: "task_assessment_invalid", message: /top-level criterion_id="report".*separate assessment/ });
  assert.deepEqual(await controller.current(context), task);
});

test("canonical Artifact IDs deduplicate progress and support completion", async t => {
  const { controller, begin, artifacts, calls, conversation, faux, assess } = await fixture(t);
  await begin();
  const artifactId = "art_1", digest = "ab".repeat(32);
  artifacts.set(artifactId, digest); artifacts.set("art_1", "sha256:" + digest);
  let task = await controller.current(context);
  task = await controller.update({ action: "progress", expected_revision: task.revision, evidence_refs: [artifactId] }, "canonical-artifact", context);
  assert.deepEqual(calls.at(-1), { command: "artifact_read", params: { artifact_id: artifactId, limit: 1 } });
  task = await controller.update({ action: "progress", expected_revision: task.revision, evidence_refs: ["art_1", artifactId] }, "both-artifact-selectors", context);
  await controller.observeToolResults(observed("artifact_register", { artifact_id: artifactId, sha256: digest }), context);
  assert.deepEqual((await controller.current(context)).progress_identities, [`artifact:${digest}`]);
  assert.equal((await controller.current(context)).progress_version, 1);
  let entered, finish;
  const ready = new Promise(resolve => { entered = resolve; });
  faux.setResponses([() => new Promise(resolve => { entered(); finish = () => resolve(fauxAssistantMessage("The report is retained.")); })]);
  await controller.reconcile(); await ready;
  task = await controller.current(context);
  try {
    task = await controller.update({ action: "propose_completion", expected_revision: task.revision,
      completion_outcome: "full", completion: [assess(task, [artifactId])] }, "canonical-artifact-completion", context);
    assert.equal(task.state, "completing");
  } finally { finish(); }
  await conversation.waitForIdle(context); await controller.reconcile();
  assert.equal((await controller.current(context)).state, "completed");
  assert.ok(calls.some(call => call.command === "artifact_read" && call.params.artifact_id === "art_1"));
  assert.ok(!calls.some(call => call.command === "research_read" && call.params.ref === artifactId));
});

test("new planning records and changing evidence combinations cannot hide an idle research loop", async t => {
  const { controller, conversation, faux, begin } = await fixture(t);
  await begin();
  for (let n = 0; n < 3; n++) {
    faux.setResponses([fauxAssistantMessage("Revise the plan again")]);
    await controller.reconcile(); await conversation.waitForIdle(context);
    await controller.observeToolResults(observed("research_create", { node: { id: nodeId(n) } }), context);
    await controller.observeToolResults(observed("research_update", { ref: `note_${n}` }), context);
    let task = await controller.current(context);
    await controller.update({ action: "set_research", expected_revision: task.revision,
      research: { entry_node_ids: [nodeId(n)], focus_node_ids: [] } }, `bind-${n}`, context);
    task = await controller.current(context);
    await controller.update({ action: "progress", expected_revision: task.revision, evidence_refs: [nodeId(n), `note_${n}`] }, `planning-${n}`, context);
  }
  faux.setResponses([fauxAssistantMessage("Reassess the method without inventing evidence")]);
  await controller.reconcile(); await conversation.waitForIdle(context);
  const task = await controller.current(context);
  assert.equal(task.state, "active"); assert.equal(task.progress_version, 0);
  assert.equal(task.continuation.no_progress, 3);
  assert.equal(task.continuation.sequence, 4);
  await assert.rejects(controller.update({ action: "propose_completion", expected_revision: task.revision,
    completion_outcome: "full", completion: [{ criterion_id: "report", status: "met", assessment_ref: "art_100", evidence_refs: [nodeId(1)] }] }, "node-completion", context), { code: "task_completion_evidence_invalid" });
});

test("Job progress recognizes real milestones once, not status polls or reconciliation timestamps", async t => {
  const { controller, begin, jobStates, kernel } = await fixture(t);
  await begin(); jobStates.set("job_1", "running");
  await controller.observeToolResults(observed("job_start", { job_id: "job_1", submitted_at: "2026-10-10" }), context);
  let task = await controller.current(context);
  await controller.update({ action: "progress", expected_revision: task.revision, evidence_refs: ["job_1"] }, "same-job", context);
  await controller.observeToolResults(observed("job_status", { job_id: "job_1", state: "running", observed_at: "later" }), context);
  assert.equal((await controller.current(context)).progress_version, 1);
  jobStates.set("job_1", "failed");
  await controller.observeToolResults(observed("job_status", { job_id: "job_1", state: "failed" }), context);
  await controller.observeToolResults(observed("job_reconcile", { job_id: "job_1", state: "failed", observed_at: "newer" }), context);
  await controller.observeToolResults(observed("job_collect", { job_id: "job_1", status: { state: "failed" }, result_receipt: { collection_state: "partial" } }), context);
  assert.equal((await controller.current(context)).progress_version, 2);
  const original = kernel.execute_command;
  kernel.execute_command = async (method, params) => method === "job_list"
    ? { jobs: [{ job_id: "job_1", state: "failed", collection_state: "complete", latest_result_receipt_ref: "job_result_fixed" }], next_cursor: null }
    : original(method, params);
  await controller.observeToolResults(observed("job_collect", { job_id: "job_1", status: { state: "failed" }, result_receipt: { collection_state: "complete" } }), context);
  task = await controller.current(context);
  await controller.update({ action: "progress", expected_revision: task.revision, evidence_refs: ["job_1"] }, "collected-again", context);
  assert.equal((await controller.current(context)).progress_version, 3);
  assert.deepEqual(task.progress_identities, ["job:job_1:accepted", "job:job_1:terminal", "job:job_1:collected"]);
});

test("a pause during external Node validation wins before the Pi commit", async t => {
  const { controller, begin, kernel } = await fixture(t);
  const task = await begin();
  let entered, finish;
  const started = new Promise(resolve => { entered = resolve; });
  kernel.execute_command = async (_method, params) => { entered(); await new Promise(resolve => { finish = resolve; }); return { node_id: params.ref }; };
  const binding = controller.update({ action: "set_research", expected_revision: task.revision,
    research: { entry_node_ids: [nodeId(1)], focus_node_ids: [] } }, "racing-bind", context);
  await started;
  await controller.control({ user_task_id: task.user_task_id, expected_revision: task.revision, action: "pause", request_id: "pause-validation" }, context);
  finish();
  await assert.rejects(binding, { code: "task_revision_conflict" });
  assert.equal((await controller.current(context)).state, "paused");
  assert.deepEqual((await controller.current(context)).research.entry_node_ids, []);
});

test("automatic evidence observation cannot overwrite pause or reset progress after it", async t => {
  const { controller, begin, kernel } = await fixture(t);
  const task = await begin();
  let entered, finish;
  const ready = new Promise(resolve => { entered = resolve; });
  kernel.execute_command = async method => { assert.equal(method, "job_list"); entered(); await new Promise(resolve => { finish = resolve; }); return { jobs: [{ job_id: "job_racing", state: "running" }], next_cursor: null }; };
  const observing = controller.observeToolResults(observed("job_start", { job_id: "job_racing", submitted_at: "2026-10-10" }), context);
  await ready;
  await controller.control({ user_task_id: task.user_task_id, expected_revision: task.revision, action: "pause", request_id: "pause-progress" }, context);
  finish(); await observing;
  const current = await controller.current(context);
  assert.equal(current.state, "paused");
  assert.equal(current.progress_version, 0);
  assert.deepEqual(current.progress_identities, []);
});

test("automatic observation skips historical Jobs while crediting current evidence without reading it again", async t => {
  const { controller, begin, kernel } = await fixture(t);
  await begin();
  let ownershipReads = 0;
  kernel.execute_command = async method => {
    assert.equal(method, "job_list", "persisted Result and Artifact successes must not trigger another payload read");
    ownershipReads += 1;
    return { jobs: [{ job_id: "job_current", state: "running" }], next_cursor: null };
  };
  await controller.observeToolResults([
    ...observed("job_status", { job_id: "job_historical", state: "succeeded" }),
    ...observed("job_collect", { job_id: "job_historical", status: { state: "succeeded" }, result_receipt: { collection_state: "complete" } }),
    ...observed("job_status", { job_id: "job_current", state: "running" }),
    ...observed("job_status", { job_id: "job_current", state: "running" }),
    ...observed("research_result", { result: { id: "result_current" } }),
    ...observed("artifact_create", { artifact_id: "art_1", sha256: "ab".repeat(32), size_bytes: 100_000_000 }),
    ...observed("artifact_register", { artifact_id: "art_2", sha256: "ab".repeat(32), size_bytes: 100_000_000 }),
  ], context);
  const task = await controller.current(context);
  assert.equal(ownershipReads, 1);
  assert.equal(task.progress_version, 1);
  assert.deepEqual(new Set(task.progress_identities), new Set(["result:result_current", `artifact:${"ab".repeat(32)}`, "job:job_current:accepted"]));
  assert.ok(!task.progress.evidence_refs.includes("job_historical"));
  await assert.rejects(controller.update({ action: "progress", expected_revision: task.revision,
    evidence_refs: ["job_historical"] }, "foreign-progress", context), { code: "task_evidence_invalid" });
  await controller.observeToolResults(observed("artifact_register", { artifact_id: "art_3", sha256: "ab".repeat(32) }), context);
  assert.equal((await controller.current(context)).progress_version, 1);
});

test("old task schema is rejected rather than initialized or migrated", async t => {
  const { controller, begin, conversation } = await fixture(t);
  const task = await begin();
  for (const version of [1,5]) {
    await conversation.commit(async tx => { const stored = await tx.doc(UserTask, conversation.id, task.user_task_id, null); stored.schema_version = `coragent-user-task/${version}`; }, context);
    await assert.rejects(controller.current(context), { code: "task_schema_unsupported" });
  }
});

test("concrete Job waits do not generate inputs and reconcile already finished Jobs", async t => {
  const { controller, conversation, faux, begin, jobStates } = await fixture(t);
  let task = await begin(); jobStates.set("job_1", "running");
  task = await controller.update({ expected_revision: task.revision, action: "wait", next_action: "Collect the waited Jobs and inspect their scientific evidence.", wait: { job_ids: ["job_1"], mode: "all" } }, "wait", context);
  await controller.reconcile(); await controller.reconcile();
  assert.equal((await controller.current(context)).continuation.sequence, 0);
  jobStates.set("job_1", "succeeded");
  faux.setResponses([fauxAssistantMessage("Analyze the finished Job")]);
  await controller.reconcile(); await conversation.waitForIdle(context);
  assert.equal((await controller.current(context)).continuation.sequence, 1);
});

test("unknown observations do not spend model turns and real completion still wakes any", async t => {
  const { controller, begin, jobStates, conversation, faux } = await fixture(t);
  const task = await begin();
  jobStates.set("job_1", "running");
  jobStates.set("job_2", "running");
  const waiting = await controller.update({ expected_revision: task.revision, action: "wait",
    next_action: "Collect the first result.", wait: { mode: "any", job_ids: ["job_1", "job_2"] } }, "wait", context);
  const events = [{ event_id: "event_1", event: { user_task_id: task.user_task_id } }];
  for (const state of ["unknown", { state: "unknown", observation_gap: { since: new Date().toISOString() } }, "running"]) {
    jobStates.set("job_1", state);
    await controller.reconcile();
    assert.equal((await controller.prepareJobEvents(events, context)).deferred.code, "task_waiting");
    assert.deepEqual(await controller.current(context), waiting);
  }
  jobStates.set("job_1", "unknown");
  jobStates.set("job_2", "failed");
  faux.setResponses([fauxAssistantMessage("Inspect the failed calculation")]);
  await controller.reconcile();
  await conversation.waitForIdle(context);
  assert.equal((await controller.current(context)).continuation.sequence, 1);
});

test("persistent uncertainty permits one recovery per gap across re-waits and restart", async t => {
  let now = Date.parse("2026-01-01T00:00:00Z");
  const f = await fixture(t, new MemoryStorage(), { enabled: false, now: () => now });
  let task = await f.begin();
  const wait = request => f.controller.update({ expected_revision: task.revision, action: "wait",
    next_action: "Inspect both results.", wait: { mode: "all", job_ids: ["job_1", "job_2"] } }, request, context);
  const lost = { state: "unknown", observation_gap: { since: new Date(now).toISOString() } };
  f.jobStates.set("job_1", lost);
  f.jobStates.set("job_2", "succeeded");
  task = await wait("wait");
  now += 299_999;
  await f.controller.reconcile();
  assert.equal((await f.controller.current(context)).state, "waiting");
  now++;
  await f.controller.reconcile();
  task = await f.controller.current(context);
  assert.equal(task.state, "active");
  assert.equal(task.audit.at(-1).action, "wait_reconcile");
  assert.deepEqual(task.audit.at(-1).job_ids, ["job_1"]);
  task = await wait("wait-again");
  await f.reopen();
  now += 3_600_000;
  f.jobStates.set("job_1", { ...lost, error: "different timeout" });
  await f.controller.reconcile();
  assert.deepEqual(await f.controller.current(context), task);
  f.jobStates.set("job_1", { state: "unknown", observation_gap: {
    since: new Date(now).toISOString(), receipt_missing: true,
  } });
  await f.controller.reconcile();
  task = await f.controller.current(context);
  assert.equal(task.audit.at(-1).action, "wait_reconcile", "a new missing receipt needs prompt recovery");
  task = await wait("wait-for-terminal");
  f.jobStates.set("job_1", "cancelled");
  await f.controller.reconcile();
  assert.equal((await f.controller.current(context)).audit.at(-1).action, "wait_ready");
});

test("a missing receipt keeps its one-time recovery hint through continuation cleanup", async t => {
  const f = await fixture(t);
  await f.begin();
  const submit = t.mock.method(f.admission, "submitInternal");
  const run = async () => {
    f.faux.setResponses([fauxAssistantMessage("Inspect existing evidence")]);
    await f.controller.reconcile();
    await f.conversation.waitForIdle(context);
    return f.controller.current(context);
  };
  const task = await run();
  assert.ok(task.continuation.reservation);
  const since = new Date().toISOString();
  f.jobStates.set("job_1", { state: "unknown", observation_gap: { since, receipt_missing: true } });
  await f.controller.update({ expected_revision: task.revision, action: "wait",
    next_action: "Check the dispatch.", wait: { mode: "any", job_ids: ["job_1"] } }, "wait", context);

  const recovered = await run();
  assert.deepEqual(recovered.wait_recoveries, { job_1: since });
  assert.match(submit.mock.calls[1].arguments[0].content, /Job status is uncertain for job_1\. Reconcile the original dispatch/);
  const next = await run();
  assert.equal(next.continuation.sequence, 3);
  assert.doesNotMatch(submit.mock.calls[2].arguments[0].content, /Job status is uncertain/);
});

for (const superseded of [false, true]) test(`deferred recovery hint survives restart only for the same control epoch (superseded=${superseded})`, async t => {
  const f = await fixture(t);
  const task = await f.begin();
  f.jobStates.set("job_1", { state: "unknown", observation_gap: {
    since: new Date().toISOString(), receipt_missing: true,
  } });
  await f.controller.update({ expected_revision: task.revision, action: "wait",
    next_action: "Check the dispatch.", wait: { mode: "any", job_ids: ["job_1"] } }, "wait", context);
  const submit = t.mock.method(f.admission, "submitInternal");
  submit.mock.mockImplementationOnce(async () => { throw Object.assign(new Error("busy"), { code: "busy" }); });
  await f.controller.reconcile();
  assert.equal((await f.controller.current(context)).continuation.sequence, 0);
  await f.reopen();
  if (superseded) {
    f.faux.setResponses([fauxAssistantMessage("Inspect new evidence")]);
    await f.admission.submitUser({ requestId: "new-input", content: "Review the updated report" }, context);
    await f.conversation.waitForIdle(context);
  }
  f.faux.setResponses([fauxAssistantMessage("Continue the research")]);
  await f.controller.reconcile();
  await f.conversation.waitForIdle(context);
  assert.equal((await f.controller.current(context)).continuation.sequence, 1);
  assert.equal(submit.mock.calls[1].arguments[0].content.includes("Job status is uncertain for job_1"), !superseded);
});

test("Monitor admission consumes the same recovery as controller reconciliation", async t => {
  const f = await fixture(t);
  let task = await f.begin();
  f.jobStates.set("job_1", { state: "unknown", observation_gap: {
    since: new Date().toISOString(), receipt_missing: true,
  } });
  const wait = request => f.controller.update({ expected_revision: task.revision, action: "wait",
    next_action: "Check the recovered receipt.", wait: { mode: "any", job_ids: ["job_1"] } }, request, context);
  task = await wait("wait");
  const events = [{ event_id: "event_1", event: { user_task_id: task.user_task_id } }];
  const { basis } = await f.controller.prepareJobEvents(events, context);
  f.faux.setResponses([fauxAssistantMessage("Checked the original dispatch")]);
  await f.admission.submitInternal({ requestId: "monitor-recovery", producer: "job_manager",
    content: "Check the missing receipt", identity: { event_ids: ["event_1"] },
    basis: { ...basis, task_owners: [task.user_task_id] } }, context);
  await f.conversation.waitForIdle(context);
  task = await f.controller.current(context);
  assert.equal(task.state, "active");
  task = await wait("recheck");
  await f.controller.reconcile();
  assert.equal((await f.controller.prepareJobEvents(events, context)).deferred.code, "task_waiting");
  assert.equal((await f.controller.current(context)).continuation.sequence, 1);
});

test("Job wait and next action persist together without retaining an earlier continuation", async t => {
  const env = await fixture(t, new MemoryStorage(), { enabled: false });
  let task = await env.begin({ next_action: "Inspect job_a and choose a transition-state candidate." });
  env.jobStates.set("job_a", "succeeded");
  env.jobStates.set("job_b", "running");
  const nextAction = "Collect job_b and check its imaginary mode before deciding whether to run IRC.";
  const params = { expected_revision: task.revision, action: "wait",
    wait: { job_ids: ["job_b"], mode: "all" }, next_action: nextAction };
  for (const next_action of [undefined, "", " \n\t ", 123]) {
    await assert.rejects(env.controller.update({ ...params, next_action }, "invalid-continuation", context), { code: "task_wait_invalid" });
    assert.deepEqual(await env.controller.current(context), task, "invalid continuation must not change Task state, revision or wait");
  }
  task = await env.controller.update(params, "wait-new-evidence", context);
  assert.equal(task.next_action, nextAction);
  assert.equal(task.state, "waiting");
  assert.deepEqual(task.wait, params.wait);
  await assert.rejects(env.controller.update({ ...params, expected_revision: task.revision,
    wait: { job_ids: ["job_foreign"], mode: "all" }, next_action: "Inspect foreign evidence." },
  "invalid-job-wait", context), { code: "task_wait_invalid" });
  assert.deepEqual(await env.controller.current(context), task, "invalid Job ownership must not replace the next action");
  await env.reopen();
  assert.deepEqual(await env.controller.current(context), task, "both fields must be recovered from the durable Task");
  env.jobStates.set("job_b", "succeeded");
  await env.controller.reconcile();
  const ready = await env.controller.current(context);
  assert.equal(ready.state, "active");
  assert.equal(ready.wait, null);
  assert.equal(ready.next_action, nextAction, "wake-up preserves the action saved with the completed wait");
});

test("Task and Monitor reads preserve waiting state and use isolated persisted Job queries", async t => {
  let jobs = [{ job_id: "job_1", state: "running" }];
  const queries = [];
  const queryKernel = { async execute_command(command, params) {
    assert.equal(command, "job_list");
    queries.push(params);
    return { jobs, next_cursor: null };
  } };
  const { controller, begin, kernel, harness, conversation } = await fixture(t, new MemoryStorage(), { queryKernel, enabled: false });
  let task = await begin();
  task = await controller.update({ expected_revision: task.revision, action: "wait", next_action: "Collect the waited Jobs and inspect their scientific evidence.",
    wait: { job_ids: ["job_1"], mode: "all" } }, "wait-isolated", context);
  // A slow execution worker must not be needed to read Task or Monitor state.
  kernel.execute_command = async command => { throw new Error(`Execution worker unavailable: ${command}`); };
  jobs = [{ job_id: "job_1", state: "succeeded" }];
  queries.length = 0;
  for (const read of [() => controller.current(context), () => controller.read({ user_task_id: task.user_task_id }, context),
    async () => (await controller.snapshot(context)).task]) {
    const observed = await read();
    assert.equal(observed.state, "waiting");
    assert.equal(observed.revision, task.revision);
    assert.deepEqual(observed.audit, task.audit);
  }
  assert.equal(queries.length, 0, "reading Task lifecycle does not settle its wait");
  const monitor = createMonitorService({ controller, harness, conversation, queryKernel,
    workspaceId: "workspace", sessionId: "session", LiveDoc });
  const overview = await monitor.handle({ method: "monitor/overview" }, context);
  assert.equal(overview.error, null);
  assert.equal(overview.result.task.state, "waiting");
  assert.deepEqual(overview.result.jobs.counts, { running: 0, queued: 0, unknown: 0, total: 1 });
  assert.equal(queries.length, 1);
  await controller.reconcile();
  const reconciled = await controller.current(context);
  assert.equal(reconciled.state, "active", "background reconciliation advances the completed wait");
  assert.equal(reconciled.continuation.sequence, 0, "disabled continuation does not submit a model run");
});

test("waiting for all Jobs requires every persisted Job and honors all result pages", async t => {
  let includeSecond = false;
  const queryKernel = { async execute_command(command, params) {
    assert.equal(command, "job_list");
    return params.cursor
      ? { jobs: includeSecond ? [{ job_id: "job_2", state: "succeeded" }] : [], next_cursor: null }
      : { jobs: [{ job_id: "job_1", state: "succeeded" }], next_cursor: "job_1" };
  } };
  const { controller, begin } = await fixture(t, new MemoryStorage(), { queryKernel, enabled: false });
  let task = await begin();
  includeSecond = true;
  task = await controller.update({ expected_revision: task.revision, action: "wait", next_action: "Collect the waited Jobs and inspect their scientific evidence.",
    wait: { job_ids: ["job_1", "job_2"], mode: "all" } }, "wait-pages", context);
  includeSecond = false;
  await controller.reconcile();
  assert.equal((await controller.current(context)).state, "waiting", "missing observations cannot satisfy all-Jobs waits");
  includeSecond = true;
  await controller.reconcile();
  assert.equal((await controller.current(context)).state, "active");
});

test("native abort persists pause and control retries are idempotent", async t => {
  const { controller, conversation, native, faux, begin } = await fixture(t);
  await begin();
  let entered;
  const ready = new Promise(resolve => { entered = resolve; });
  faux.setResponses([(_ctx, options) => new Promise((_, reject) => {
    entered(); options.signal.addEventListener("abort", () => reject(options.signal.reason), { once: true });
  })]);
  await controller.reconcile(); await ready;
  await native.abort(context); await conversation.waitForIdle(context);
  let task = await controller.current(context);
  assert.equal(task.state, "paused");
  await controller.reconcile(); assert.equal((await controller.current(context)).continuation.sequence, 1);
  const control = { user_task_id: task.user_task_id, action: "resume", expected_revision: task.revision, request_id: "resume" };
  const result = await controller.control(control, context);
  assert.deepEqual(await controller.control(control, context), result);
  await assert.rejects(controller.control({ ...control, action: "pause" }, context), { code: "request_id_reused" });
});

test("a negative theoretical Result completes a zero-Job task only after the final Pi answer", async t => {
  const { controller, conversation, faux, begin, kernel, calls, assess } = await fixture(t);
  await begin(); let finish, entered;
  const original = kernel.execute_command;
  kernel.execute_command = async (method, params) => method === "research_read"
    ? { ref: params.ref, result: { id: params.ref, observation: "Derived counterexample", conclusion: "The proposed statement does not hold" } }
    : original(method, params);
  const ready = new Promise(resolve => { entered = resolve; });
  faux.setResponses([() => new Promise(resolve => { entered(); finish = () => resolve(fauxAssistantMessage("The final report")); })]);
  await controller.reconcile(); await ready;
  let task = await controller.current(context);
  await assert.rejects(controller.update({ expected_revision: task.revision, action: "propose_completion", completion: [] }, "incomplete", context), { code: "task_completion_incomplete" });
  task = await controller.update({ expected_revision: task.revision, action: "propose_completion", completion_outcome: "full", completion: [assess(task, ["result_1", nodeId(1)])] }, "complete", context);
  assert.equal(task.state, "completing");
  finish(); await conversation.waitForIdle(context); await controller.reconcile();
  assert.equal((await controller.current(context)).state, "completed");
  assert.equal(calls.some(call => call.command === "job_start"), false);
});

test("task sources reject internal continuations and Monitor queries never resume work", async t => {
  const fixtureValue = await fixture(t);
  const { controller, conversation, faux, begin, admission, harness, kernel } = fixtureValue;
  const task = await begin(); faux.setResponses([fauxAssistantMessage("partial")]);
  await controller.reconcile(); await conversation.waitForIdle(context);
  const automatic = await admission.status(`task:${task.user_task_id}:continue:1`, context);
  await assert.rejects(controller.begin({ title: "fake", objective: "fake", source_submission_ids: [String(automatic.id)], criteria: [] }, "fake", context), { code: "task_source_invalid" });
  const service = createMonitorService({ controller, harness, conversation, queryKernel: kernel, workspaceId: "workspace", sessionId: "session", LiveDoc });
  for (const method of ["monitor/overview", "monitor/tasks", "monitor/health", "monitor/jobs", "monitor/runs"]) {
    assert.equal((await service.handle({ method, params: {} }, context)).error, null);
  }
  assert.equal((await controller.current(context)).continuation.sequence, 1);
  assert.equal((await service.handle({ method: "monitor/overview", params: { session_id: "other" } }, context)).error.code, "monitor_scope_mismatch");
});

test("durable tool progress resets idle-loop protection without mandatory task checkpoints", async t => {
  const { controller, conversation, faux, begin } = await fixture(t);
  await begin();
  for (let round = 0; round < 5; round++) {
    faux.setResponses([fauxAssistantMessage("Partial report")]);
    await controller.reconcile(); await conversation.waitForIdle(context);
    await controller.observeToolResults([{ id: 100 + round, model: [{ role: "toolResult", toolName: "research_result", isError: false,
      details: { result: { result: { id: `result_${round}` } } }, content: [] }] }], context);
  }
  assert.equal((await controller.current(context)).state, "active");
  assert.equal((await controller.current(context)).continuation.no_progress, 0);
  assert.equal((await controller.current(context)).progress_version, 5);
  const before = (await controller.current(context)).revision;
  await controller.observeToolResults([{ id: 104, model: [{ role: "toolResult", toolName: "research_result", isError: false,
    details: { result: { result: { id: "result_4" } } }, content: [] }] }], context);
  assert.equal((await controller.current(context)).revision, before);
});

test("canonical task tools run through the trusted Harness envelope", async t => {
  const { controller, conversation, faux, admission } = await fixture(t);
  faux.setResponses([fauxAssistantMessage("begin")]);
  const input = await admission.submitUser({ requestId: "source", content: "Complete the research" }, context);
  await conversation.waitForIdle(context);
  const toolContext = createToolExecutionContext({ workspace_root: "/workspace", session_id: "session", operation_id: null,
    allowed_authorities: ["task_control"], allowed_effects: ["read", "task_write"] });
  const [begin, read] = createTaskTools(() => controller).map(tool => wrapToolForHarness(tool, { toolContext,
    invocation: api => ({ workspaceRoot: "/workspace", sessionId: "session", operationId: String(api.taskId) }) }));
  const result = await begin.execute({ title: "Work", objective: "Complete research", source_submission_ids: [String(input.id)],
    criteria: [{ id: "report", description: "Deliver a report" }],
    next_action: "Read the requirements and collect the first evidence." }, { taskId: 99, callId: "begin" }, context);
  assert.equal(result.isError, undefined);
  assert.equal(result.details.envelope.ok, true);
  const readResult = await read.execute({}, { taskId: 100, callId: "read" }, context);
  assert.equal(readResult.details.result.user_task_id, result.details.result.user_task_id);
});

test("task context bounds original requirements, waits, progress and escaped text", async t => {
  const { begin } = await fixture(t);
  const task = await begin();
  const long = "\u0001中文😀".repeat(10000);
  const projected = projectUserTask({ ...task, title: long, objective: long, reason: long,
    next_action: long,
    block_details: { kind: "scientific_dead_end", resume_when: long, evidence_refs: Array(1000).fill(long) },
    sources: Array.from({ length: 1000 }, (_, id) => ({ submission_id: String(id), entry_id: id, text: long })),
    criteria: Array.from({ length: 1000 }, (_, id) => ({ id: String(id), description: long })),
    wait: { mode: "all", job_ids: Array(1000).fill(long) },
    progress: { summary: long, at: "2026-10-10", evidence_refs: Array(1000).fill(long) },
  });
  assert.ok(Buffer.byteLength(JSON.stringify(projected)) < 16000);
  assert.equal(projected.block_details.evidence_refs.length, 8);
  assert.equal(projected.block_details.evidence_omitted, 992);
  assert.equal(projected.sources.length, 4);
  assert.equal(projected.sources_omitted, 996);
  assert.equal(projected.projection_truncated, true);
  assert.match(projected.required_action, /task_read/);
});

test("read-only task listing never retries a pending cancellation; reconciliation does", async t => {
  const { controller, kernel } = await fixture(t);
  let attempts = 0;
  kernel.execute_command = async command => {
    assert.equal(command, "job_cancel"); attempts += 1;
    if (attempts === 1) throw new Error("temporary runtime disconnect");
    return { job_id: "job_1", state: "cancelled" };
  };
  await assert.rejects(controller.cancelJob({ job_id: "job_1", request_id: "cancel-single" }, context));
  await controller.list(context);
  assert.equal(attempts, 1);
  await controller.reconcile();
  assert.equal(attempts, 2);
  const result = await controller.cancelJob({ job_id: "job_1", request_id: "cancel-single" }, context);
  assert.equal(result.job.state, "cancelled");
  assert.equal(attempts, 2);
});

for (const mode of ["all", "any"]) test(`completed ${mode} waits release Job binding during the same live run`, async t => {
  const { controller, conversation, faux, begin, jobStates, harness } = await fixture(t);
  await begin({ execution_target: { platform: "local", scheduler_entry: "main" } });
  let entered, finish;
  const ready = new Promise(resolve => { entered = resolve; });
  faux.setResponses([() => new Promise(resolve => { entered(); finish = () => resolve(fauxAssistantMessage("Independent work can now continue")); })]);
  await controller.reconcile(); await ready;
  try {
    jobStates.set("job_1", "running"); jobStates.set("job_2", "running");
    let task = await controller.current(context);
    await controller.update({ action: "wait", next_action: "Collect the waited Jobs and inspect their scientific evidence.", expected_revision: task.revision,
      wait: { job_ids: ["job_1", "job_2"], mode } }, "wait-live", context);
    await assert.rejects(controller.binding(context), { code: "task_not_active" });
    jobStates.set("job_1", "succeeded");
    if (mode === "all") {
      await assert.rejects(controller.binding(context), { code: "task_not_active" });
      jobStates.set("job_2", "failed");
    }
    await controller.reconcile();
    assert.ok((await harness.snapshot(LiveDoc, conversation.id, context)).run);
    task = await controller.current(context);
    assert.equal(task.state, "active"); assert.equal(task.wait, null);
    assert.deepEqual(await controller.binding(context), { user_task_id: task.user_task_id, execution_context: { selection: { target: { platform: "local", scheduler_entry: "main" }, route_digest: "sha256:" + "a".repeat(64) }, policy: { max_in_flight: null, max_attempts: null, max_retries_per_work: null } } });
    assert.equal(task.continuation.sequence, 1, "settling wait must not submit another run");
  } finally { finish(); }
  await conversation.waitForIdle(context);
});

test("pause wins while completed waits are being observed", async t => {
  const { controller, begin, jobStates, kernel } = await fixture(t);
  let task = await begin(); jobStates.set("job_1", "running");
  task = await controller.update({ action: "wait", next_action: "Collect the waited Jobs and inspect their scientific evidence.", expected_revision: task.revision,
    wait: { job_ids: ["job_1"], mode: "all" } }, "wait", context);
  let entered, finish;
  const ready = new Promise(resolve => { entered = resolve; });
  const execute = kernel.execute_command;
  kernel.execute_command = async (command, params) => command === "job_list"
    ? new Promise(resolve => { entered(); finish = () => resolve({ jobs: [{ job_id: "job_1", state: "succeeded" }], next_cursor: null }); })
    : execute(command, params);
  const binding = controller.binding(context);
  const rejected = assert.rejects(binding, { code: "task_not_active" });
  await ready;
  await controller.control({ user_task_id: task.user_task_id, expected_revision: task.revision,
    action: "pause", request_id: "pause-wait" }, context);
  finish(); await rejected;
  assert.equal((await controller.current(context)).state, "paused");
});

for (const producer of ["task_controller", "job_manager"]) for (const control of [null, "pause", "cancel", "user"]) test(`${producer} blocked run finalization respects ${control || "its consumed run identity"}`, async t => {
  const { controller, begin, conversation, faux, admission, harness } = await fixture(t);
  let task = await begin();
  let entered, finish;
  const ready = new Promise(resolve => { entered = resolve; });
  faux.setResponses([() => new Promise(resolve => { entered(); finish = () => resolve(fauxAssistantMessage("Need a missing input from the user")); })]);
  const requestId = producer === "job_manager" ? "monitor-block" : `task:${task.user_task_id}:continue:1`;
  if (producer === "job_manager") await admission.submitInternal({ requestId, producer, content: "Review the completed fixture Job",
    identity: { event_ids: ["event_fixture"] }, basis: { task_revision: task.revision,
      control_epoch: task.control_epoch, task_owners: [task.user_task_id] } }, context);
  else await controller.reconcile();
  await ready;
  const record = await admission.status(requestId, context);
  const origin = await admission.origin(record, context);
  try {
    task = await controller.current(context);
    task = await controller.update({ action: "block", expected_revision: task.revision,
      block_kind: "missing_user_input", resume_when: "The user supplies the missing boundary data.",
      reason: "Missing required boundary data; no independent analysis remains" }, "block", context);
    await controller.assertExecutionAllowed(record, origin, context);
    await assert.rejects(controller.assertExecutionAllowed(record, { ...origin, consumption: null }, context));
    await assert.rejects(controller.binding(context), { code: "task_not_active" });
    if (control === "user") {
      faux.setResponses([fauxAssistantMessage("The blocker still requires a missing input")]);
      await admission.submitUser({ requestId: "new-question", content: "Explain the blocker" }, context);
      await assert.rejects(controller.assertExecutionAllowed(record, origin, context));
    } else if (control) {
      await controller.control({ user_task_id: task.user_task_id, expected_revision: task.revision,
        action: control, request_id: control, ...(control === "cancel" ? { jobs: "keep" } : {}) }, context);
      await assert.rejects(controller.assertExecutionAllowed(record, origin, context));
    }
  } finally { finish(); }
  await conversation.waitForIdle(context);
  await assert.rejects(controller.assertExecutionAllowed(record, origin, context), undefined,
    "the finalization permission expires with the live run");
  await controller.reconcile();
  assert.equal((await controller.current(context)).continuation.sequence, 1);
});

test("Job receipts produce actionable evidence errors without masquerading as owned Jobs", async t => {
  const { controller, begin, jobStates } = await fixture(t);
  const task = await begin(); jobStates.set("job_1", "succeeded");
  await assert.rejects(controller.update({ action: "progress", expected_revision: task.revision,
    evidence_refs: ["job_result_1"] }, "receipt", context), /cite the owning job_id/);
  await assert.rejects(controller.update({ action: "progress", expected_revision: task.revision,
    evidence_refs: ["job_2"] }, "foreign", context), /must belong/);
  const updated = await controller.update({ action: "progress", expected_revision: task.revision,
    evidence_refs: ["job_1"] }, "owned", context);
  assert.equal(updated.progress_version, 1);
});

test("scope cannot be weakened by reusing the original instruction", async t => {
  const { controller, begin } = await fixture(t);
  const task = await begin();
  await assert.rejects(controller.update({ action: "refine", expected_revision: task.revision,
    source_submission_ids: [task.sources[0].submission_id],
    criteria: [{ id: "partial", description: "Explain missing work instead" }] }, "weaken", context),
  { code: "task_source_required" });
  assert.deepEqual((await controller.current(context)).criteria, task.criteria);
});

test("transient wait status failure preserves user access and can recover", async t => {
  const { controller, begin, jobStates, kernel } = await fixture(t);
  let task = await begin({ execution_target: { platform: "local", scheduler_entry: "main" } }); jobStates.set("job_1", "running");
  task = await controller.update({ action: "wait", next_action: "Collect the waited Jobs and inspect their scientific evidence.", expected_revision: task.revision,
    wait: { job_ids: ["job_1"], mode: "all" } }, "wait-unavailable", context);
  const execute = kernel.execute_command;
  kernel.execute_command = async (command, params) => {
    if (command === "job_list") throw new Error("Fixture persisted Job state unavailable");
    return execute(command, params);
  };
  assert.equal((await controller.current(context)).state, "waiting");
  assert.equal(controller.health().error, null, "reading Task state does not observe waiting Jobs");
  await assert.rejects(controller.binding(context), { code: "task_not_active" });
  assert.equal(controller.health().error.code, "task_wait_observation_failed");
  kernel.execute_command = execute; jobStates.set("job_1", "succeeded");
  assert.deepEqual(await controller.binding(context), { user_task_id: task.user_task_id, execution_context: { selection: { target: { platform: "local", scheduler_entry: "main" }, route_digest: "sha256:" + "a".repeat(64) }, policy: { max_in_flight: null, max_attempts: null, max_retries_per_work: null } } });
});

const transientFailure = () => ({ ...fauxAssistantMessage(""), stopReason: "error", errorMessage: "503 Service Unavailable" });
const recoveryOptions = clock => ({ recoveryPolicy: { maxRetries: 2, baseDelayMs: 100, maxDelayMs: 200 }, now: () => clock.value });

for (const quotaBlock of [true, false]) test(`provider quota recovery preserves ${quotaBlock ? "resource" : "independent Job"} blocker attribution`, async t => {
  const clock = { value: 1000 }, env = await fixture(t, new MemoryStorage(), {
    ...recoveryOptions(clock),
  });
  await env.begin();
  env.jobStates.set("job_1", "running");
  env.jobStates.set("job_2", "failed");
  env.faux.setResponses([{ ...fauxAssistantMessage(""), stopReason: "error", errorMessage: "429 DAILY_LIMIT_EXCEEDED" }]);
  await env.controller.reconcile(); await env.conversation.waitForIdle(context); await env.controller.reconcile();
  const current = await env.controller.current(context);
  assert.deepEqual({ failure_domain: current.execution_recovery.failure_domain, failure_kind: current.execution_recovery.failure_kind }, {
    failure_domain: "agent_runtime", failure_kind: "provider_quota",
  });
  assert.equal(current.execution_recovery.state, "attention_required");
  assert.equal(current.execution_recovery.next_retry_at, null);
  assert.equal(current.state, "active");
  assert.equal(current.block_details, null);
  await env.reopen(); clock.value = 2000;
  await env.controller.reconcile();
  assert.equal((await env.controller.current(context)).continuation.sequence, 1, "daily quota does not trigger short retries after restart");
  assert.equal(env.jobStates.get("job_1"), "running");
  assert.equal(env.calls.some(call => ["job_start", "job_cancel"].includes(call.command)), false);
  const audit = current.audit.find(item => item.action === "runtime_failure");
  assert.equal(audit.failure_kind, "provider_quota");
  assert.equal(audit.submission_id, current.execution_recovery.submission_id);
  const resumeWhen = quotaBlock ? "The model provider quota is restored." : "The Gaussian input is corrected.";
  const evidenceRefs = quotaBlock ? ["result_1"] : ["job_2"];
  if (quotaBlock) {
    await assert.rejects(
      env.controller.update({ action: "block", expected_revision: current.revision,
        block_kind: "execution_failure", reason: "The model provider reports DAILY_LIMIT_EXCEEDED.",
        resume_when: resumeWhen, evidence_refs: evidenceRefs }, "quota-block-wrong-kind", context),
      { code: "task_block_kind_invalid" },
    );
  }
  const blocked = await env.controller.update({ action: "block", expected_revision: current.revision,
    block_kind: quotaBlock ? "resource_unavailable" : "execution_failure",
    reason: quotaBlock ? "The model provider reports DAILY_LIMIT_EXCEEDED." : "Gaussian did not converge.",
    resume_when: resumeWhen, evidence_refs: evidenceRefs }, "quota-block", context);
  assert.deepEqual(blocked.block_details, {
    kind: quotaBlock ? "resource_unavailable" : "execution_failure", resume_when: resumeWhen, evidence_refs: evidenceRefs,
    ...(quotaBlock ? { failure_domain: "agent_runtime", failure_kind: "provider_quota", submission_id: current.execution_recovery.submission_id } : {}),
  });
  await env.reopen();
  assert.deepEqual((await env.controller.current(context)).block_details, blocked.block_details);
  assert.ok((await env.controller.current(context)).audit.some(item => item.action === "runtime_failure" && item.failure_kind === "provider_quota"));
});

test("budget failure with a queued compaction settles after Job wait and resumes once", async t => {
  let block = false, queued;
  const env = await fixture(t, new MemoryStorage(), {}, async () => {
    if (!block) return;
    block = false;
    let task = await env.controller.current(context);
    await env.controller.update({ action: "wait", next_action: "Collect the waited Jobs and inspect their scientific evidence.", expected_revision: task.revision,
      wait: { job_ids: ["job_1"], mode: "all" } }, "wait-before-budget-failure", context);
    const first = (await env.conversation.context(context)).entries[0].id;
    queued = await env.conversation.submit({ type: "write", requestId: "pending-summary",
      entry: { kind: "pi.compaction", head: first,
        model: [{ role: "user", content: "Retained research constraints", timestamp: 0 }] } }, context);
    return { block: "context_budget_exceeded: fixture input exceeds operating budget" };
  });
  await env.begin(); env.jobStates.set("job_1", "running"); block = true;
  env.faux.setResponses([() => { assert.fail("blocked input must not reach provider"); }]);
  await env.controller.reconcile(); await env.conversation.waitForIdle(context);
  assert.equal((await queued.status(context)).status, "queued");
  env.jobStates.set("job_1", "succeeded");
  await env.reopen(); await env.controller.reconcile();
  const task = await env.controller.current(context);
  assert.equal(task.state, "active");
  assert.equal(task.continuation.reservation, null);
  assert.equal(task.execution_recovery.state, "attention_required");
  assert.equal(task.execution_recovery.reason, "request_blocked");
  await env.controller.reconcile();
  assert.equal((await env.controller.current(context)).continuation.sequence, 1);
  env.faux.setResponses([fauxAssistantMessage("Resume from retained evidence")]);
  await env.controller.control({ user_task_id: task.user_task_id, action: "resume", request_id: "resume-after-budget-fix",
    expected_revision: task.revision }, context);
  await env.controller.reconcile(); await env.conversation.waitForIdle(context);
  assert.equal((await queued.status(context)).status, "done");
  assert.equal((await env.harness.snapshot(InboxDoc, env.conversation.id, context)).items.length, 0);
  assert.equal((await env.controller.current(context)).continuation.sequence, 2);
  assert.equal((await env.admission.status("task:task_1:continue:1", context)).status, "unanswered");
  assert.equal((await env.admission.status("task:task_1:continue:2", context)).status, "done");
});

test("transient execution recovers once after its durable delay without blocking research", async t => {
  const clock = { value: 1000 }, env = await fixture(t, new MemoryStorage(), recoveryOptions(clock));
  const task = await env.begin();
  env.faux.setResponses([transientFailure()]);
  await env.controller.reconcile(); await env.conversation.waitForIdle(context);
  await env.controller.reconcile();
  let current = await env.controller.current(context);
  assert.equal(current.state, "active");
  assert.equal(current.execution_recovery.state, "retrying");
  assert.equal(current.execution_recovery.failures, 1);
  assert.equal(Date.parse(current.execution_recovery.next_retry_at), 1100);
  const original = await env.admission.status(`task:${task.user_task_id}:continue:1`, context);
  assert.equal(original.status, "unanswered");
  await env.reopen();
  await env.controller.reconcile();
  assert.equal((await env.controller.current(context)).continuation.sequence, 1);
  clock.value = 1100;
  env.faux.setResponses([fauxAssistantMessage("Continue analysis from the retained evidence")]);
  await Promise.all([env.controller.reconcile(), env.controller.reconcile()]);
  await env.conversation.waitForIdle(context);
  assert.equal((await env.controller.current(context)).continuation.sequence, 2);
  assert.equal((await env.admission.status(original.requestId, context)).status, "unanswered");
  // Hold independent work to inspect the successful recovery settlement without launching another reply.
  let entered, finish;
  const ready = new Promise(resolve => { entered = resolve; });
  env.faux.setResponses([() => new Promise(resolve => { entered(); finish = () => resolve(fauxAssistantMessage("Continuing")); })]);
  await env.controller.reconcile(); await ready;
  try { assert.equal((await env.controller.current(context)).execution_recovery, null); }
  finally { finish(); }
  await env.conversation.waitForIdle(context);
});

test("recovery budget survives restart, ignores new evidence, and rejects Monitor bypass", async t => {
  const clock = { value: 1000 }, env = await fixture(t, new MemoryStorage(), recoveryOptions(clock));
  await env.begin();
  for (let failure = 1; failure <= 3; failure++) {
    env.faux.setResponses([transientFailure()]);
    await env.controller.reconcile(); await env.conversation.waitForIdle(context);
    let current = await env.controller.current(context);
    await env.controller.update({ action: "progress", expected_revision: current.revision,
      evidence_refs: [`result_${failure}`] }, `evidence-${failure}`, context);
    await env.controller.reconcile();
    current = await env.controller.current(context);
    assert.equal(current.execution_recovery.failures, failure);
    assert.equal(current.state, "active");
    assert.equal(current.execution_recovery.state, failure < 3 ? "retrying" : "attention_required");
    await assert.rejects(env.admission.submitInternal({ requestId: `event-${failure}`, producer: "job_manager",
      identity: { event_ids: ["event_1"] }, content: "A Job finished", basis: { task_revision: current.revision,
        control_epoch: current.control_epoch, task_owners: [current.user_task_id] } }, context), { code: "task_execution_recovery" });
    await env.reopen();
    clock.value += failure === 1 ? 100 : 200;
  }
  await env.controller.reconcile();
  assert.equal((await env.controller.current(context)).continuation.sequence, 3);
  const current = await env.controller.current(context);
  env.faux.setResponses([fauxAssistantMessage("The provider has recovered")]);
  await env.controller.control({ user_task_id: current.user_task_id, action: "resume", request_id: "resume-execution",
    expected_revision: current.revision }, context);
  await env.controller.reconcile(); await env.conversation.waitForIdle(context);
  assert.equal((await env.controller.current(context)).continuation.sequence, 4);
});

for (const scenario of ["tool", "progress", "wait", "disabled", "failed", "duplicate", "query", "pause", "cancel", "superseded"])
test(`user recovery ${scenario} follows current input evidence and Pi outcome`, async t => {
  const clock = { value: 1000 }, options = recoveryOptions(clock), env = await fixture(t, new MemoryStorage(), options);
  await env.begin();
  await env.controller.observeToolResults(observed("research_result", { result: { id: "result_old" } }), context);
  env.faux.setResponses([transientFailure()]);
  await env.controller.reconcile(); await env.conversation.waitForIdle(context); await env.controller.reconcile();
  const failed = await env.admission.status("task:task_1:continue:1", context);
  const entered = Promise.withResolvers(), finish = Promise.withResolvers();
  env.faux.setResponses([async () => {
    entered.resolve(); await finish.promise;
    return scenario === "failed" ? transientFailure() : fauxAssistantMessage("User response finished");
  }]);
  const input = await env.admission.submitUser({ requestId: "user-recovery", content: "Continue the research" }, context);
  await entered.promise;
  try {
    let task = await env.controller.current(context);
    assert.equal(task.execution_recovery.state, "attention_required", "admission alone cannot resume automatic work");
    if (scenario === "progress") {
      await env.controller.update({ action: "progress", expected_revision: task.revision,
        evidence_refs: ["result_new"] }, "user-evidence", context);
    } else if (scenario === "wait") {
      env.jobStates.set("job_new", "running");
      await env.controller.observeToolResults(observed("job_start", { job_id: "job_new", submitted_at: "now" }), context);
      task = await env.controller.current(context);
      await env.controller.update({ action: "wait", next_action: "Collect the waited Jobs and inspect their scientific evidence.", expected_revision: task.revision,
        wait: { job_ids: ["job_new"], mode: "all" } }, "user-wait", context);
    } else if (scenario !== "query") {
      await env.controller.observeToolResults(observed("research_result", { result: { id: scenario === "duplicate" ? "result_old" : "result_new" } }), context);
    }
    if (["pause", "cancel"].includes(scenario)) {
      task = await env.controller.current(context);
      await env.controller.control({ user_task_id: task.user_task_id, expected_revision: task.revision,
        action: scenario, request_id: `user-${scenario}`, ...(scenario === "cancel" ? { jobs: "keep" } : {}) }, context);
    } else if (scenario === "superseded") {
      env.faux.setResponses([fauxAssistantMessage("Answer the later question only")]);
      await env.admission.submitUser({ requestId: "later-query", content: "What just happened?", whenBusy: "followUp" }, context);
    }
  } finally { finish.resolve(); }
  await env.conversation.waitForIdle(context);
  if (scenario === "disabled") options.enabled = false;
  await env.reopen();
  env.faux.setResponses([fauxAssistantMessage("Continue from saved evidence")]);
  await env.controller.reconcile(); await env.conversation.waitForIdle(context);
  let task = await env.controller.current(context);
  assert.equal((await env.admission.status(failed.requestId, context)).status, "unanswered", "failure history is retained");
  if (["tool", "progress", "wait", "disabled"].includes(scenario)) {
    assert.equal(task.execution_recovery, null);
    assert.equal(task.continuation.sequence, ["wait", "disabled"].includes(scenario) ? 1 : 2);
    assert.ok(task.audit.some(item => item.action === "user_execution_recovered"));
    if (scenario === "wait") {
      assert.equal(task.state, "waiting");
      env.jobStates.set("job_new", "succeeded");
      await env.controller.reconcile(); await env.conversation.waitForIdle(context);
      task = await env.controller.current(context);
      assert.equal(task.continuation.sequence, 2, "completed Job wait resumes automatically");
    }
  } else {
    assert.equal(task.continuation.sequence, 1);
    if (["pause", "cancel"].includes(scenario)) assert.equal(task.state, scenario === "pause" ? "paused" : "cancelled");
    else {
      assert.equal(task.execution_recovery.state, "attention_required");
      assert.equal(task.execution_recovery.submission_id, scenario === "failed" ? input.id : failed.id);
      await env.controller.reconcile();
      assert.equal((await env.controller.current(context)).continuation.sequence, 1);
    }
  }
});

for (const control of ["pause", "cancel", "user"]) test(`${control} supersedes pending execution recovery`, async t => {
  const clock = { value: 1000 }, env = await fixture(t, new MemoryStorage(), recoveryOptions(clock));
  await env.begin(); env.faux.setResponses([transientFailure()]);
  await env.controller.reconcile(); await env.conversation.waitForIdle(context); await env.controller.reconcile();
  let task = await env.controller.current(context);
  if (control === "user") {
    env.faux.setResponses([fauxAssistantMessage("A transient execution failure occurred")]);
    const input = await env.admission.submitUser({ requestId: "ask", content: "Why did execution stop?" }, context);
    await env.conversation.waitForIdle(context);
    clock.value = 2000; await env.controller.reconcile();
    task = await env.controller.current(context);
    assert.equal(task.execution_recovery.state, "attention_required");
    assert.equal(task.continuation.sequence, 1);
    const resumed = await env.controller.update({ action: "refine", expected_revision: task.revision,
      source_submission_ids: [String(input.id)] }, "refine-recovery", context);
    assert.equal(resumed.execution_recovery, null);
  } else {
    await env.controller.control({ user_task_id: task.user_task_id, action: control, request_id: control,
      expected_revision: task.revision, ...(control === "cancel" ? { jobs: "keep" } : {}) }, context);
    clock.value = 2000; await env.controller.reconcile();
    assert.equal((await env.controller.current(context)).continuation.sequence, 1);
    assert.equal((await env.controller.current(context)).state, control === "pause" ? "paused" : "cancelled");
  }
});

test("an unclassified execution fault requires attention without declaring a research blocker", async t => {
  const env = await fixture(t);
  await env.begin(); env.faux.setResponses([() => { throw new Error("Malformed execution state"); }]);
  await env.controller.reconcile(); await env.conversation.waitForIdle(context); await env.controller.reconcile();
  const task = await env.controller.current(context);
  assert.equal(task.state, "active");
  assert.equal(task.execution_recovery.state, "attention_required");
  assert.equal(task.execution_recovery.next_retry_at, null);
  await env.controller.reconcile();
  assert.equal((await env.controller.current(context)).continuation.sequence, 1);
});


test("disabling recovery prevents a pending retry after restart", async t => {
  const clock = { value: 1000 }, options = recoveryOptions(clock);
  const env = await fixture(t, new MemoryStorage(), options);
  await env.begin(); env.faux.setResponses([transientFailure()]);
  await env.controller.reconcile(); await env.conversation.waitForIdle(context); await env.controller.reconcile();
  assert.equal((await env.controller.current(context)).execution_recovery.state, "retrying");
  options.recoveryPolicy.maxRetries = 0;
  await env.reopen(); clock.value = 2000;
  await env.controller.reconcile();
  const task = await env.controller.current(context);
  assert.equal(task.state, "active");
  assert.equal(task.execution_recovery.state, "attention_required");
  assert.equal(task.continuation.sequence, 1);
});

const taskControlCall = args => ({ ...fauxAssistantMessage(""), stopReason: "toolUse",
  content: [{ type: "toolCall", id: "user-control", name: "task_update", arguments: args }] });

test("a request-blocked recovery cannot reuse its active retry to create a runtime blocker", async t => {
  let blocked = false;
  const env = await fixture(t, new MemoryStorage(), {}, async () => blocked
    ? { block: "context_budget_exceeded: recovery fixture" }
    : undefined);
  await env.begin();
  blocked = true;
  await env.controller.reconcile();
  await env.conversation.waitForIdle(context);
  await env.controller.reconcile();
  await env.conversation.waitForIdle(context);
  let task = await env.controller.current(context);
  assert.equal(task.execution_recovery.reason, "request_blocked");
  assert.equal(task.state, "active");

  blocked = false;
  env.faux.setResponses([
    async () => {
      const current = await env.controller.current(context);
      return taskControlCall({ action: "block", expected_revision: current.revision,
        block_kind: "execution_failure", reason: "The previous request was blocked.",
        resume_when: "The request is accepted.", evidence_refs: ["result_old"] });
    },
    fauxAssistantMessage("The recovery turn completed without a new runtime failure."),
  ]);
  await env.admission.submitUser({ requestId: "resume-blocked-request", content: "Continue the existing research." }, context);
  await env.conversation.waitForIdle(context);
  task = await env.controller.current(context);
  assert.equal(task.state, "active");
  assert.equal(task.execution_recovery.state, "attention_required");
  assert.equal(task.block_details, null);
  assert.equal(task.audit.some(item => item.action === "block"), false);
});

test("a CPA 400 model error cannot be reused as an execution blocker", async t => {
  const env = await fixture(t);
  await env.begin();
  env.faux.setResponses([{ ...fauxAssistantMessage(""), stopReason: "error", errorMessage: "400 Request blocked." }]);
  await env.controller.reconcile();
  await env.conversation.waitForIdle(context);
  await env.controller.reconcile();
  await env.conversation.waitForIdle(context);
  let task = await env.controller.current(context);
  assert.equal(task.execution_recovery.reason, "model_error");

  env.faux.setResponses([
    async () => {
      const current = await env.controller.current(context);
      return taskControlCall({ action: "block", expected_revision: current.revision,
        block_kind: "execution_failure", reason: "The provider rejected the request.",
        resume_when: "The provider accepts the request.", evidence_refs: ["result_old"] });
    },
    fauxAssistantMessage("The recovery turn completed without a new runtime failure."),
  ]);
  await env.admission.submitUser({ requestId: "resume-cpa-400", content: "Continue the existing research." }, context);
  await env.conversation.waitForIdle(context);
  task = await env.controller.current(context);
  assert.equal(task.state, "active");
  assert.equal(task.execution_recovery.state, "attention_required");
  assert.equal(task.block_details, null);
});

test("recovery allows a legitimate missing-input blocker and a blocker after new evidence", async t => {
  const missing = await fixture(t);
  await missing.begin();
  missing.faux.setResponses([{ ...fauxAssistantMessage(""), stopReason: "error", errorMessage: "400 Request blocked." }]);
  await missing.controller.reconcile(); await missing.conversation.waitForIdle(context); await missing.controller.reconcile();
  await missing.conversation.waitForIdle(context);
  missing.faux.setResponses([
    async () => {
      const current = await missing.controller.current(context);
      return taskControlCall({ action: "block", expected_revision: current.revision,
        block_kind: "missing_user_input", reason: "A required boundary value is missing.",
        resume_when: "The user supplies the boundary value." });
    },
    fauxAssistantMessage("The task is blocked pending the boundary value."),
  ]);
  await missing.admission.submitUser({ requestId: "resume-missing-input", content: "Continue the existing research." }, context);
  await missing.conversation.waitForIdle(context);
  assert.equal((await missing.controller.current(context)).state, "blocked");

  const progressed = await fixture(t);
  await progressed.begin();
  progressed.faux.setResponses([{ ...fauxAssistantMessage(""), stopReason: "error", errorMessage: "400 Request blocked." }]);
  await progressed.controller.reconcile(); await progressed.conversation.waitForIdle(context); await progressed.controller.reconcile();
  await progressed.conversation.waitForIdle(context);
  progressed.faux.setResponses([
    async () => {
      await progressed.controller.observeToolResults(observed("research_result", { result: { id: "result_new" } }), context);
      const current = await progressed.controller.current(context);
      return taskControlCall({ action: "block", expected_revision: current.revision,
        block_kind: "execution_failure", reason: "The new evidence shows the calculation failed.",
        resume_when: "The calculation input is corrected.", evidence_refs: ["result_new"] });
    },
    fauxAssistantMessage("The task is blocked on the newly observed failure."),
  ]);
  await progressed.admission.submitUser({ requestId: "resume-new-evidence", content: "Continue the existing research." }, context);
  await progressed.conversation.waitForIdle(context);
  assert.equal((await progressed.controller.current(context)).state, "blocked");
});

for (const action of ["pause", "cancel"]) test(`natural-language ${action} persists through the model tool and survives reconciliation/reopen`, async t => {
  const env = await fixture(t);
  await env.begin();
  env.jobStates.set("job_55", "running"); env.jobStates.set("job_56", "running");
  const params = async control => ({ action: "apply_user_control", control,
    expected_revision: (await env.controller.current(context)).revision,
    source_submission_ids: [String((await env.admission.latest(context)).id)],
    ...(control === "cancel" ? { jobs: "cancel" } : {}) });
  env.faux.setResponses([async () => taskControlCall(await params(action)), async () => {
    const current = await env.controller.current(context);
    assert.equal(current.state, action === "pause" ? "paused" : "cancelled");
    assert.ok(await env.controller.toolRestriction(context, "job_start"));
    assert.ok(await env.controller.toolRestriction(context, "task_begin"));
    assert.equal(await env.controller.toolRestriction(context, "job_cancel"), null);
    await assert.rejects(env.controller.binding(context), { code: "task_not_active" });
    return fauxAssistantMessage("已停止这项研究，不会继续启动计算或分析。");
  }]);
  const input = await env.admission.submitUser({ requestId: "stop-research", content: action === "pause" ? "先暂停研究，保留计算" : "停掉这个研究，也停止正在运行的计算" }, context);
  await env.conversation.waitForIdle(context);
  assert.equal((await (await env.harness.submission(input.id, context)).status(context)).status, "done", "stop acknowledgement must be deliverable");
  for (let i = 0; i < 4; i++) await env.controller.reconcile();
  let task = await env.controller.current(context);
  assert.equal(task.state, action === "pause" ? "paused" : "cancelled");
  assert.equal(task.continuation.sequence, 0);
  assert.equal(task.sources.at(-1).submission_id, String(input.id));
  assert.equal(env.jobStates.get("job_55"), action === "cancel" ? "cancelled" : "running");
  await env.reopen();
  for (let i = 0; i < 4; i++) await env.controller.reconcile();
  task = await env.controller.current(context);
  assert.equal(task.continuation.sequence, 0);
  if (action === "cancel") assert.deepEqual((await env.controller.prepareJobEvents([
    { event: { event_id: "ended", user_task_id: task.user_task_id } }], context)).events, []);
  await assert.rejects(env.admission.submitInternal({ requestId: "late-event", producer: "job_manager", content: "Job ended",
    identity: { event_ids: ["ended"] }, basis: { task_revision: task.revision,
      control_epoch: task.control_epoch, task_owners: [task.user_task_id] } }, context), { code: "task_paused" });
  if (action === "pause") {
    env.faux.setResponses([async () => taskControlCall(await params("resume")), fauxAssistantMessage("继续研究")]);
    await env.admission.submitUser({ requestId: "resume-research", content: "继续这个研究" }, context);
    await env.conversation.waitForIdle(context);
    assert.equal((await env.controller.current(context)).state, "active");
  }
});

test("task cancellation commits before unavailable Job discovery, and retries cleanup without another model run", async t => {
  const env = await fixture(t); await env.begin();
  env.jobStates.set("job_55", "running");
  const execute = env.kernel.execute_command;
  let unavailable = true;
  env.kernel.execute_command = async (command, params) => {
    if (command === "job_list") {
      assert.equal((await env.controller.current(context)).state, "cancelled", "scheduling must stop before external Job discovery");
      if (unavailable) throw new Error("deterministic disconnected Job backend");
    }
    return execute(command, params);
  };
  env.faux.setResponses([async () => taskControlCall({ action: "apply_user_control", control: "cancel", jobs: "cancel",
    expected_revision: (await env.controller.current(context)).revision,
    source_submission_ids: [String((await env.admission.latest(context)).id)] }), fauxAssistantMessage("研究已取消，计算取消仍待核实。")]);
  await env.admission.submitUser({ requestId: "stop-offline", content: "停掉研究和计算" }, context);
  await env.conversation.waitForIdle(context);
  let task = await env.controller.current(context);
  assert.equal(task.state, "cancelled"); assert.equal(task.cancel_jobs.discovery_pending, true);
  assert.ok(task.cancel_jobs.errors.discovery);
  unavailable = false;
  await env.reopen(); await env.controller.reconcile();
  task = await env.controller.current(context);
  assert.equal(task.cancel_jobs.discovery_pending, false);
  assert.deepEqual(task.cancel_jobs.pending, []);
  assert.equal(task.cancel_jobs.receipts.job_55.state, "cancelled");
  assert.equal(task.continuation.sequence, 0);
});

test("task cancellation discovers Jobs after pending execution commits instead of an early query snapshot", async t => {
  const queryKernel = { async execute_command(command) {
    assert.equal(command, "job_list");
    return { jobs: [], next_cursor: null };
  } };
  const env = await fixture(t, new MemoryStorage(), { queryKernel });
  const task = await env.begin();
  let entered, release;
  const discovering = new Promise(resolve => { entered = resolve; });
  const pendingDispatch = new Promise(resolve => { release = resolve; });
  const execute = env.kernel.execute_command;
  env.kernel.execute_command = async (command, params) => {
    if (command === "job_list") {
      entered();
      await pendingDispatch;
    }
    return execute(command, params);
  };
  const cancellation = env.controller.control({ user_task_id: task.user_task_id, expected_revision: task.revision,
    action: "cancel", jobs: "cancel", request_id: "cancel-during-dispatch" }, context);
  try {
    await discovering;
    assert.equal((await env.controller.current(context)).state, "cancelled", "Task stops before cancellation waits for dispatch");
    env.jobStates.set("job_1", "running");
  } finally { release(); }
  const result = await cancellation;
  assert.equal(result.task.cancel_jobs.discovery_pending, false);
  assert.equal(result.task.cancel_jobs.receipts.job_1.state, "cancelled");
  assert.equal(env.jobStates.get("job_1"), "cancelled");
});

for (const source of ["automatic", "historical"]) test(`internal runs cannot control a task using ${source} authorization`, async t => {
  const env = await fixture(t); const original = await env.begin();
  let entered, finish;
  const ready = new Promise(resolve => { entered = resolve; });
  env.faux.setResponses([() => new Promise(resolve => { entered(); finish = () => resolve(fauxAssistantMessage("partial")); })]);
  await env.controller.reconcile(); await ready;
  try {
    const task = await env.controller.current(context);
    const id = source === "automatic" ? String((await env.admission.latest(context)).id) : original.sources[0].submission_id;
    await assert.rejects(env.controller.update({ action: "apply_user_control", control: "cancel", jobs: "cancel",
      expected_revision: task.revision, source_submission_ids: [id] }, "invalid-control", context),
    { code: source === "automatic" ? "task_source_invalid" : "task_control_source_invalid" });
    assert.equal((await env.controller.current(context)).state, "active");
    assert.equal(env.calls.some(call => call.command === "job_cancel"), false);
  } finally { finish(); }
  await env.conversation.waitForIdle(context);
});

test("a stop tool cannot reuse a superseded user instruction, and its own receipt replays without new cancellations", async t => {
  const env = await fixture(t); await env.begin();
  let entered, finish;
  const ready = new Promise(resolve => { entered = resolve; });
  env.faux.setResponses([() => new Promise(resolve => { entered(); finish = () => resolve(fauxAssistantMessage("ack")); }), fauxAssistantMessage("new input")]);
  const first = await env.admission.submitUser({ requestId: "first-stop", content: "停止研究" }, context);
  await ready;
  try {
    await env.admission.submitUser({ requestId: "new-user", content: "先说明现在的状态", whenBusy: "followUp" }, context);
    const task = await env.controller.current(context);
    await assert.rejects(env.controller.update({ action: "apply_user_control", control: "pause",
      expected_revision: task.revision, source_submission_ids: [String(first.id)] }, "old-stop", context), { code: "task_control_source_invalid" });
  } finally { finish(); }
  await env.conversation.waitForIdle(context);
  let applied, request;
  env.jobStates.set("job_55", "running");
  env.faux.setResponses([async () => {
    request = { action: "apply_user_control", control: "cancel", jobs: "cancel",
      expected_revision: (await env.controller.current(context)).revision,
      source_submission_ids: [String((await env.admission.latest(context)).id)] };
    applied = await env.controller.update(request, "stable-stop", context);
    return fauxAssistantMessage("已停止");
  }]);
  await env.admission.submitUser({ requestId: "final-stop", content: "现在停止研究并取消计算" }, context);
  await env.conversation.waitForIdle(context);
  const count = env.calls.filter(call => call.command === "job_cancel").length;
  const replayed = await env.controller.update(request, "stable-stop", context);
  assert.equal(replayed.task.state, applied.task.state);
  assert.equal(env.calls.filter(call => call.command === "job_cancel").length, count);
  await assert.rejects(env.controller.update({ ...request, control: "resume", jobs: undefined }, "stable-stop", context), { code: "request_id_reused" });
});

for (const control of ["pause", "cancel"]) test(`a ${control} steered into a consumed automatic run permits only its stop finalization`, async t => {
  const env = await fixture(t); await env.begin();
  let entered, finish, stopped, acknowledge;
  const ready = new Promise(resolve => { entered = resolve; });
  const finalized = new Promise(resolve => { stopped = resolve; });
  let stopInput;
  env.faux.setResponses([
    () => new Promise(resolve => { entered(); finish = () => resolve({ ...fauxAssistantMessage(""), stopReason: "toolUse",
      content: [{ type: "toolCall", id: "read-before-stop", name: "task_read", arguments: {} }] }); }),
    async () => taskControlCall({ action: "apply_user_control", control,
      expected_revision: (await env.controller.current(context)).revision,
      source_submission_ids: [String(stopInput.id)], ...(control === "cancel" ? { jobs: "keep" } : {}) }),
    () => new Promise(resolve => { stopped(); acknowledge = () => resolve(fauxAssistantMessage("研究已停止")); }),
  ]);
  await env.controller.reconcile(); await ready;
  const automatic = await env.admission.latest(context);
  stopInput = await env.admission.submitUser({ requestId: "steered-stop", content: "停止研究", whenBusy: "steer" }, context);
  finish(); await finalized;
  const record = await (await env.harness.submission(automatic.id, context)).status(context);
  const origin = await env.admission.origin(record, context);
  try {
    const task = await env.controller.current(context);
    assert.equal(task.state, control === "pause" ? "paused" : "cancelled");
    await env.controller.assertExecutionAllowed(record, origin, context);
    await assert.rejects(env.controller.assertExecutionAllowed(record, { ...origin, consumption: null }, context));
    await assert.rejects(env.controller.begin({ title: "Replacement", objective: "Restart",
      source_submission_ids: [String(stopInput.id)], criteria: [{ id: "again", description: "More work" }] }, "replacement", context), { code: "task_not_active" });
    await assert.rejects(env.controller.binding(context), { code: "task_not_active" });
    if (control === "pause") {
      await env.controller.control({ user_task_id: task.user_task_id, action: "pause", expected_revision: task.revision,
        request_id: "new-monitor-pause" }, context);
      await assert.rejects(env.controller.assertExecutionAllowed(record, origin, context));
    }
  } finally { acknowledge(); }
  await env.conversation.waitForIdle(context);
  await assert.rejects(env.controller.assertExecutionAllowed(record, origin, context));
  for (let i = 0; i < 3; i++) await env.controller.reconcile();
  assert.equal((await env.controller.current(context)).continuation.sequence, 1);
});


test("ordinary research tasks remain unbound through reads, refinement and recovery", async t => {
  const f = await fixture(t);
  const execute = f.kernel.execute_command;
  f.kernel.execute_command = async (command, params) => {
    assert.notEqual(command, "job_resolve_target", "ordinary research must not require an execution configuration");
    return execute(command, params);
  };
  let task = await f.begin();
  assert.equal(task.execution_target, null);
  assert.equal(task.execution_selection, null);
  assert.equal(task.execution_policy, null);
  assert.equal(projectUserTask(task).execution_selection, null);
  assert.deepEqual(codingExecutionContext(task), { unselected: true });
  await assert.rejects(f.controller.binding(context), { code: "execution_selection_required" });
  task = await f.controller.update({ action: "refine", expected_revision: task.revision,
    source_submission_ids: [task.sources[0].submission_id], next_action: "Inspect the literature evidence." }, "refine-research", context);
  await f.reopen();
  assert.equal((await f.controller.current(context)).execution_target, null);
  assert.equal((await f.controller.read({ user_task_id: task.user_task_id }, context)).execution_policy, null);
});

test("first calculation binding resolves once, survives recovery and cannot replace a pinned destination", async t => {
  const f = await fixture(t);
  let task = await f.begin();
  assert.equal(f.calls.filter(call => call.command === "job_resolve_target").length, 0);
  const params = { action: "bind_execution", expected_revision: task.revision };
  task = await f.controller.update(params, "bind-first-calculation", context);
  assert.equal(task.execution_selection.version, 1);
  assert.equal(task.execution_target.platform, "local");
  assert.deepEqual((await f.controller.binding(context)).execution_context.policy, { max_in_flight: null, max_attempts: null, max_retries_per_work: null });
  assert.deepEqual(await f.controller.update(params, "bind-first-calculation", context), task);
  await f.reopen();
  assert.deepEqual(codingExecutionContext(await f.controller.current(context)), (await f.controller.binding(context)).execution_context);
  await assert.rejects(f.controller.update({ action: "bind_execution", expected_revision: task.revision,
    execution_target: { platform: "cluster_a", scheduler_entry: "main" } }, "replace-first-calculation", context),
  { code: "execution_already_bound" });
  assert.equal(f.calls.filter(call => call.command === "job_resolve_target").length, 1);
});

test("assessing an item requires a plan after binding execution", async t => {
  const f = await fixture(t);
  let task = await f.begin();
  task = await f.controller.update({ action: "bind_execution", expected_revision: task.revision }, "bind-before-plan", context);
  await assert.rejects(f.controller.update({ action: "complete_execution_item", expected_revision: task.revision,
    execution_item_id: "missing", artifact_ids: ["art_1"], evidence_refs: ["result_1"] }, "complete-before-plan", context),
    { code: "execution_plan_invalid" });
  await assert.rejects(f.controller.update({ action: "reject_execution_item", expected_revision: task.revision,
    execution_item_id: "missing", artifact_ids: ["art_1"], evidence_refs: ["result_1"], reason: "No plan exists" }, "reject-before-plan", context),
    { code: "execution_plan_invalid" });
});

test("an unavailable calculation platform leaves ordinary task state and revision unchanged", async t => {
  const f = await fixture(t);
  const task = await f.begin();
  const execute = f.kernel.execute_command;
  f.kernel.execute_command = async (command, params) => {
    if (command === "job_resolve_target") throw Object.assign(new Error("Configure a calculation platform"), { code: "execution_unavailable" });
    return execute(command, params);
  };
  await assert.rejects(f.controller.update({ action: "bind_execution", expected_revision: task.revision }, "bind-unavailable", context),
    { code: "execution_unavailable" });
  assert.deepEqual(await f.controller.current(context), task);
  f.kernel.execute_command = execute;
  const bound = await f.controller.update({ action: "bind_execution", expected_revision: task.revision }, "bind-unavailable", context);
  assert.equal(bound.execution_selection.version, 1);
});

test("pause committed during first calculation resolution prevents a late binding", async t => {
  const f = await fixture(t);
  const task = await f.begin();
  let entered, release;
  const ready = new Promise(resolve => { entered = resolve; });
  const execute = f.kernel.execute_command;
  f.kernel.execute_command = async (command, params) => {
    if (command === "job_resolve_target") await new Promise(resolve => { release = resolve; entered(); });
    return execute(command, params);
  };
  const binding = f.controller.update({ action: "bind_execution", expected_revision: task.revision }, "bind-race", context);
  const rejected = assert.rejects(binding, { code: "task_revision_conflict" });
  await ready;
  await f.controller.control({ user_task_id: task.user_task_id, expected_revision: task.revision,
    action: "pause", request_id: "pause-binding" }, context);
  release();
  await rejected;
  const current = await f.controller.current(context);
  assert.equal(current.state, "paused");
  assert.equal(current.execution_selection, null);
});

test("first execution plan atomically binds the requested destination and budget", async t => {
  const f = await fixture(t);
  f.faux.setResponses([fauxAssistantMessage("Read the requested destination")]);
  const source = await f.admission.submitUser({ requestId: "first-placement", content: "Use cluster_a for the calculations" }, context);
  await f.conversation.waitForIdle(context);
  let task = await f.begin({ source_submission_ids: [String(source.id)] });
  const params = { action: "set_execution_plan", expected_revision: task.revision,
    execution_target: { platform: "cluster_a", scheduler_entry: "main" },
    execution_intent: { source_submission_id: String(source.id), source_text: "Use cluster_a" },
    execution_policy: { placements: [{ target: { platform: "cluster_a", scheduler_entry: "main" },
      intent: { source_submission_id: String(source.id), source_text: "Use cluster_a" } }], max_in_flight: 2, max_attempts: 6 },
    execution_plan: { items: [{ id: "compute", work_id: "compute", resources: { cpus: 2, memory_mb: 1024 } }] } };
  await assert.rejects(f.controller.update({ ...params, execution_plan: { items: [{ ...params.execution_plan.items[0], depends_on: ["missing"] }] } },
    "invalid-first-plan", context), { code: "execution_plan_invalid" });
  assert.equal((await f.controller.current(context)).execution_selection, null);
  task = await f.controller.update(params, "first-plan", context);
  assert.equal(task.execution_target.platform, "cluster_a");
  assert.equal(task.execution_plan.items[0].selection.target.platform, "cluster_a");
  assert.deepEqual(codingExecutionContext(task), { unselected: true });
  task = await f.controller.update({ action: "select_execution_item", expected_revision: task.revision,
    execution_item_id: "compute" }, "first-item", context);
  assert.deepEqual((await f.controller.binding(context)).execution_context.policy, { max_in_flight: 2, max_attempts: 6, max_retries_per_work: null });
  assert.equal(codingExecutionContext(task).item.work_id, "compute");
});

test("compute destination persists and only a new user source can change it", async t => {
  const f = await fixture(t);
  f.faux.setResponses([fauxAssistantMessage("Read placement policy")]);
  const original = await f.admission.submitUser({ requestId: "placement-policy", content: "Use cluster_a" }, context);
  await f.conversation.waitForIdle(context);
  const task = await f.begin({ source_submission_ids: [String(original.id)],
    execution_target: { platform: "cluster_a", scheduler_entry: "main" },
    execution_policy: { placements: [{ target: { platform: "cluster_a", scheduler_entry: "main" },
      intent: { source_submission_id: String(original.id), source_text: "Use cluster_a" } }],
      max_in_flight: 3, max_attempts: 7 } });
  assert.equal((await f.controller.binding(context)).execution_context.selection.target.platform, "cluster_a");
  await f.reopen();
  assert.equal((await f.controller.current(context)).execution_target.platform, "cluster_a");
  await assert.rejects(f.controller.update({ action: "refine", expected_revision: task.revision,
    source_submission_ids: [task.sources[0].submission_id], execution_target: { platform: "local", scheduler_entry: "main" } }, "bad-refine", context), /new user instruction/);
  await assert.rejects(f.controller.update({ action: "progress", expected_revision: task.revision,
    execution_target: null, evidence_refs: [] }, "bad-progress", context), /Execution target changes/);
  f.faux.setResponses([fauxAssistantMessage("Using the newly requested destination")]);
  const source = await f.admission.submitUser({ requestId: "change-destination", content: "Use local for the remaining calculations" }, context);
  await f.conversation.waitForIdle(context);
  const current = await f.controller.current(context);
  await f.controller.update({ action: "refine", expected_revision: current.revision,
    source_submission_ids: [String(source.id)], execution_target: { platform: "local", scheduler_entry: "main" } }, "good-refine", context);
  const binding = (await f.controller.binding(context)).execution_context;
  assert.equal(binding.selection.target.platform, "local");
  assert.deepEqual(binding.policy, { max_in_flight: 3, max_attempts: 7, max_retries_per_work: null });
});

test("correcting a misread original target is distinct from changing user requirements", async t => {
  const { controller, begin, admission, conversation, faux } = await fixture(t);
  faux.setResponses([fauxAssistantMessage("Read original target")]);
  const source = await admission.submitUser({ requestId: "original-platform", content: "Use Slurm for the full report" }, context);
  await conversation.waitForIdle(context);
  // Resolver is deliberately mocked here to reproduce a previously misregistered task.
  let task = await begin({ source_submission_ids: [String(source.id)], execution_target: { platform: "local", scheduler_entry: "main" } });
  const originalCriteria = task.criteria;
  task = await controller.update({ action: "correct_execution", expected_revision: task.revision,
    execution_target: { platform: "cluster_a", scheduler_entry: "main" }, execution_intent: { source_submission_id: String(source.id), source_text: "Use Slurm", scheduler: "slurm" },
    reason: "Original scheduler instruction was misread" }, "correct-target", context);
  assert.equal(task.execution_target.platform, "cluster_a");
  assert.equal(task.execution_selection.version, 2);
  assert.equal(task.requirements_revision, 1);
  assert.deepEqual(task.criteria, originalCriteria);
  await assert.rejects(controller.update({ action: "refine", expected_revision: task.revision,
    execution_target: { platform: "local", scheduler_entry: "main" }, source_submission_ids: [String(source.id)] }, "change-without-source", context), { code: "task_source_required" });
});

for (const mutation of ["stale_result", "artifact_changed", "search_evidence_changed"]) test(`completion rechecks ${mutation} before closing`, async t => {
  const f = await fixture(t);
  const { controller, begin, conversation, faux, assess, kernel, artifacts } = f;
  await begin();
  let entered, finish;
  const ready = new Promise(resolve => { entered = resolve; });
  faux.setResponses([() => new Promise(resolve => { entered(); finish = () => resolve(fauxAssistantMessage("Report delivered")); })]);
  await controller.reconcile(); await ready;
  try {
    let task = await controller.current(context);
    const partial = mutation === "search_evidence_changed";
    if (partial) f.jobStates.set("job_1", { state: "failed", collection_state: "complete" });
    const item = assess(task, ["result_1"], partial ? "unmet" : "met");
    if (partial) artifacts.set("art_999", "c".repeat(64));
    await controller.update({ action: "propose_completion", expected_revision: task.revision,
      completion_outcome: partial ? "partial" : "full", completion: [item],
      ...(partial ? { stop_basis: { kind: "search_exhausted", reason: "No feasible alternative", evidence_refs: ["art_999"] },
        search_review: { attempts: [{ hypothesis: "Direct route", finding: "Blocked", evidence_ref: "art_999" }],
          alternatives: "Outside scope", budget: "Two remaining", viable_routes: [] } } : {}) }, "propose", context);
    if (partial) artifacts.set("art_999", "d".repeat(64));
    else if (mutation === "stale_result") {
      const original = kernel.execute_command;
      kernel.execute_command = async (method, params) => method === "research_read"
        ? { ref: params.ref, review_notice_count: 1 } : original(method, params);
    } else artifacts.get(item.assessment_ref).sha256 = "b".repeat(64);
  } finally { finish(); }
  await conversation.waitForIdle(context); await controller.reconcile();
  const task = await controller.current(context);
  assert.equal(task.state, "active");
  assert.equal(task.completion_outcome, null);
  assert.match(task.next_action, /do not repeat external delivery/);
});

test("execution plans release dependencies only for collected artifacts cited by validation", async t => {
  const f = await fixture(t);
  f.artifacts.set("art_1", "a".repeat(64));
  let task = await f.begin();
  const execute = f.kernel.execute_command;
  let collected = false, cited = false;
  f.kernel.execute_command = async (command, params) => {
    if (command === "job_list") return { jobs: collected ? [{ job_id: "job_1", state: "succeeded",
      collection_state: "complete", artifact_refs: ["art_1"], execution_item: { id: "a" } }] : [], next_cursor: null };
    if (command === "research_read" && params.ref === "result_1") return { ref: params.ref,
      text: JSON.stringify({ inputs: cited ? ["art_1"] : [], evidence_refs: [] }), next_offset: null };
    return execute(command, params);
  };
  task = await f.controller.update({ action: "set_execution_plan", expected_revision: task.revision,
    execution_plan: { items: ["a", "b"].map(id => ({ id, work_id: id,
      resources: { cpus: 1, memory_mb: 512 }, depends_on: id === "b" ? ["a"] : [] })) } }, "plan", context);
  await assert.rejects(f.controller.update({ action: "select_execution_item", expected_revision: task.revision,
    execution_item_id: "b" }, "blocked-item", context), /not been collected/);
  collected = true;
  assert.equal((await f.controller.current(context)).execution_progress.items[0].state, "validating");
  const completion = { action: "complete_execution_item", expected_revision: task.revision,
    execution_item_id: "a", artifact_ids: ["art_1"], evidence_refs: ["result_1"] };
  await assert.rejects(f.controller.update(completion, "unrelated-result", context), { code: "execution_item_validation_unrelated" });
  cited = true;
  task = await f.controller.update(completion, "complete-item", context);
  task = await f.controller.update({ action: "select_execution_item", expected_revision: task.revision,
    execution_item_id: "b" }, "ready-item", context);
  assert.deepEqual((await f.controller.binding(context)).execution_context.item.input_artifact_ids, ["art_1"]);
  await f.reopen();
  assert.equal((await f.controller.read({ user_task_id: task.user_task_id }, context)).execution_plan.items[0].completion.artifact_ids[0], "art_1");
});

test("artifact-only preparation releases dependencies across recovery without satisfying task criteria", async t => {
  const f = await fixture(t);
  let task = await f.begin();
  assert.equal(task.workflow_policy, "research-evidence/1");
  f.artifacts.set("art_1", "a".repeat(64));
  let jobs = [];
  const execute = f.kernel.execute_command;
  f.kernel.execute_command = async (command, params) => command === "job_list"
    ? { jobs, next_cursor: null } : execute(command, params);
  const acceptance = { mode: "artifact_integrity", reason: "Convert the input format for the next calculation." };
  const items = ["prepare", "compute"].map(id => ({ id, work_id: id, resources: { cpus: 1, memory_mb: 512 },
    ...(id === "prepare" ? { acceptance } : { depends_on: ["prepare"] }) }));
  // Exercise the public model schema as well as the controller.
  const tool = createTaskTools(() => f.controller).find(row => row.name === "task_update");
  const wrapped = wrapToolForHarness(tool, { toolContext: createToolExecutionContext({ workspace_root: "/workspace",
    session_id: "session", operation_id: null, allowed_authorities: ["task_control"], allowed_effects: ["read", "task_write"] }),
    invocation: api => ({ workspaceRoot: "/workspace", sessionId: "session", operationId: String(api.taskId) }) });
  const planArgs = { action: "set_execution_plan", expected_revision: task.revision, execution_plan: { items } };
  validateToolArguments(tool, { name: tool.name, arguments: planArgs });
  for (const invalid of [{ mode: "none", reason: "skip" }, { mode: "artifact_integrity", reason: " " },
    { ...acceptance, unchecked: true }]) {
    assert.throws(() => validateToolArguments(tool, { name: tool.name,
      arguments: { ...planArgs, execution_plan: { items: [{ ...items[0], acceptance: invalid }] } } }));
  }
  const planned = await wrapped.execute(planArgs, { taskId: 90001 }, context);
  assert.equal(planned.isError, undefined);
  task = await f.controller.current(context);
  assert.deepEqual(task.execution_plan.items[0].acceptance, acceptance);
  jobs = [{ job_id: "job_1", state: "succeeded", collection_state: "complete", artifact_refs: ["art_1"],
    execution_item: { id: "prepare" } }];
  await f.reopen();
  const completion = { action: "complete_execution_item", expected_revision: task.revision,
    execution_item_id: "prepare", artifact_ids: ["art_1"], evidence_refs: ["art_1"] };
  f.artifacts.set("art_1", "invalid-digest");
  await assert.rejects(f.controller.update(completion, "invalid-preparation", context), { code: "task_evidence_invalid" });
  assert.equal((await f.controller.current(context)).execution_plan.items[0].completion, null);
  f.artifacts.set("art_1", "a".repeat(64));
  task = await f.controller.update(completion, "accept-preparation", context);
  assert.equal(task.state, "active");
  assert.equal(task.completion, null);
  assert.equal(task.execution_plan.items[0].completion.acceptance.mode, "artifact_integrity");
  assert.deepEqual(task.execution_plan.items[0].completion.acceptance.evidence_identities, ["artifact:" + "a".repeat(64)]);
  await f.reopen();
  assert.deepEqual(await f.controller.update(completion, "accept-preparation", context), task);
  task = await f.controller.update({ action: "select_execution_item", expected_revision: task.revision,
    execution_item_id: "compute" }, "select-compute", context);
  assert.deepEqual((await f.controller.binding(context)).execution_context.item.input_artifact_ids, ["art_1"]);
  assert.equal(task.execution_plan.items[1].acceptance.mode, "scientific_result");
  await assert.rejects(f.controller.update({ action: "propose_completion", expected_revision: task.revision,
    completion_outcome: "full", completion: [] }, "cannot-bypass-criteria", context), { code: "task_completion_incomplete" });
  assert.equal(f.calls.some(call => call.command === "research_read" && call.params.ref.startsWith("result_")), false);
});

for (const scenario of ["old_schema", "missing_policy", "unknown_policy", "missing_acceptance"])
test(`unsupported persisted task ${scenario} cannot be read or resumed`, async t => {
  const f = await fixture(t);
  let task = await f.begin();
  task = await f.controller.update({ action: "set_execution_plan", expected_revision: task.revision,
    execution_plan: { items: [{ id: "a", work_id: "a", resources: { cpus: 1, memory_mb: 512 } }] } }, "plan", context);
  await f.conversation.commit(async tx => {
    const stored = await tx.doc(UserTask, f.conversation.id, task.user_task_id, null);
    if (scenario === "old_schema") stored.schema_version = "coragent-user-task/6";
    if (scenario === "missing_policy") delete stored.workflow_policy;
    if (scenario === "unknown_policy") stored.workflow_policy = "research-evidence/unknown";
    if (scenario === "missing_acceptance") delete stored.execution_plan.items[0].acceptance;
  }, context);
  await f.reopen();
  const code = scenario === "old_schema" ? "task_schema_unsupported"
    : scenario === "missing_acceptance" ? "execution_plan_invalid" : "task_workflow_policy_unsupported";
  await assert.rejects(f.controller.current(context), { code });
  await assert.rejects(f.controller.reconcile(context), { code });
  const persisted = await f.harness.snapshot(UserTask, f.conversation.id, task.user_task_id, context);
  assert.equal(persisted.revision, task.revision, "rejection must not migrate or rewrite the task");
});

test("user-directed limits can change on an existing plan without replacing work or evidence", async t => {
  const f = await fixture(t);
  let task = await f.begin();
  task = await f.controller.update({ action: "set_execution_plan", expected_revision: task.revision,
    execution_plan: { items: [{ id: "compute", work_id: "compute", resources: { cpus: 1, memory_mb: 512 } }] } }, "plan-limits", context);
  const plan = structuredClone(task.execution_plan), selection = structuredClone(task.execution_selection);
  const oldSources = task.sources.map(source => source.submission_id);
  await assert.rejects(f.controller.update({ action: "set_execution_limits", expected_revision: task.revision,
    source_submission_ids: oldSources, execution_limits: { max_attempts: null }, reason: "Invented permission" }, "limits-no-source", context),
  { code: "task_source_required" });
  f.jobStates.set("job_1", "failed");
  f.jobStates.set("job_2", "unknown");
  task = await f.controller.update({ action: "block", expected_revision: task.revision,
    block_kind: "budget_exhausted", reason: "Explicit execution limit reached", resume_when: "User adjusts execution limits",
    evidence_refs: ["job_1"] }, "blocked-limits", context);
  f.faux.setResponses([fauxAssistantMessage("Adjust the requested execution limits")]);
  const source = await f.admission.submitUser({ requestId: "raise-limits", content: "Remove the cumulative Job cap, allow 4 concurrent Jobs and 2 retries per work; continue the existing plan." }, context);
  await f.conversation.waitForIdle(context);
  task = await f.controller.current(context);
  const params = { action: "set_execution_limits", expected_revision: task.revision, source_submission_ids: [String(source.id)],
    execution_limits: { max_attempts: null, max_in_flight: 4, max_retries_per_work: 2 }, reason: "Apply the user's requested limits",
    next_action: "Reconcile job_2 before retrying compute." };
  await assert.rejects(f.controller.update({ ...params, expected_revision: task.revision - 1 }, "stale-limits", context),
    { code: "task_revision_conflict" });
  const updated = await f.controller.update(params, "update-limits", context);
  assert.equal(updated.state, "active");
  assert.deepEqual(updated.execution_plan, plan);
  assert.deepEqual(updated.execution_selection, selection);
  assert.equal(updated.user_task_id, task.user_task_id);
  assert.equal(updated.audit.at(-1).execution_limits_after.max_in_flight, 4);
  assert.deepEqual(updated.audit.at(-1).source_submission_ids, [String(source.id)]);
  assert.deepEqual(await f.controller.update(params, "update-limits", context), updated, "replaying adjustment is idempotent");
  await f.reopen();
  const read = await f.controller.current(context);
  assert.deepEqual(read.execution_usage, { limits: params.execution_limits, jobs_created: 2, in_flight: 1, in_flight_job_ids: ["job_2"] });
  assert.deepEqual(read.execution_plan, plan);
});

test("task_update(wait) rejects identical repeats without bumping revision and enforces wait finalization for the active run", async t => {
  const f = await fixture(t);
  f.jobStates.set("job_1", "running");
  let task = await f.begin();
  const baseWait = {
    action: "wait",
    wait: { job_ids: ["job_1"], mode: "all" },
    next_action: "Collect job_1 outputs and verify results.",
  };

  // Start an active Pi run that calls task_update(wait) and pauses on its closing turn.
  let enteredClosing, releaseClosing;
  const inClosing = new Promise(resolve => { enteredClosing = resolve; });
  f.faux.setResponses([
    async () => ({ ...fauxAssistantMessage(""), stopReason: "toolUse",
      content: [{ type: "toolCall", id: "wait-call", name: "task_update",
        arguments: { ...baseWait, expected_revision: (await f.controller.current(context)).revision } }] }),
    () => new Promise(resolve => { enteredClosing(); releaseClosing = () => resolve(fauxAssistantMessage("Waiting for job_1.")); }),
  ]);
  await f.admission.submitUser({ requestId: "enter-wait-run", content: "Wait for job_1." }, context);
  await inClosing;

  try {
    const waiting = await f.controller.current(context);
    assert.equal(waiting.state, "waiting");
    const revAfterWait = waiting.revision;

    // Repeating an identical wait must reject as a conflict without incrementing revision.
    await assert.rejects(
      f.controller.update({ ...baseWait, expected_revision: revAfterWait }, "dup-wait", context),
      { code: "task_already_waiting", failure_class: "conflict" },
    );
    assert.equal((await f.controller.current(context)).revision, revAfterWait);

    // Within the same run that recorded the wait, WaitFinalization blocks both reads (job_status) and writes.
    assert.match(await f.controller.toolRestriction(context, "job_status", { effect: "read" }), /already waiting/i);
    assert.match(await f.controller.toolRestriction(context, "task_update", { effect: "task_write" }), /already waiting/i);
    assert.match(await f.controller.toolRestriction(context, "job_start", { effect: "execution_control" }), /already waiting/i);
    await assert.rejects(f.controller.binding(context), { code: "task_not_active" });
  } finally {
    releaseClosing();
  }
  await f.conversation.waitForIdle(context);

  // Once the run finishes, a new user-initiated run (e.g. status question) is not blocked by WaitFinalization.
  let inStatusRun, releaseStatusRun;
  const enteredStatus = new Promise(resolve => { inStatusRun = resolve; });
  f.faux.setResponses([
    () => new Promise(resolve => { inStatusRun(); releaseStatusRun = () => resolve(fauxAssistantMessage("job_1 is still running.")); }),
  ]);
  await f.admission.submitUser({ requestId: "ask-status", content: "How is job_1 doing?" }, context);
  await enteredStatus;
  try {
    assert.equal(await f.controller.toolRestriction(context, "job_status", { effect: "read" }), null);
  } finally {
    releaseStatusRun();
  }
  await f.conversation.waitForIdle(context);
});

test("final completion invalidates if an owned Job acquires execution_conflict during completing", async t => {
  const f = await fixture(t);
  const task = await f.begin();
  f.jobStates.set("job_1", { state: "failed", collection_state: "complete", execution_conflict: null });

  let enteredDelivery, releaseDelivery;
  const inDelivery = new Promise(resolve => { enteredDelivery = resolve; });
  f.faux.setResponses([
    async () => ({
      ...fauxAssistantMessage(""),
      stopReason: "toolUse",
      content: [{
        type: "toolCall",
        id: "propose-call",
        name: "task_update",
        arguments: {
          action: "propose_completion",
          expected_revision: (await f.controller.current(context)).revision,
          completion_outcome: "full",
          completion: [f.assess(task, ["result_1"], "met")],
        },
      }],
    }),
    () => new Promise(resolve => {
      enteredDelivery();
      releaseDelivery = () => resolve(fauxAssistantMessage("Final report delivered."));
    }),
  ]);

  await f.admission.submitUser({ requestId: "close-with-late-conflict", content: "Deliver the final findings." }, context);
  await inDelivery;
  assert.equal((await f.controller.current(context)).state, "completing");

  // Simulate a late Job conflict arriving after propose_completion but before finalization.
  f.jobStates.set("job_1", {
    state: "failed",
    collection_state: "complete",
    execution_conflict: { code: "job_terminal_conflict", confirmed_state: "failed", observed_state: "succeeded" },
  });
  releaseDelivery();
  await f.conversation.waitForIdle(context);
  await f.controller.reconcile();

  const after = await f.controller.current(context);
  assert.equal(after.state, "active");
  assert.equal(after.completion, null);
  assert.ok(after.audit.some(entry => entry.action === "completion_invalidated"));
  assert.match(after.reason, /conflicted Jobs/i);
});

test("transient job_list timeout during final completion retries cleanly without restarting or repeating delivery", async t => {
  const f = await fixture(t);
  const task = await f.begin();
  f.jobStates.set("job_1", { state: "succeeded", collection_state: "complete", execution_conflict: null });

  let enteredDelivery, releaseDelivery;
  const inDelivery = new Promise(resolve => { enteredDelivery = resolve; });
  let modelCalls = 0;
  f.faux.setResponses([
    async () => {
      modelCalls += 1;
      return {
        ...fauxAssistantMessage(""),
        stopReason: "toolUse",
        content: [{
          type: "toolCall",
          id: "propose-call-timeout",
          name: "task_update",
          arguments: {
            action: "propose_completion",
            expected_revision: (await f.controller.current(context)).revision,
            completion_outcome: "full",
            completion: [f.assess(task, ["result_1"], "met")],
          },
        }],
      };
    },
    () => new Promise(resolve => {
      modelCalls += 1;
      enteredDelivery();
      releaseDelivery = () => resolve(fauxAssistantMessage("Final report delivered once."));
    }),
  ]);

  await f.admission.submitUser({ requestId: "close-with-transient-timeout", content: "Deliver the final findings." }, context);
  await inDelivery;
  assert.equal((await f.controller.current(context)).state, "completing");

  // Simulate a transient job_list timeout during finalization check.
  const originalQuery = f.kernel.execute_command;
  let failJobList = true;
  let failedCalls = 0;
  f.kernel.execute_command = async (command, params) => {
    if (command === "job_list" && failJobList) {
      failedCalls += 1;
      throw Object.assign(new Error("job_list timed out"), { code: "request_timeout" });
    }
    return originalQuery(command, params);
  };

  try {
    releaseDelivery();
    await f.conversation.waitForIdle(context);
    await f.controller.reconcile();

    // Transient read failure must keep the completion proposal intact and issue zero new model calls.
    assert.ok(failedCalls >= 1);
    const mid = await f.controller.current(context, { includeExecution: false });
    assert.equal(mid.state, "completing");
    assert.ok(mid.completion);
    assert.equal(mid.audit.some(entry => entry.action === "completion_invalidated"), false);
    assert.equal(modelCalls, 2);

    // Next reconcile succeeds and transitions cleanly to completed with no extra model calls.
    failJobList = false;
    await f.controller.reconcile();
    const done = await f.controller.current(context);
    assert.equal(done.state, "completed");
    assert.equal(modelCalls, 2);
  } finally {
    f.kernel.execute_command = originalQuery;
    releaseDelivery?.();
  }
});

test("final completion invalidates if an owned Job acquires execution_conflict during artifact_read", async t => {
  const f = await fixture(t);
  const task = await f.begin();
  f.jobStates.set("job_1", { state: "succeeded", collection_state: "complete", execution_conflict: null });

  let enteredDelivery, releaseDelivery;
  const inDelivery = new Promise(resolve => { enteredDelivery = resolve; });
  f.faux.setResponses([
    async () => ({
      ...fauxAssistantMessage(""),
      stopReason: "toolUse",
      content: [{
        type: "toolCall",
        id: "propose-conflict-during-artifact-read",
        name: "task_update",
        arguments: {
          action: "propose_completion",
          expected_revision: (await f.controller.current(context)).revision,
          completion_outcome: "full",
          completion: [f.assess(task, ["result_1"], "met")],
        },
      }],
    }),
    () => new Promise(resolve => {
      enteredDelivery();
      releaseDelivery = () => resolve(fauxAssistantMessage("Final report delivered."));
    }),
  ]);

  await f.admission.submitUser({ requestId: "close-conflict-during-read", content: "Deliver the final findings." }, context);
  await inDelivery;
  assert.equal((await f.controller.current(context)).state, "completing");

  const original = f.kernel.execute_command;
  let injectedConflict = false;
  f.kernel.execute_command = async (command, params) => {
    const result = await original(command, params);
    if (command === "artifact_read" && !injectedConflict) {
      injectedConflict = true;
      f.jobStates.set("job_1", {
        state: "failed",
        collection_state: "failed",
        execution_conflict: {
          kind: "job_terminal_conflict",
          message: "Late conflict recorded during artifact_read re-verification",
        },
      });
    }
    return result;
  };

  try {
    releaseDelivery();
    await f.conversation.waitForIdle(context);
    await f.controller.reconcile();
  } finally {
    f.kernel.execute_command = original;
    releaseDelivery?.();
  }

  assert.equal(injectedConflict, true);
  const after = await f.controller.current(context);
  assert.equal(after.state, "active");
  assert.notEqual(after.state, "completed");
  assert.notEqual(after.state, "partial");
  assert.equal(after.completion, null);
  assert.ok(after.audit.some(entry => entry.action === "completion_invalidated"));
  assert.match(after.reason, /conflicted Jobs/i);
});

test("transient artifact_read timeout during final completion retries cleanly without restarting or repeating delivery", async t => {
  const f = await fixture(t);
  const task = await f.begin();
  f.jobStates.set("job_1", { state: "succeeded", collection_state: "complete", execution_conflict: null });

  let enteredDelivery, releaseDelivery;
  const inDelivery = new Promise(resolve => { enteredDelivery = resolve; });
  let modelCalls = 0;
  f.faux.setResponses([
    async () => {
      modelCalls += 1;
      return {
        ...fauxAssistantMessage(""),
        stopReason: "toolUse",
        content: [{
          type: "toolCall",
          id: "propose-artifact-timeout",
          name: "task_update",
          arguments: {
            action: "propose_completion",
            expected_revision: (await f.controller.current(context)).revision,
            completion_outcome: "full",
            completion: [f.assess(task, ["result_1"], "met")],
          },
        }],
      };
    },
    () => new Promise(resolve => {
      modelCalls += 1;
      enteredDelivery();
      releaseDelivery = () => resolve(fauxAssistantMessage("Final report delivered once."));
    }),
  ]);

  await f.admission.submitUser({ requestId: "close-with-artifact-timeout", content: "Deliver the final findings." }, context);
  await inDelivery;
  assert.equal((await f.controller.current(context)).state, "completing");

  const original = f.kernel.execute_command;
  let failArtifactRead = true;
  let failedCalls = 0;
  f.kernel.execute_command = async (command, params) => {
    if (command === "artifact_read" && failArtifactRead) {
      failedCalls += 1;
      throw Object.assign(new Error("artifact_read timed out"), { code: "kernel_request_timeout" });
    }
    return original(command, params);
  };

  try {
    releaseDelivery();
    await f.conversation.waitForIdle(context);
    await f.controller.reconcile();

    assert.ok(failedCalls >= 1);
    const mid = await f.controller.current(context, { includeExecution: false });
    assert.equal(mid.state, "completing");
    assert.ok(mid.completion);
    assert.equal(mid.audit.some(entry => entry.action === "completion_invalidated"), false);
    assert.equal(modelCalls, 2);

    failArtifactRead = false;
    await f.controller.reconcile();
    const done = await f.controller.current(context);
    assert.equal(done.state, "completed");
    assert.equal(modelCalls, 2);
  } finally {
    f.kernel.execute_command = original;
    releaseDelivery?.();
  }
});

test("transient verifyEvidence job_list timeout during final completion retries cleanly without restarting or repeating delivery", async t => {
  const f = await fixture(t);
  const task = await f.begin();
  f.jobStates.set("job_1", { state: "succeeded", collection_state: "complete", execution_conflict: null });

  const baseExecute = f.kernel.execute_command;
  let failVerifyEvidenceJobList = false;
  let failedCalls = 0;
  let jobListCallsDuringReconcile = 0;
  let trackingReconcile = false;
  f.kernel.execute_command = async (command, params) => {
    if (command === "job_status") {
      const value = f.jobStates.get(params.job_id);
      return typeof value === "string" ? { job_id: params.job_id, state: value } : { job_id: params.job_id, ...value };
    }
    if (command === "job_list" && trackingReconcile) {
      jobListCallsDuringReconcile += 1;
      if (failVerifyEvidenceJobList) {
        failedCalls += 1;
        throw Object.assign(new Error("verifyEvidence job_list timed out"), { code: "kernel_request_timeout" });
      }
    }
    return baseExecute(command, params);
  };

  let enteredDelivery, releaseDelivery;
  const inDelivery = new Promise(resolve => { enteredDelivery = resolve; });
  let modelCalls = 0;
  f.faux.setResponses([
    async () => {
      modelCalls += 1;
      return {
        ...fauxAssistantMessage(""),
        stopReason: "toolUse",
        content: [{
          type: "toolCall",
          id: "propose-job-evidence-timeout",
          name: "task_update",
          arguments: {
            action: "propose_completion",
            expected_revision: (await f.controller.current(context)).revision,
            completion_outcome: "full",
            completion: [f.assess(task, ["result_1", "job_1"], "met")],
          },
        }],
      };
    },
    () => new Promise(resolve => {
      modelCalls += 1;
      enteredDelivery();
      releaseDelivery = () => resolve(fauxAssistantMessage("Final report with job evidence delivered once."));
    }),
  ]);

  try {
    await f.admission.submitUser({ requestId: "close-with-job-evidence-timeout", content: "Deliver findings citing job_1." }, context);
    await inDelivery;
    assert.equal((await f.controller.current(context)).state, "completing");

    trackingReconcile = true;
    failVerifyEvidenceJobList = true;
    releaseDelivery();
    await f.conversation.waitForIdle(context);
    await f.controller.reconcile();

    assert.ok(failedCalls >= 1);
    const mid = await f.controller.current(context, { includeExecution: false });
    assert.equal(mid.state, "completing");
    assert.ok(mid.completion);
    assert.equal(mid.audit.some(entry => entry.action === "completion_invalidated"), false);
    assert.equal(modelCalls, 2);

    // Recover: verifyEvidence calls job_list and post-assessment final check calls job_list again.
    jobListCallsDuringReconcile = 0;
    failVerifyEvidenceJobList = false;
    await f.controller.reconcile();
    assert.ok(jobListCallsDuringReconcile >= 2);
    const done = await f.controller.current(context, { includeExecution: false });
    assert.equal(done.state, "completed");
    assert.equal(modelCalls, 2);
  } finally {
    f.kernel.execute_command = baseExecute;
    releaseDelivery?.();
  }
});

test("disabled automatic continuation settles delivered completing tasks, clears finalization, and allows hibernation without launching new inputs", async t => {
  const f = await fixture(t, new MemoryStorage(), { enabled: false });
  const task = await f.begin();
  f.jobStates.set("job_1", { state: "succeeded", collection_state: "complete", execution_conflict: null });

  let modelCalls = 0;
  f.faux.setResponses([
    async () => {
      modelCalls += 1;
      return {
        ...fauxAssistantMessage(""),
        stopReason: "toolUse",
        content: [{
          type: "toolCall",
          id: "propose-disabled-auto-complete",
          name: "task_update",
          arguments: {
            action: "propose_completion",
            expected_revision: (await f.controller.current(context)).revision,
            completion_outcome: "full",
            completion: [f.assess(task, ["result_1"], "met")],
          },
        }],
      };
    },
    () => {
      modelCalls += 1;
      return fauxAssistantMessage("Final report delivered while automatic continuation is disabled.");
    },
  ]);

  await f.admission.submitUser({ requestId: "close-disabled-auto", content: "Deliver final findings." }, context);
  await f.conversation.waitForIdle(context);

  const before = await f.controller.current(context, { includeExecution: false });
  assert.equal(before.state, "completing");
  const delivery = await (await f.harness.submission(before.completion_submission_id, context)).status(context);
  assert.equal(delivery.status, "done");
  const [indexBefore, liveBefore, inboxBefore] = await Promise.all([
    f.harness.snapshot(UserTasks, f.conversation.id, context),
    f.harness.snapshot(LiveDoc, f.conversation.id, context),
    f.harness.snapshot(InboxDoc, f.conversation.id, context),
  ]);
  assert.deepEqual(
    sessionWorkReasons({
      index: indexBefore,
      task: before,
      live: liveBefore,
      inbox: inboxBefore,
      completionSubmission: delivery,
      automaticContinuationEnabled: false,
    }),
    ["finalization"],
  );

  // Reconcile must locally verify and settle to completed without submitting any automatic input.
  await f.controller.reconcile();
  await f.controller.reconcile();
  const after = await f.controller.current(context, { includeExecution: false });
  assert.equal(after.state, "completed");
  assert.equal(modelCalls, 2);

  const [indexAfter, liveAfter, inboxAfter] = await Promise.all([
    f.harness.snapshot(UserTasks, f.conversation.id, context),
    f.harness.snapshot(LiveDoc, f.conversation.id, context),
    f.harness.snapshot(InboxDoc, f.conversation.id, context),
  ]);
  assert.deepEqual(
    sessionWorkReasons({
      index: indexAfter,
      task: after,
      live: liveAfter,
      inbox: inboxAfter,
      completionSubmission: delivery,
      automaticContinuationEnabled: false,
    }),
    [],
  );
});

test("negative scientific evidence cannot release dependent work or be reused as approval", async t => {
  const f = await fixture(t);
  f.artifacts.set("art_1", "a".repeat(64));
  let task = await f.begin();
  const execute = f.kernel.execute_command;
  const publications = [{ ref: "result_4", sequence: 10 }, { ref: "result_1", sequence: 11 }];
  f.kernel.execute_command = async (command, params) => {
    if (command === "research_search") return {
      index_sequence: publications.at(-1).sequence, next_offset: null,
      records: publications.filter(row => row.sequence > (params.after_sequence ?? 0)),
    };
    if (command === "research_read" && params.ref?.startsWith("result_")) {
      return { ref: params.ref, text: JSON.stringify({ inputs: ["art_1"], evidence_refs: [] }), next_offset: null };
    }
    return execute(command, params);
  };
  task = await f.controller.update({ action: "set_execution_plan", expected_revision: task.revision,
    execution_plan: { items: ["a", "b"].map(id => ({ id, work_id: id,
      resources: { cpus: 1, memory_mb: 512 }, depends_on: id === "b" ? ["a"] : [] })) } }, "plan", context);
  const job = { state: "succeeded", collection_state: "complete", artifact_refs: ["art_1"],
    latest_result_receipt_ref: "job_result_1", execution_item: { id: "a" } };
  const rejection = { action: "reject_execution_item", expected_revision: task.revision, execution_item_id: "a",
    artifact_ids: ["art_1"], evidence_refs: ["result_1"], reason: "The mode points to another product" };
  const tool = createTaskTools(() => f.controller).find(row => row.name === "task_update");
  validateToolArguments(tool, { name: tool.name, arguments: rejection });
  const { reason, ...withoutReason } = rejection;
  assert.throws(() => validateToolArguments(tool, { name: tool.name, arguments: withoutReason }));
  f.jobStates.set("job_1", { ...job, collection_state: "partial" });
  await assert.rejects(f.controller.update(rejection, "partial", context), { code: "execution_item_unsettled" });
  f.jobStates.set("job_1", job);
  await assert.rejects(f.controller.update({ ...rejection, evidence_refs: ["art_1"] }, "missing-result", context),
    { code: "execution_item_validation_required" });
  task = await f.controller.update(rejection, "reject", context);
  await f.reopen();
  const current = await f.controller.current(context);
  assert.equal(current.execution_plan.items[0].rejection.reason, reason);
  assert.equal(current.execution_plan.items[0].rejection.review_sequence, 11);
  assert.deepEqual(current.execution_progress.items.map(row => row.state), ["rejected", "blocked"]);
  await assert.rejects(f.controller.update({ action: "select_execution_item", expected_revision: task.revision,
    execution_item_id: "b" }, "blocked", context), /not been collected/);
  const complete = { ...withoutReason, action: "complete_execution_item", expected_revision: task.revision };
  await assert.rejects(f.controller.update(complete, "reuse", context), { code: "execution_item_validation_unrelated" });
  f.jobStates.set("job_1", { ...job, latest_result_receipt_ref: "job_result_2" });
  assert.equal((await f.controller.current(context)).execution_progress.items[0].state, "validating");
  await assert.rejects(f.controller.update({ ...complete, evidence_refs: ["result_4"] }, "unreviewed-old", context),
    { code: "execution_item_validation_unrelated" });
  publications.push({ ref: "result_2", sequence: 12 });
  task = await f.controller.update({ ...rejection, expected_revision: task.revision,
    evidence_refs: ["result_2"] }, "reject-again", context);
  complete.expected_revision = task.revision;
  await assert.rejects(f.controller.update(complete, "older-rejection", context), { code: "execution_item_validation_unrelated" });
  publications.push({ ref: "result_3", sequence: 13 });
  task = await f.controller.update({ ...complete, evidence_refs: ["result_3"] }, "corrected", context);
  assert.equal(task.execution_plan.items[0].rejection, undefined);
  assert.equal(task.execution_plan.items[0].completion.acceptance.receipt_id, "job_result_2");
  await f.reopen();
  const audit = (await f.controller.current(context)).audit.filter(row => row.action === "reject_execution_item");
  assert.deepEqual(audit.map(row => [row.execution_item_id, row.receipt_id, row.evidence_refs, row.review_sequence]), [
    ["a", "job_result_1", ["result_1"], 11], ["a", "job_result_2", ["result_2"], 12],
  ]);
  assert.equal((await f.controller.current(context)).execution_progress.items[1].state, "ready");
});

test("legacy rejection is copied to audit when corrected", async t => {
  const f = await fixture(t);
  f.artifacts.set("art_1", "a".repeat(64));
  let task = await f.begin();
  const execute = f.kernel.execute_command;
  const publications = [{ ref: "result_1", sequence: 10 }];
  f.kernel.execute_command = async (command, params) => {
    if (command === "research_search") return {
      index_sequence: publications.at(-1).sequence, next_offset: null,
      records: publications.filter(row => row.sequence > (params.after_sequence ?? 0)),
    };
    if (command === "research_read" && params.ref?.startsWith("result_")) {
      const created_at = params.ref === "result_2" ? new Date(Date.now() + 1000).toISOString() : undefined;
      return { ref: params.ref, text: JSON.stringify({ created_at, inputs: ["art_1"], evidence_refs: [] }), next_offset: null };
    }
    return execute(command, params);
  };
  task = await f.controller.update({ action: "set_execution_plan", expected_revision: task.revision,
    execution_plan: { items: [{ id: "a", work_id: "a", resources: { cpus: 1, memory_mb: 512 } }] } }, "plan", context);
  f.jobStates.set("job_1", { state: "succeeded", collection_state: "complete", artifact_refs: ["art_1"],
    latest_result_receipt_ref: "job_result_1", execution_item: { id: "a" } });
  task = await f.controller.update({ action: "reject_execution_item", expected_revision: task.revision,
    execution_item_id: "a", artifact_ids: ["art_1"], evidence_refs: ["result_1"], reason: "Needs a revised interpretation" }, "reject", context);
  const rejected = (await f.controller.current(context)).execution_plan.items[0].rejection;
  await f.conversation.commit(async tx => {
    const stored = await tx.doc(UserTask, f.conversation.id, task.user_task_id, null);
    stored.execution_plan.items[0].rejection = { ...rejected, rejected_result_refs: ["result_1"] };
    delete stored.execution_plan.items[0].rejection.review_sequence;
  }, context);
  f.jobStates.set("job_1", { state: "succeeded", collection_state: "complete", artifact_refs: ["art_1"],
    latest_result_receipt_ref: "job_result_2", execution_item: { id: "a" } });
  publications.push({ ref: "result_2", sequence: 11 });
  task = await f.controller.update({ action: "complete_execution_item", expected_revision: task.revision,
    execution_item_id: "a", artifact_ids: ["art_1"], evidence_refs: ["result_2"] }, "correct", context);
  const audit = (await f.controller.current(context)).audit.find(row => row.action === "complete_execution_item");
  const legacyRejection = { ...rejected, rejected_result_refs: ["result_1"] };
  delete legacyRejection.review_sequence;
  assert.deepEqual(audit.previous_rejection, legacyRejection);
});
