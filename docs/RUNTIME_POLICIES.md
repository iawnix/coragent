# Runtime policies

Capacity, wait deadlines and recovery are installation policies. Invalid values fail
explicitly. Set environment variables for foreground use; for managed services,
list them in `service.pass_environment`, set them in the systemd manager environment
(e.g. `systemctl --user set-environment NAME=value` for a user service), then
regenerate the service configuration and restart it. Millisecond values are limited by Node's
2147483647 ms timer range.

| Environment variable | Default | Meaning |
| --- | --- | --- |
| `CORAGENT_JOB_CONCURRENCY` | Available CPUs, default bounded to 4–32 | Concurrent observation requests; explicit values may exceed 32 |
| `CORAGENT_JOB_ENDPOINT_CONCURRENCY` | Global concurrency | Requests per durable execution endpoint |
| `CORAGENT_JOB_BATCH_SIZE` | 64 | Jobs per request, 1–256; overflow stays queued |
| `CORAGENT_JOB_INVENTORY_CONCURRENCY` | 4 | Workspace inventory, pending delivery lists and health writes |
| `CORAGENT_JOB_DELIVERY_CONCURRENCY` | 4 | Independent wake delivery capacity |
| `CORAGENT_JOB_POLL_INTERVAL_MS` | unset | Adaptive observation with 5000 ms inventory refresh. An explicit value fixes both intervals |
| `CORAGENT_JOB_SSH_CONTROL_DIR` | unset | Private directory for optional OpenSSH connection reuse |
| `CORAGENT_JOB_OBSERVATION_TIMEOUT_SECONDS` | 0 | Inherit platform command timeouts; positive values bound a batch |
| `CORAGENT_JOB_BACKOFF_MAX_MS` | 300000 | Error backoff ceiling, never shorter than poll interval |
| `CORAGENT_WORKER_RECOVERY_CONCURRENCY` | 4 | Session recovery capacity at Host startup |
| `CORAGENT_WORKER_IDLE_HIBERNATE_MS` | 120000 | Idle/terminal SessionWorker hibernation delay; 0 disables hibernation |
| `CORAGENT_MAX_ACTIVE_WORKERS` | 16 | Soft cap on live SessionWorkers; evicts idle LRU workers and applies `busy` backpressure to background wakes when full (0 disables) |
| `CORAGENT_WORKER_RESTART_MAX_ATTEMPTS` | 0 | Unlimited retry by default; positive values explicitly bound retries |
| `CORAGENT_WORKER_RESTART_MAX_DELAY_MS` | 60000 | Exponential delay from 250 ms; 60 stable seconds reset attempts |
| `CORAGENT_WORKER_REQUEST_TIMEOUT_MS` | 60000 | Host wait for Worker RPC |
| `CORAGENT_WORKER_STARTUP_TIMEOUT_MS` | 60000 | One Worker startup attempt |
| `CORAGENT_BRIDGE_IDLE_MS` | 120000 | Idle Python runtime bridge eviction delay; 0 disables eviction |
| `CORAGENT_MAX_CONCURRENT_MODEL_TURNS` | 4 | Host-wide concurrent model HTTP requests across sessions; 0 disables limit |
| `CORAGENT_PROVIDER_COOLDOWN_BASE_MS` | 5000 | Initial shared provider cooldown after transient rate-limit/overload errors |
| `CORAGENT_PROVIDER_COOLDOWN_MAX_MS` | 120000 | Maximum shared provider cooldown backoff |
| `CORAGENT_MCP_CONNECT_TIMEOUT_MS` | 15000 | MCP connection and tool discovery |
| `CORAGENT_MCP_CALL_TIMEOUT_MS` | 60000 | MCP tool call wait |
| `CORAGENT_MCP_RECONNECT_DELAY_MS` | 1000 | Delay after connection failure; 0 permits immediate reconnect |
| `CORAGENT_PLUGIN_RESOLVER_TIMEOUT_MS` | 30000 | Persistent Python resolver request deadline |
| `CORAGENT_PLUGIN_RESOLVER_IDLE_MS` | 30000 | Idle Python resolver eviction delay; 0 disables eviction |
| `CORAGENT_PLUGIN_VERIFY_TTL_MS` | 60000 | Maximum reuse age for verified immutable revisions; 0 forces rehash |
| `CORAGENT_PLUGIN_INLINE_MAX_BYTES` | 65536 | Inline plugin result threshold; minimum 4096 |
| `CORAGENT_PLUGIN_TRANSPORT_MAX_BYTES` | 67108864 | Process/MCP transport and serialized result ceiling |

Job observations rotate across workspaces and group by durable route, including
adapter/configuration identity. A batch occupies one request slot; the same Job
cannot overlap its own observation. Failures back off while other endpoints
advance. Qrun supports batch status; legacy adapters query each Job separately
within a batch. Actual throughput depends on adapter capability, latency and local
resources. These controls do not impose a compute Job quota.

### Background Job checks

The worker measures continuous running time from its first running observation.
State changes and worker restarts reset this timer. Manual queries run immediately.
The inventory detects local cancellation acknowledgements on its next refresh.

| Observed state | Local | SSH |
| --- | ---: | ---: |
| Created, submitted or cancellation pending | 2 s | 3 s |
| Queued or held | 5 s | 30 s |
| Running under 1 min | 5 s | 10 s |
| Running 1 to under 10 min | 5 s | 30 s |
| Running 10 to under 60 min | 10 s | 60 s |
| Running at least 60 min | 15 s | 120 s |

