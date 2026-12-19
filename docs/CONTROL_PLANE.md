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
| `completing` without attention-required recovery | Final reply verification or delivery retry |
| `active` without attention-required recovery | Task continuation |
| Waiting task with non-attention execution recovery | Input recovery before returning to the Job wait |
| Unexhausted initial retry or unresolved retryable initial failure | Initial recovery, even before its retry record was created |

Terminal, paused, blocked and attention-required labels alone never override
outstanding execution or cancellation. Ordinary Job waits can hibernate when the
owning outbox is responsible for waking them. Storage read failures retain the
Worker rather than treating missing facts as idle.

## Job-event admission

`next_run` delivery carries one immutable request ID, sorted event batch and
per-event delivery token from Job Manager claim through Pi admission and first
consumption. A duplicate request reuses the original Pi submission. A concurrent
batch is checked again inside Task Controller policy, so an earlier unconsumed
batch blocks a later batch without creating a second model input.

Before the first model request, Worker admission re-assesses every event and
compares its tokens with the admission evidence. A changed or superseded event
leaves the submission unanswered and the outbox retryable. Pause, cancellation,
task replacement and an incomplete Job wait produce the same pending result.
Only durable consumption evidence, or an explicit obsolete-event skip, allows
Job Manager to complete the outbox claim. `accepted` or `pending` alone is never
a delivery receipt. Retried consumption can clear stale Task event pointers
without replaying a consumed model request.

The tests cover duplicate and concurrent batches, token changes, pause during
assessment, interrupted consumption, successor recovery, partial batches and
uncertain Host responses. Event admission does not acknowledge terminal Job
facts from the read model.

## Subsequent delivery gates

Fleet filters, CLI list, usage and lightweight subscriptions follow the event
admission gate. Resource budgets must distinguish cold reads, warm reads, idle
polling and the permanent Job Manager process.

Orphan settlement and directory-output collection are separate fixes. Settlement
must establish remote fencing or an explicit audited operator basis, preserve
ownership/outbox history, and define idempotent subsequent status/reconcile.
Output diagnostics must agree across shared, local and SSH collection, with an
explicit policy for recollecting existing results.

An operator can settle an intent that has no receipt only after the adapter's
last recovery attempt returns no remote receipt:

```text
coragent job settle-orphan --workspace /absolute/workspace \
  --job-id job_123 --reason "dispatch owner was retired" --request-id op_456
```

The command records `dispatch_abandoned_by_operator`, the reason, request
identity and timestamp in the execution projection. Intent, monitor binding,
events and delivery history remain available for audit. A receipt that already
exists, or a remote receipt recovered by the adapter, is rejected and must be
handled through normal status/reconcile.

All checks use the [isolated test runner](../tools/test/README.md). Local test
material stays private; production deployment and real Job settlement have their
own acceptance steps.
