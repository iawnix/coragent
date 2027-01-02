# Multi-platform task execution

Keep one research Task with multiple work items. Each Job pins one platform and entry; this does not
split a tightly coupled MPI process across unrelated clusters.

## Contents

- [Placement and dispatch](#placement-and-dispatch)
- [Item acceptance](#item-acceptance)
- [Retries and capacity](#retries-and-capacity)

## Placement and dispatch

When an unbound Task needs calculation, bind its default and explicitly permitted placements with
`task_update action=bind_execution`:

```json
{
  "action": "bind_execution",
  "expected_revision": 1,
  "execution_target": {"platform": "compute-a", "scheduler_entry": "pool"},
  "execution_intent": {"source_submission_id": "1", "source_text": "Use compute-a pool"},
  "execution_policy": {
    "placements": [
      {"target": {"platform": "compute-a", "scheduler_entry": "pool"},
       "intent": {"source_submission_id": "1", "source_text": "Use compute-a pool"}},
      {"target": {"platform": "cluster-b", "scheduler_entry": "main"},
       "intent": {"source_submission_id": "1", "source_text": "Use cluster-b main"}}
    ],
    "max_in_flight": 4,
    "max_attempts": null,
    "max_retries_per_work": null
  }
}
```

Use the actual current task revision and exact excerpts present in its user submissions. The default must
be in the allowed placements. Do not invent permission. `task_begin` may receive the same execution fields
when calculation is already intended; ordinary research task creation omits them.

Use task_update action=set_execution_plan with execution_plan.items. Each item requires id, work_id and
resources (cpus and memory_mb); optional fields include target, depends_on, input_artifact_ids and acceptance. References in
depends_on are item IDs. Reject cycles and unknown dependencies. Omitting target uses the policy default.
Submitted/completed items cannot be changed or removed by a plan revision.
For an unbound task, the first `set_execution_plan` can include the execution target, intent and policy to
bind them atomically with the plan; omitting them resolves the configured default under the task's user
constraints. A failed plan leaves the task unbound. A bound task's plan uses its existing policy; change
that policy with `refine` and a new user source before creating a plan. An existing plan pins placement policy. Numeric limits can still change through `set_execution_limits`.

Select a ready item with task_update action=select_execution_item and execution_item_id. Preparation bash
receives its trusted CORAGENT_TASK_EXECUTION context; ordinary commands still run locally. Prepare with the
item's work identity, input artifacts and resources. Submit the returned request unchanged. Runtime enforces
the context and any explicitly configured concurrency, total-Job and per-work retry limits. An unknown Job still occupies a slot.

Use task_read execution_progress for ready/blocked items and their Job states. Dispatch independent ready
items within the budget; wait through the existing task workflow when all remaining work is blocked on Jobs.
Never resubmit an uncertain item with a fresh request ID; use job_reconcile on its existing Job.

If preflight invalidates an unsubmitted item, preserve the diagnostic as a Result or Artifact. Revise with `set_execution_plan` and omit only the invalid drafts. Keep other pending items and update their dependencies. Include `execution_plan.withdrawal` with `reason` and `evidence_ref` for the omitted items. Use `items: []` with this evidence if no drafts remain. Submitted work stays on record. Never submit a duplicate or placeholder to clear a plan. Withdrawal alone does not establish search exhaustion.

## Item acceptance

Declare each item's dependency handoff gate in `acceptance` when setting the plan. New items default to
`scientific_result`; omission on a revised item retains its previous gate. For operational steps (such as
format conversion) **and intermediate exploratory, preparation, or screening calculations** whose outputs
feed the next step without constituting a standalone citable scientific conclusion, explicitly declare
`{"mode":"artifact_integrity","reason":"Hand off fixed candidate/preparation outputs to the next step; no standalone scientific conclusion is asserted."}`.
This prevents manufacturing throwaway `Result` records that clutter Research Memory; reserve
`scientific_result` for milestone validation, characterization, or deliverable conclusion gates.
Choose `artifact_integrity` only when fixed collected outputs suffice for the next step; scientific claims still require
domain checks. Submitted or completed items cannot change their gate or its reason.
Persisted items without `acceptance` are rejected; the creation default does not repair older plans.

After successful execution, collect outputs and call `task_update action=complete_execution_item` with
`execution_item_id`, `artifact_ids` and `evidence_refs`:

- `scientific_result`: publish a current scientific validation Result, include it in `evidence_refs`, and cite
  every handoff Artifact in the Result's `inputs` or `evidence_refs`.
- `artifact_integrity`: include every handoff Artifact itself in `evidence_refs`; no scientific Result is required.
  Core verifies readable, fixed outputs from the successful collected Job. This does not verify semantic or scientific correctness.

Both modes reject failed, uncollected or conflicting Jobs and artifacts outside the item's collected Job.
`task_read` exposes the selected gate and the completion's Job/evidence identities. Downstream context requires
the handoff artifacts as inputs; the preparer stages their verified payloads at `inputs/artifacts/<artifact_id>/payload`.
Collection/transfer failure requires recollection, not another execution. Native exit success alone does not
release dependencies. Completing a step does not complete the Task or relax any final criterion assessment.

For a raw log passed solely to a parser, `artifact_integrity` can gate the file transfer. Keep `scientific_result` for the assessment.

When a successful, fully collected Job fails scientific criteria, publish a current Result citing the assessed files. Use `task_update action=reject_execution_item` with `execution_item_id`, `artifact_ids`, `evidence_refs` including that Result, and `reason`. This settles the reviewed collection as `rejected` and keeps dependents blocked. A different receipt requires review. For a correction or repeat review, publish Results after the latest rejection that together cite every handoff Artifact. Earlier Results may provide context. Review prior decisions with `task_read` using `field="audit"`. Resolve collection and parsing problems separately before deciding the scientific outcome.

## Retries and capacity

Pause stops new dispatch; cancellation distinguishes retaining Jobs from requesting their cancellation.
Preserve submitted work and evidence in plan revisions. Retry a settled failed/timed-out/cancelled item with
the same item/work_id and a new request identity; it consumes only that work's retry allowance. Never evade
a retry cap by renaming the work. Identical computation also requires the job_start repeat predecessor/reason/budget
contract. Successful items require collection/validation, not automatic resubmission.
For prepared files/references, supply `repeat` with the settled predecessor. The runtime derives a stable
attempt identity; preserve the original request bytes and work_id. Repeating that declaration reuses its Job.

For optional automatic placement set execution_policy.automatic_placement=true. An item supplies backend
and candidates instead of target. Every candidate must belong to the pinned policy. Selection requires
known sufficient free CPU/memory and a configured backend, excludes paused/stale observations, and accounts
for earlier allocations in the same plan. It records a placement_reason; preparation still verifies software.
Unknown capacity (schedulers that do not report live per-node/pool availability) cannot justify automatic placement; scheduler adapters that report live pool or per-node CPU/memory/GPU availability support automatic placement.
Use explicit placement for entries without live capacity reporting. max_in_flight limits admission in the workspace; the underlying
scheduler or queue pool controls shared capacity across workspaces.

Task limits default to null (no extra task cap). The example explicitly opts into four concurrent Jobs.
`max_attempts` is the legacy name for cumulative Jobs, including successful work; it is independent of
`max_retries_per_work`. A retry cap of zero allows only the initial Job. Existing numeric policies are preserved.
Read `task_read.execution_usage` for current limits and usage. Capacity responses carry occupying Job IDs
and create no new Job; continue independent work or wait for owned Jobs with `mode=any`, then retry the
same request after capacity becomes available. Reconcile unknown/conflicting Jobs first.

To adjust limits on an existing plan, cite the user's new instruction and use the current revision:

```json
{
  "action": "set_execution_limits",
  "expected_revision": 4,
  "source_submission_ids": ["2"],
  "reason": "The user requested removal of the cumulative Job cap",
  "execution_limits": {"max_attempts": null}
}
```

Omitted limits stay unchanged. This preserves Jobs, artifacts, plan definitions and placements, records
old/new limits in the audit, and resumes a task blocked for `budget_exhausted`. It does not resume unrelated
blockers or paused tasks. A new task or manual record edits are unnecessary.