These are delays after a successful check. Completion detection may take one
interval plus transport and scheduling time. Set `CORAGENT_JOB_POLL_INTERVAL_MS=5000`
for a fixed five-second interval. Health reports include `adaptive_polling`.

By default OpenSSH follows the site's configuration. To opt in to connection reuse
for Job probes, commands and rsync, set `CORAGENT_JOB_SSH_CONTROL_DIR` to an existing
directory owned by the service user with mode 0700. Use a short absolute path
without symlinks. The service must be able to write to and traverse the directory.
For managed systemd units, use `/run/user/<uid>/coragent` for a user service
(replace `<uid>` with the numeric service UID) or `/run/coragent` for a system
service. Under `ProtectSystem=strict`, custom paths outside the writable roots
require a systemd drop-in granting `ReadWritePaths=` for that directory.

Enabling reuse sets `ControlMaster=auto` and `ControlPersist=180` for Job
connections. Sockets are separated by host alias,
SSH configuration path and OpenSSH connection identity. After changing credentials
or SSH policy, allow idle masters to expire before relying on the change.

The Host state directory's `job-manager-health.json` publishes effective `policy`
and `scheduling` metrics: running requests/Jobs, due queue, backoff count, oldest wait,
oldest observation age, latest latency and completed/error counts. Metrics update
on health publication. Completed counts include failed attempts.

With adaptive polling, `scheduling.oldest_observation_age_ms` can reach 120,000 ms
for a healthy long-running SSH Job. Each successful check updates
`last_successful_observation`. While Jobs are active, `last_successful_poll`
advances once all active Jobs have been checked successfully and observation
errors have cleared. The slowest Job therefore sets the pace for this timestamp.

Host idempotency receipts are retained for the installation lifetime, with no
256-record or 24-hour pruning. Pending/completed records and directory renames are
synced before acknowledgement. Unknown failures, crashes and failed persistence
after mutation retain uncertainty; retrying the key returns `request_uncertain`.
Reconcile actual state first. Only explicitly proven no-effect errors or explicitly
retryable results permit replay. Receipts already deleted by old releases cannot be
restored. Storage grows with usage; these identities are not disposable cache.

Host RPC carries `action_outcome` and `retry_safe` when the origin provides them. The
session browser gateway preserves those fields and returns HTTP 504 for an upstream
request timeout. A negative input-status lookup can precede a delayed admission.
Retry an unconfirmed draft with the original client message ID and text.

A wait timeout does not cancel execution. Agent CLI errors include the delegation
handle; inspect status using the same identity rather than minting a new key.
MCP write failures remain unknown and cannot auto-replay. Process tools declare
`timeout_seconds` (default 60, range 1–2147483); timeout/cancellation kills their
owned process group but cannot undo existing external effects.

Use the existing durable Job submit/status/collect/cancel lifecycle for computations
that must survive connections or processes. Increasing a normal MCP/process call's
wait does not turn it into a durable asynchronous Job. Worker recovery reopens the
existing session, does not create replacement tasks, and is not an explicit resume
of paused work. Removing the session or closing the Host stops recovery.
This change does not add a Colab adapter.

Plugin result limits serve different purposes: transport limits stop unbounded input,
while the inline threshold keeps large results out of model context. Oversized
normalized results are stored as private managed JSON Artifacts. The returned
`coragent-plugin-result-reference/1` includes an Artifact ID, SHA-256, size, bounded
preview and `artifact_read` arguments. Follow `next_offset` to read subsequent pages.
Stored JSON escapes non-ASCII characters, so byte paging can reconstruct it exactly.
This also covers oversized errors and nested Core call receipts. A failure to store a
result after executing a write never authorizes replay. Durable plugins are trusted
in-process code: the host bounds their returned value, not allocations inside them.

The resolver stays warm across bursts and exits after `CORAGENT_PLUGIN_RESOLVER_IDLE_MS`
of inactivity, respawning on demand. Every immutable-revision invocation
checks directory and file metadata (device, inode, mode, size, mtime and ctime),
rejects symlinks, and rehashes when metadata changes or the TTL expires. Development
sources always receive full verification. This avoids repeated Python startup and
file-content hashing; it does not eliminate directory traversal or sandbox plugins.

## Long-Task Concurrency and Context Controls

| Variable | Default | Meaning |
| --- | --- | --- |
| `CORAGENT_BRIDGE_WORKERS` | 8 | Bounded thread pool size (1–32) in the Python kernel bridge for parallel read commands and concurrent `job_start` dispatch |
| `CORAGENT_CONTEXT_INPUT_TOKENS` | unset | Optional explicit input-token cap (`>= 8192`) for Pi background compaction; recommended `65536–98304` for multi-stage workflows whose jobs outlive provider prompt-cache TTL |

Read-only tools (`read`, `grep`, `find`, `ls`, `task_read`, `research_read`, `research_search`, `job_status`, `job_logs`, `job_platforms`, `job_resources`, `artifact_read`) and `job_start` execute in `parallel` mode while workspace-mutating and task-control tools remain `sequential`. `job_status` accepts an optional bounded `wait_seconds` (0–30) for fast local jobs; longer computations should still use `task_update(wait)` so the supervised `job-manager` wakes the session on completion.
