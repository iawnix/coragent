# Task diagnosis and recovery

## Inspect one identity

For a CoRAgent Job, obtain the TRI numeric task ID from its `scheduler_id` receipt field and run the commands on the `tri-server` host. For direct submissions, use the ID returned by `tri sub --json`. Read `tri show --json "$TRI_TASK_ID"` (plus `--history` / `--events` for attempt history and state transitions) for state, owner, node, attempt, lease, `recovery_pending`, exit code, error and log paths. Compare this with `tri node --json`, `tri ls --all` and the service logs for the same time window.

## Diagnose by observation

| Observation | Next checks and action |
| --- | --- |
| CLI cannot connect | Verify `TRI_SOCKET` (default `$XDG_RUNTIME_DIR/tri/server.sock`, `/run/user/<uid>/tri/server.sock`, or `/run/tri/server.sock`), socket permissions/group membership (`tri`), and `tri-server` health. In protocol v4, CLI commands only connect over the local server Unix socket (`SO_PEERCRED`) and do not fall back to TCP. |
| Protocol/Hello mismatch | Compare server, CLI and client build identities; deploy a compatible protocol v4 set, then repeat the query. |
| `wait` | Compare requested CPU, memory, GPU and node against online/unquarantined node capacity, user limits (`TRI_USER_MAX_CPUS`/`TRI_USER_MAX_GPUS`) and allocations. Inspect prerequisite IDs and completion. Correct the request or restore the required node as appropriate. |
| `blocked` | Inspect `--after` dependencies; a failed, cancelled or lost prerequisite blocks dependent work. Resolve the prerequisite and inspect the dependent record before scheduling replacement work. |
| `run`, little output | Inspect the assigned node, attempt, task unit and program activity. Check stdout/stderr paths and application buffering; a quiet log alone does not locate the fault. |
| `unknown` | Lease renewal stopped (`recovery_pending=true`), resources remain reserved and the node is quarantined (`tri node` shows `hold`). Check node connectivity, client heartbeat/TLS/token and the actual task unit. A matching heartbeat recovers the attempt; if unrecoverable, verify the old process stopped and run `tri admin confirm-stopped "$TRI_TASK_ID" --attempt "$ATTEMPT" --reason ...` (optionally `--retry` if `--max-attempts` permits). |
| `fail` | Read exit code, TRI error and stderr. Inspect task-unit logs for launch, permission, executable or cgroup/OOM failures (exit 78 indicates resource-guard enforcement failure), then inspect the application's own log. |
| `timed_out` | Compare runtime with the native timeout, inspect partial outputs and checkpoints, and choose a suitable continuation or time limit. |
| `lost` | Execution outcome was unavailable and an operator confirmed the old execution stopped (or a legacy lease-expiry record exists). Inspect attempt history (`tri show "$TRI_TASK_ID" --history --events`) and outputs before scheduling replacement work. |
| `done`, missing files | Compare `--chdir`, output paths, shared mounts and scratch copy-back. `tri log` opens the reported path on the CLI host; that host must be able to read it. |

## Resources and task units

On the assigned compute node, task units are named `tri-task-<id>-<attempt>`. Use the returned ID/attempt and the compute service account:

```bash
systemctl --user status "$TRI_TASK_UNIT" --no-pager
journalctl --user -u "$TRI_TASK_UNIT" -n 100 --no-pager
```

CPU allocations use `AllowedCPUs`; GPU allocations use visibility variables and device rules. `--mem` sets `MemoryMax` and disables swap for the task. A memory-limit failure calls for comparing peak memory with the request and node capacity. `--timeout` uses `RuntimeMaxSec`; distinguish this from an application returning a nonzero exit code.

The node client reconciles task units on start/reconnect and adopts an existing matching attempt. Lease expiry moves the task to `unknown` (`recovery_pending=true`) and quarantines the node without automatic retry; `--max-attempts` (default `1`) bounds explicit retries requested through `tri admin confirm-stopped --retry` after verifying the old execution stopped.

## Submission identity, cancellation and logs

Use an installation/workflow-scoped `--request-id` for a retriable submission and optionally `--external-id` for workflow lookup. The same identifier and task specification returns the existing task; changing the specification requires a new identity. To recover a known external identity:

```bash
tri show --json --external-id "$TRI_EXTERNAL_ID"
```

For CoRAgent-owned tasks, use `job_reconcile`, `job_cancel` and `job_collect` on the existing Job. For requested cancellation of a directly managed TRI task:

```bash
tri cancel --json "$TRI_TASK_ID"
tri show --json "$TRI_TASK_ID"
```

A cancellation record can appear before a running process exits: the client receives it on heartbeat. Inspect `cancel_confirmed`, `recovery_pending` and `completion_reason`; lease expiry retains reservations, quarantines the node and is not process-stop evidence. Confirm the node task unit has stopped and its allocation has been released. If the node is unreachable, report cancellation recorded and execution still unverified; once verified stopped, an administrator resolves it with `tri admin confirm-stopped`.

`tri log ID` reads stdout, `tri log --stderr ID` reads stderr, and `-f`/`--follow` follows output interactively (`tri log` does not accept `--json`). Without separate output options, both streams go to `tri-<id>.out` in the job directory. `%j` in output/error options expands to the task ID; relative paths resolve against `--chdir`.

## Scratch

Tasks receive a node-local `TRI_SCRATCH`; `--scratch-cwd` starts the command there. The original directory is `TRI_JOB_CWD`. Stage inputs and the runnable script where the node can read them, and copy final outputs/checkpoints back to the persistent job directory before task exit. Client cleanup is best effort, so inspect residual scratch only after locating the task attempt and its final outputs.

Queue database retention and service maintenance belong to [TRI operations](../../../../docs/TRI_OPERATIONS.md).
