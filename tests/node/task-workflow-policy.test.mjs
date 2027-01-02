import assert from "node:assert/strict";
import test from "node:test";
import { WORKFLOW_POLICY, workflowPolicy, executionAcceptance, newExecutionAcceptance, verifyExecutionAcceptance } from "../../apps/agent/tasks/workflow-policy.mjs";

const artifactGate = { mode: "artifact_integrity", reason: "Convert the input table; no scientific conclusion is asserted." };

function fixture() {
  const reads = [], verified = [];
  return { reads, verified, input: {
    task: { user_task_id: "task_1", workflow_policy: WORKFLOW_POLICY },
    item: { acceptance: artifactGate },
    job: { job_id: "job_1", state: "succeeded", collection_state: "complete", artifact_refs: ["art_1", "art_2"] },
    params: { artifact_ids: ["art_1", "art_2"], evidence_refs: ["art_1", "art_2"] },
    kernel: { async execute_command(command, params) {
      reads.push({ command, params });
      return { text: JSON.stringify({ inputs: ["art_1"], evidence_refs: ["art_2"] }), next_offset: null };
    } },
    verifyEvidence: async (refs, _ctx, options) => {
      verified.push({ refs, options });
      return ["artifact:digest1", "artifact:digest2"];
    },
  } };
}

test("new items default to scientific acceptance but persisted policy and acceptance fields are mandatory", () => {
  assert.equal(workflowPolicy({ workflow_policy: WORKFLOW_POLICY }).id, WORKFLOW_POLICY);
  assert.equal(newExecutionAcceptance({ workflow_policy: WORKFLOW_POLICY }).mode, "scientific_result");
  for (const version of [undefined, "research-evidence/2", "", null, {}])
    assert.throws(() => workflowPolicy({ workflow_policy: version }), { code: "task_workflow_policy_unsupported" });
  for (const value of [undefined, null, {}, { mode: "none", reason: "skip" }, { ...artifactGate, reason: " " }, { ...artifactGate, skip: true }])
    assert.throws(() => executionAcceptance(value), { code: "execution_plan_invalid" });
});

test("artifact handoff checks fixed evidence without reading or publishing a scientific Result", async () => {
  const f = fixture();
  const receipt = await verifyExecutionAcceptance(f.input);
  assert.equal(receipt.mode, "artifact_integrity");
  assert.equal(receipt.job_id, "job_1");
  assert.deepEqual(receipt.evidence_identities, ["artifact:digest1", "artifact:digest2"]);
  assert.deepEqual(f.reads, []);
  assert.deepEqual(f.verified, [{ refs: ["art_1", "art_2"],
    options: { completion: true, current: true, userTaskId: "task_1" } }]);
});

test("artifact acceptance still rejects failed, uncollected, conflicting and unrelated work", async () => {
  for (const change of [{ state: "failed" }, { state: "unknown" }, { collection_state: "pending" }, { execution_conflict: true }]) {
    const f = fixture();
    Object.assign(f.input.job, change);
    await assert.rejects(verifyExecutionAcceptance(f.input), { code: "execution_item_unsettled" });
  }
  const f = fixture();
  f.input.params.artifact_ids.push("art_3");
  await assert.rejects(verifyExecutionAcceptance(f.input), { code: "execution_item_artifacts_invalid" });
  f.input.params.artifact_ids = [];
  await assert.rejects(verifyExecutionAcceptance(f.input), { code: "execution_item_artifacts_invalid" });
});

test("artifact gate cannot omit an output from evidence or ignore an unreadable or changed artifact", async () => {
  const f = fixture();
  f.input.params.evidence_refs = ["art_1"];
  await assert.rejects(verifyExecutionAcceptance(f.input), { code: "execution_item_validation_unrelated" });
  f.input.params.evidence_refs.push("art_2");
  f.input.verifyEvidence = async () => { throw Object.assign(new Error("Artifact digest mismatch"), { code: "artifact_corrupt" }); };
  await assert.rejects(verifyExecutionAcceptance(f.input), { code: "artifact_corrupt" });
});

