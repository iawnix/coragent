# Host queries and session lifecycle

[English](CONTROL_PLANE.md) | [简体中文](CONTROL_PLANE.zh-CN.md)

Control-plane stages 0–4 cover shared query projections, safe idle hibernation,
selective startup recovery and durable Job-event admission. SessionWorker remains the sole session SQLite writer. Python remains
the workspace transaction owner. Host stores no second writable task database.

## Query contract

| Surface | Existing Worker | Hibernated session |
| --- | --- | --- |
| Monitor queries, including batch overview | Shared Monitor queries over Worker ports | Same queries over read-only SQLite and shared Python ports |
| `input/status` | Pi submission lookup | Same persisted submission and receipt projection |
| `session/read`, `session/attach`, `session/query(view)` | Current Pi view | Stored Pi view, active transcript and latest outcome |
| `session/query(messages)` | Active transcript pagination | Same compaction-head selection and pagination |
| `session/query(research)` | Session-scoped research query | Same query service with stored task scope |
| `session/query(usage)` | Durable `pi.usage` projection | Same usage projection; missing or corrupt ledgers are unavailable, never zero |
| Runtime, compaction, telemetry, plugins, system prompt and model inspection | Runtime inspection | May open a Worker; these surfaces still require runtime services |
| Input, resume and Monitor mutations | Execute command | Open Worker and execute command |

Read access never opens a Worker for the first five rows. It may await an opening
already requested by a command, or an in-progress hibernation. Workspace/session
identity checks apply on both paths. A read holds the existing Worker while its
request is in flight, without renewing execution idle time. Explicit subscribers
continue to pin online Workers under the existing subscription policy.

Offline `session/read` reports `online: false`, `hibernated: true` and no Worker
client descriptor. Health distinguishes runtime availability from persisted
task facts. See the [Monitor contract](../contracts/monitor/README.md) for precise
field semantics and storage errors.

A successful `session/create` or `session/resume` records the resulting session ID.
Replaying its request ID reads the session as it exists now, with the current Host
epoch. A duplicate replay can therefore return a hibernated session or
`session_not_found` after removal. It never repeats the original mutation.
Use `session/attach` for current event delivery.

The session browser gateway forwards reads and controls to one Host session.
The independent Research Web panel reads through `research-memory-provider/1`.

## Storage and caching

The reader supports the pinned Pi 1.4 schema 2 and root conversation ID 1. Indexed
strings use Pi's JSON encoding. Documents select the current non-retired
incarnation, latest base and subsequent deltas, applying Pi's own delta function.
Known document versions are checked; the reader neither migrates nor guesses.
All SQLite facts for one projection come from a short query-only transaction.
Python queries begin after that transaction closes; an overview is not a
cross-database atomic snapshot.

Only decoded documents are cached, up to 512 entries and 16 MiB of serialized
values. Keys include the commit sequence and a digest of the actual revisions,
so replacing a database or recycling its WAL cannot reuse old contents. A cache
hit still reads SQLite; no unmeasured zero-I/O latency promise is made. Transcripts
and tool results are not retained in this cache. Job and Research facts are read
through the Host's existing Python catalog bridge and are not cached by session
sequence or directory mtime.

## Durable work and hibernation

After the existing idle, subscriber, task-state and in-flight checks, Host reads
durable work and rechecks the Worker sequence before closing it. These conditions
retain the Worker:

| Durable fact | Responsibility retained |
| --- | --- |
| Live run, queued/placed input submission or nonterminal Pi Task | Pi execution and recovery |
| Pending user/steering input | Input consumption |
| `job_cancellations` or `cancellation_tasks` | Job cancellation completion, including historical cancelled tasks |
| `completing` without attention-required recovery, or with committed final delivery | Final reply verification or delivery retry |
| `active` without attention-required recovery | Task continuation |
| Waiting task with non-attention execution recovery | Input recovery before returning to the Job wait |
| Unsettled continuation reservation or matching user-recovery attempt (including `completing`) | Reconcile the finished input even when its recovery label requires attention |
| Satisfied Job wait or missing matching Job Manager ownership | Reconcile completed waits or retain the controller until wake ownership is established |
| Uncheckpointed SQLite WAL requiring writer recovery (`wal_recovery`) | Open the sole SessionWorker writer to recover after an unclean crash |
| Unexhausted initial retry or unresolved retryable initial failure | Initial recovery, even before its retry record was created |

Terminal, paused, blocked and attention-required labels alone never override
outstanding execution or cancellation. Ordinary Job waits can hibernate when the
owning outbox is responsible for waking them. Storage read failures retain the
Worker rather than treating missing facts as idle.

## Selective startup recovery

Host scans sessions owned by the active workspace catalog with bounded concurrency
(default 4, `CORAGENT_WORKER_RECOVERY_CONCURRENCY`). It reads the same durable-work
policy before opening a Worker. Idle history stays hibernated even when periodic
idle hibernation is disabled. Listing preserves the persisted model and the latest
active-message timestamp without loading transcript content into Host memory.

