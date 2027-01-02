---
name: research-workflow
description: Start or resume sustained research tasks, select execution targets, manage Job waits and user controls, and assess full or partial delivery.
---

# Research workflow

[Chinese version](SKILL.zh-CN.md)

Use this Skill before starting or resuming sustained research, changing its execution destination, waiting, applying user control, or proposing delivery. It owns task state and execution coordination; domain Skills own scientific methods and checks. Ordinary questions need no task.

## Start and resume

1. Check the latest `runtime_control` snapshot; earlier snapshots and their submission IDs are historical, not new authorization; use `task_read` to recover an existing task's complete requirements, state and next action. Do so before acting when `continuation_truncated` is true. Context records can be stale and never constitute new authorization.
2. Register a new assignment with `task_begin` only when no nonterminal task exists, with actual user submission IDs, objective and criteria covering every deliverable, and the first concrete `next_action`. Scientific hypotheses and plans belong to the relevant Node. Ordinary research omits execution fields and does not require a compute platform. When calculation is already intended, read [Execution target selection](references/execution-targets.md) and bind the requested destination. Preserve user requirements separately from hypotheses and optional diagnostics.
3. Continue the current task for follow-ups. New user requirements use `refine`; a misread execution instruction uses the correction procedure in the execution reference. Reading a task or writing progress does not resume paused or blocked work.
4. Read the task's research entries/focus and recover the relevant existing Nodes; search prior work when needed. Create a Node only for a new research objective that needs its own continuing investigation and judgment. A calculation step, parameter change or platform change does not require another Node. The first `research_create` supplies an initial binding when none exists; later creations require deliberate relations and entry/focus selection through `task_update action=set_research`. Use the [research-memory Skill](../research-memory/SKILL.md) for records and relations, then select the applicable domain Skill.

## Execute and record

Quick loop for ordinary managed calculations: `job_platforms` → `task_begin` (with execution binding) → `research_create` (or reuse existing Node via `research_search` / `research_read`) → prepare with `executors --output` and check the returned `summary` (no extra turn to read the full request JSON unless diagnosing an error) → `job_start` → `job_status` / `task_update action=wait` → `job_collect` → `artifact_read` → `research_result`. Lightweight deterministic arithmetic, unit conversion, or formatting over already-collected Artifacts may run locally and be stored via `artifact_create` instead of submitting a separate scheduler Job; scientific calculations and registered validators always use managed Jobs.

Use [Job and material workflow](references/jobs-and-artifacts.md) for full details on preparation, submission, collection and file placement. Before the first calculation on an unbound task, use `task_update action=bind_execution` as described by [Execution target selection](references/execution-targets.md). Control helpers use `CORAGENT_PYTHON`; scientific preparation uses `CORAGENT_JOB_CONFIG` and inherits the task target. Do not install scientific dependencies in the control environment.

Prepare files in the returned Node `work_dir` or `research/work`; place reports in `reports/`. Associate research Jobs with the intended `node_id`. Inspect original outputs and the domain's scientific checks before publishing conclusions. Use research-memory for question decomposition and conclusion records.

Record a scientific finding as a note or Result according to its purpose; do not duplicate it as a task progress narrative. When using `set_execution_plan`, declare `acceptance.mode="artifact_integrity"` on intermediate preparation/screening items so only milestone validation/conclusion gates require publishing a `Result`. The runtime tracks published evidence and Job milestones through the existing tools. Use `task_update progress` when changing the task's next action or explicitly recording adopted evidence; waits, blockers and user controls still require the corresponding task action. Plans, notes and new Nodes are not substantive scientific progress. Check receipts before retrying an uncertain submission. Continue independent work while Jobs run.

A failed calculation candidate does not end the research assignment. Classify the failure and update the
Node plan, then append an independent execution item with `set_execution_plan` when the assignment still
authorizes further work. Submitted and completed items are retained automatically during plan extension.
Do not declare `scientific_dead_end` after one failed hypothesis or while the plan has running,
collectible or ready work. Reserve it for an evidenced exhaustion of independent routes or an explicit
search budget.

For `scientific_dead_end` or partial `search_exhausted`, include `search_review` at the top level of `task_update`. Group retries by independent hypothesis in `attempts`. Each entry needs `hypothesis`, `finding` and an `evidence_ref` citing a fixed Result or Artifact listed in the block or stop basis evidence. Explain alternatives and their exclusions in `alternatives`. State remaining allowance or lack of a specified cap in `budget`. List authorized, feasible alternatives within budget in `viable_routes`. Replan if any remain. Use an empty array only when none remain. Do not spend the entire budget by default. Use evidenced `budget_exhausted` for an actual limit.

If preflight invalidates an unsubmitted item, preserve the diagnostic as a Result or Artifact. Revise with `set_execution_plan` and omit only the invalid drafts. Keep other pending items and update their dependencies. Include `execution_plan.withdrawal` with `reason` and `evidence_ref` for the omitted items. Use `items: []` with this evidence if no drafts remain. Submitted work stays on record. Never submit a duplicate or placeholder to clear a plan. Withdrawal alone does not establish search exhaustion.

## Wait, control and recover

Read [Task lifecycle](references/task-lifecycle.md) when waiting for Jobs, facing a blocker, applying a user pause/resume/cancel, or recovering a failed run. It distinguishes task control from Job control and execution recovery. Respect the returned polling interval; when no independent work remains, record the wait and the required concrete `next_action` in the same `task_update`, then end the turn for Monitor. That action must describe how to inspect and use the awaited results, replacing the previous step.

## Assess and deliver

Read [Task acceptance and delivery](references/acceptance.md) before proposing completion. Inspect each current criterion against fixed evidence; full and partial outcomes have different requirements. A report or a failed candidate cannot replace requested work. Use an applicable domain Skill to assemble the requested output. For authorized external message delivery, use an installed delivery Skill when available and preserve its receipt.

Use [Skill resources](references/skills.md) to locate installed capabilities. Parameters and preconditions come from the callable tool schemas.
