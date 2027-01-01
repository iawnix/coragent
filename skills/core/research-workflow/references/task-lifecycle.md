# Task lifecycle

Use actual submission IDs from the latest `runtime_control` snapshot for this run; an empty list means this run has no new user instruction. Do not reuse IDs from older control snapshots. Use current IDs, not invented IDs, research `user_*` references, quoted history or Monitor events. Use the latest revision from `task_read`, `task_begin` or `task_update` as `expected_revision` when updating state. Refresh after relevant task changes or a revision conflict; do not reread unchanged task state before every ordinary file read. Follow-up instructions remain part of the current assignment unless the user changes its scope.

Task tools return current facts and a `read_more` index for history or oversized fields. Retrieve needed details with `task_read(field=..., offset=..., expected_digest=...)`, following `next_offset`; field changes require restarting that field. Read omitted requirements before changing scope or assessing completion. Routine analysis does not need the audit log or progress identity history. Agent-authored plans and compressed summaries are not additional user constraints; correct unsupported procedural requirements while retaining the original assignment and scientific checks.

## Waiting and blockers

When Jobs run, continue any independent authorized work. Follow `job_status` polling guidance; once independent work is exhausted, record the actual task Jobs and what to do when they finish in the same update, then end the turn:

```json
{"expected_revision":3,"action":"wait","wait":{"job_ids":["<returned job_id>"],"mode":"all"},"next_action":"Collect the completed Job, inspect the converged outputs and validation metrics, and decide whether the candidate supports the next verification calculation."}
```

Choose `all` or `any` according to which completions enable the next action. `next_action` is required for every wait and replaces the previous action atomically with the wait; write the concrete follow-up for these Jobs, including the evidence to inspect and the decision it enables. Monitor supplies execution facts; check the task, relevant Jobs and current instructions after waking. A terminal process still needs collection and scientific inspection. Do not reread unchanged status/logs or send unchanged progress on every wake.

An `unknown` Job may still be running. Monitor retries transient observation failures. A missing receipt or persistent loss of status can interrupt a wait once per incident for reconciliation. Check the original Job with `job_reconcile` before deciding how to continue. Preserve the original dispatch identity and avoid duplicate submissions.

For `scientific_dead_end` or partial `search_exhausted`, include `search_review` at the top level of `task_update`. Group retries by independent hypothesis in `attempts`. Each entry needs `hypothesis`, `finding` and an `evidence_ref` citing a fixed Result or Artifact listed in the block or stop basis evidence. Explain alternatives and their exclusions in `alternatives`. State remaining allowance or lack of a specified cap in `budget`. List authorized, feasible alternatives within budget in `viable_routes`. Replan if any remain. Use an empty array only when none remain. Do not spend the entire budget by default. Use evidenced `budget_exhausted` for an actual limit.

A missing result or uncertain method is work to do. Inspect available inputs and choose a bounded first experiment before declaring research blocked. Use `action=block` only when no independent authorized work can proceed. Provide `block_kind`, a concrete `reason` explaining that exhaustion, and `resume_when` describing what would unblock work. `execution_failure`, `budget_exhausted`, `scientific_dead_end` and `resource_unavailable` require `evidence_refs`. `missing_user_input` is only for indispensable information unavailable from existing sources, not optional preferences or unfinished analysis.

A failed candidate is local evidence. Classify it, preserve the result and append an independent item
while the assignment remains authorized. `scientific_dead_end` requires that the independent search
space or an explicit budget is exhausted. A single failed hypothesis, an invalid dependency chain or
an omitted committed plan item is not sufficient.

Failure of one candidate does not block the whole assignment. No-progress counts signal a need to reconsider the approach, not a fixed stopping threshold. A new user instruction that resolves a blocker uses `refine` with its actual `source_submission_ids`; `progress` alone does not reactivate a blocked task.

## User pause, resume and cancel

Persist the current actual user instruction before acknowledging it:

```json
{"expected_revision":3,"action":"apply_user_control","control":"pause","source_submission_ids":["<actual submission ID>"]}
```

- `pause` keeps existing Jobs. If the user also requests cancellation of particular Jobs, use `job_cancel` for them.
- `cancel` requires an explicit Job policy: `jobs=cancel` to stop running calculations or `jobs=keep` when the user wants them retained. Inspect the returned cancellation receipts.
- `resume` requires a new actual user instruction. Reading task state, an internal continuation or a Monitor event is not authorization. Resuming a partial task preserves the previous acceptance in history.

Cancelling Jobs or closing Nodes does not itself stop the task. Confirm the persisted task state and requested cancellations before claiming work stopped; describe pending/unknown cancellations honestly. After persisting a stop, only perform read-only verification, requested Job cancellation and the final acknowledgement. Cancellation needs no completion assessment and does not mean the study succeeded. Late events must not resume stopped work.

## Execution and delivery recovery

`execution_recovery` tracks failed agent execution separately from scientific blockers. Inspect its state and existing Job/delivery receipts before choosing the next action. Reconcile completed or uncertain external work; do not repeat it merely because a run or Memory update failed. Explain attention-required execution failures; a new instruction resolving the problem can use `refine`, or the user can explicitly resume through Monitor.

For final-response recovery, reuse saved completion evidence and receipts. Limit work to read-only checks and the final response; do not launch new calculations or resend external messages. If completion evidence is invalidated and the controller returns the task to active, reassess the affected criteria using [acceptance](acceptance.md).

## Progress and research association

The runtime observes published evidence and current-task Job milestones through the existing tools; a research note or Result need not be copied into task progress. Use `task_update action=progress` when changing the next action or explicitly recording adopted fixed Results/Artifacts or current-task Jobs. Task `next_action` is the single place for the immediate next action; Node `plan` describes the research strategy, while its selected assessment records current findings, unresolved issues and evidence. Preserve unresolved limitations when updating that assessment after interpreting results, changing direction, entering a wait or preparing delivery. Notes alone are not substantive scientific progress, and collection receipts cannot directly serve as task progress references. `progress` does not resume paused or blocked work. New requirements or resolved blockers use `refine` with actual new user submissions.

Use `action=set_research` with complete `entry_node_ids` and `focus_node_ids` arrays to set task navigation. Both arrays are replaced; an empty array clears that list. Use research-memory for problem decomposition and relations. Always use the current Task revision, which is separate from Node revision. See [acceptance](acceptance.md) for completion and partial delivery, and [target selection](execution-targets.md) for execution correction.