A waiting task with no session-local work also checks persisted, session/task-owned
Jobs and Job Manager bindings through the shared Python bridge. A satisfied `any`
or `all` wait requires a Worker to reconcile, including when its event has already
been acknowledged. An unsatisfied wait sleeps only when every Job has a matching
workspace, session, task and `next_run` binding. Missing ownership conservatively
keeps the controller; query failures remain explicit. Sessions with an uncheckpointed
SQLite WAL (`SQLITE_READONLY_RECOVERY`) are selected for writer recovery so crashed
Workers are not abandoned. No startup query claims or acknowledges an outbox event.

`monitor/health.recovery` reports `scanned`, `skipped`, `recovered` and per-session
failures. Missing/incompatible storage and broken recovery references are failures,
not idle sessions. Inspection does not migrate or create storage and does not retry
by blindly opening a Worker; restore the store and explicitly resume, or restart
Host to inspect again. Worker startup failures retain the existing retry policy.
Shutdown drains inspection and hibernation reads before closing shared bridges.

## Job-event admission

`next_run` delivery carries one immutable request ID, sorted event batch and
per-event delivery token from Job Manager claim through Pi admission and first
consumption. Before opening a hibernated Worker for `job_manager` delivery, Host
checks durable wake eligibility from the read model and defers wakes (`pending: true`)
without spawning a Worker when the task is `paused`, `blocked`, `attention_required`,
or an unsatisfied Job wait; deferred wakes back off exponentially in Job Manager.

A duplicate request reuses the original Pi submission. A concurrent batch is checked
again inside Task Controller policy, so an earlier unconsumed batch blocks a later
batch without creating a second model input.

Before the first model request, Worker admission re-assesses every event: paused
delivery throws `job_events_paused`, obsolete batches throw `job_event_superseded`,
and changed delivery tokens throw `job_event_identity_changed`. An unanswered
pre-consumption rejection leaves the outbox retryable: obsolete events return
`skipped: true`, paused or incomplete Job waits return `pending: true`, and a
reassessed batch whose token changed retries cleanly under a bounded retry attempt.
Only durable consumption evidence, or an explicit Worker-verified obsolete-event
skip, allows Job Manager to complete the outbox claim. `accepted` or `pending` alone
is never a delivery receipt, and event admission never acknowledges terminal Job
facts from the read model.

## Fleet listing and usage

`monitor/overview-batch` accepts optional `workspace_ids`, task `states`,
`include_usage`, `limit` and an opaque cursor. Every `workspace_id` is validated
against the canonical workspace identifier grammar; valid but unknown IDs in a
batch filter produce an empty match set, whereas single-workspace RPCs return
`workspace_not_found`. Results use stable `workspace_id/session_id` ordering and
never open a Worker for a read. Usage is projected from the durable `pi.usage`
document; `coragent agent list` exposes the same batch surface for scripts and
dashboards.

With a state filter, each page reports unreadable sessions in `read_failures`. Follow `next_cursor` even for pages containing only failures.

## Lightweight subscriptions and verification

Host clients may use `monitor/subscribe` for compact `monitor/change` hints.
`monitor/subscribe` returns `epoch` and per-workspace `workspace_cursors`
(`{ epoch, workspaces: { [workspace_id]: sequence } }`), and each
`monitor/change` hint carries that workspace's monotonic `{ epoch, sequence }`
cursor and identity fields so a client can detect per-workspace gaps and refresh
the authoritative overview. Subscription state is connection scoped and does not
keep a Worker alive.

The native recovery fixture records cold-read, warm-read, idle-poll, startup
latency, Worker count and process-tree RSS measurements under the test runner's
private evidence root. These measurements describe the fixture and do not claim
production capacity.

## Output collection diagnostics and orphan settlement

Every collector returns the same output facts and a stable `output_digest`
derived from declared paths, existence, sizes and file SHA-256 values. A
recollection with unchanged bytes therefore has the same identity; changed
bytes produce a new one. Missing outputs are reported as `missing`, a failed
transfer as `transport`, inaccessible paths as `permission`, and a declared
file that is actually a directory as `output_is_directory`. A transfer error
does not delete an existing controller copy; a confirmed remote absence does.

An operator can settle an intent that has no receipt only after the adapter's
last recovery attempt returns no remote receipt:

```text
coragent job settle-orphan --workspace-id reaction-a \
  --job-id job_123 --reason "dispatch owner was retired" --request-id op_456
```

For local recovery while the Host is offline, pass `--workspace-root /absolute/workspace`.
The previous `--workspace` spelling still selects the local directory.

The command records `dispatch_abandoned_by_operator`, the reason, request
identity and timestamp in the execution projection, retires the orphan monitor,
and returns the settled `failed` state idempotently on subsequent `job_status`
and `job_reconcile` calls. Intent, monitor binding, events and delivery history
remain available for audit. A receipt that already exists, or a remote receipt
recovered by the adapter, is rejected and must be handled through normal
status/reconcile.

All checks use the [isolated test runner](../tools/test/README.md). Local test
material stays private; production deployment and real Job settlement have their
own acceptance steps.