test("default gate requires a Result citing every handoff and retains current-evidence verification", async () => {
  const f = fixture();
  f.input.item = { acceptance: newExecutionAcceptance(f.input.task) };
  await assert.rejects(verifyExecutionAcceptance(f.input), { code: "execution_item_validation_required" });
  f.input.params.evidence_refs = ["result_1"];
  const receipt = await verifyExecutionAcceptance(f.input);
  assert.equal(receipt.mode, "scientific_result");
  assert.deepEqual(f.verified[0].refs, ["result_1", "art_1", "art_2"]);
  f.input.kernel.execute_command = async () => ({ text: JSON.stringify({ inputs: ["art_1"], evidence_refs: [] }), next_offset: null });
  await assert.rejects(verifyExecutionAcceptance(f.input), { code: "execution_item_validation_unrelated" });
});

test("only Results published after rejection can cover the handoff, including across search pages", async () => {
  const { input, verified } = fixture();
  input.item = { acceptance: newExecutionAcceptance(input.task), rejection: { review_sequence: 42 } };
  const pages = [];
  input.kernel.execute_command = async (command, params) => {
    if (command === "research_search") {
      assert.equal(params.kind, "result");
      assert.equal(params.after_sequence, 42);
      pages.push(params.offset);
      return params.offset === 0
        ? { records: [{ ref: "result_3", sequence: 44 }], next_offset: 1 }
        : { records: [{ ref: "result_2", sequence: 43 }], next_offset: null };
    }
    assert.equal(command, "research_read");
    assert.notEqual(params.ref, "result_1");
    return { text: JSON.stringify({ inputs: [params.ref === "result_2" ? "art_1" : "art_2"], evidence_refs: [] }),
      next_offset: null };
  };
  input.params.evidence_refs = ["result_1", "result_2"];
  await assert.rejects(verifyExecutionAcceptance(input), { code: "execution_item_validation_unrelated" });
  assert.deepEqual(pages, [0, 1]);
  input.params.evidence_refs.push("result_3");
  await verifyExecutionAcceptance(input);
  assert.deepEqual(verified[0].refs, ["result_1", "result_2", "result_3", "art_1", "art_2"]);
});

test("stored rejections without a journal position require a provably later publication", async () => {
  const { input } = fixture();
  const at = "2026-01-01T00:00:00.000Z";
  input.item = { acceptance: newExecutionAcceptance(input.task), rejection: { at, rejected_result_refs: ["result_1"] } };
  input.params.evidence_refs = ["result_1", "result_2"];
  for (const created_at of [undefined, "invalid", at, "2026-01-01T00:00:01+00:00"]) {
    input.kernel.execute_command = async (command, { ref }) => {
      assert.equal(command, "research_read");
      assert.equal(ref, "result_2");
      return { text: JSON.stringify({ created_at, inputs: ["art_1", "art_2"], evidence_refs: [] }), next_offset: null };
    };
    if (Date.parse(created_at) > Date.parse(at)) await verifyExecutionAcceptance(input);
    else await assert.rejects(verifyExecutionAcceptance(input), { code: "execution_item_validation_unrelated" });
  }
});

test("unsettled Job diagnostics distinguish retry, collection, reconciliation and waiting", async () => {
  for (const [change, hint] of [
    [{ state: "failed" }, /diagnostics.*work_id.*request_id/],
    [{ state: "timed_out" }, /timed_out.*diagnostics/],
    [{ state: "cancelled" }, /cancelled.*diagnostics/],
    [{ state: "unknown" }, /reconcile/],
    [{ state: "running" }, /Wait for terminal/],
    [{ collection_state: "pending" }, /job_collect/],
    [{ execution_conflict: true }, /reconcile/],
  ]) {
    const { input } = fixture();
    Object.assign(input.job, change);
    for (const action of ["complete_execution_item", "reject_execution_item"]) {
      input.params.action = action;
      await assert.rejects(verifyExecutionAcceptance(input), { code: "execution_item_unsettled", message: hint });
    }
  }
});

test("scientific assessment errors identify only missing handoff artifacts", async () => {
  const { input } = fixture();
  input.item.acceptance = newExecutionAcceptance(input.task);
  input.params.evidence_refs = ["result_1"];
  input.kernel.execute_command = async () => ({ text: JSON.stringify({ inputs: ["art_1"], evidence_refs: [] }), next_offset: null });
  await assert.rejects(verifyExecutionAcceptance(input), { code: "execution_item_validation_unrelated", message: /evidence_refs: art_2$/ });
});
