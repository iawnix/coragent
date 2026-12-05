# TRI infrastructure operations

## Scope

This deployment guide uses installed TRI and system service commands. Job submission, resource translation, cancellation and recovery use [batch schedulers](../packs/batch-schedulers/batch-schedulers/SKILL.md).

[简体中文](TRI_OPERATIONS.zh-CN.md)

## Identify the installation

Locate `tri-server`, `tri-client` and `tri`, and record their version/build identity (`tri --version` and installation metadata). Read `tri-client --help` and `tri --help` for installed options. The server entrypoint starts the service; inspect its service definition to identify it.

Identify the service owner and system/user service scope, Unix socket/TCP endpoint, TLS/token configuration, database path and registered nodes. Keep authentication tokens and TLS keys in protected environment/key files (`0600`). In protocol v4, CLI commands always connect over the local `tri-server` Unix socket (`TRI_SOCKET`, defaulting to `$XDG_RUNTIME_DIR/tri/server.sock`, `/run/user/<uid>/tri/server.sock`, then `/run/tri/server.sock`) and authenticate via kernel peer credentials (`SO_PEERCRED`); TCP is reserved for compute-node RPCs.

## Deploy and maintain

[Service setup](#service-setup-and-maintenance) covers server/client installation, service units, shared paths, resource advertisement, acceptance, backups, upgrades and history retention. A single-host installation runs both server and client; multiple compute hosts register unique node names with the same queue server.

Use `tri node --json`, `tri node --check` and `tri-client --check` to inspect registration, capacity, quarantine state (`hold`), cgroups and resource enforcement. Inspect the identified server/client units and their journals. For connection failures, verify endpoint, socket permissions, TLS/node token configuration, service health and network connectivity. For protocol mismatch, compare server/CLI/client build identities (protocol v4). For an offline or quarantined node, inspect its client service, heartbeat connection and unresolved `unknown` tasks before changing advertised capacity or confirming stopped attempts via `tri admin confirm-stopped`.

## Verify maintenance

After a service or capacity change, check node registration, existing attempts and the bounded diagnostic Job in the setup reference. A login-host check does not establish compute-node software readiness; use the [per-node acceptance procedure](../packs/batch-schedulers/batch-schedulers/references/tri.md#verify-each-compute-node-and-backend) for that purpose.

Report affected services/nodes and verification results. Diagnose individual queued, failed, lost or cancelled Jobs through [TRI task diagnosis](../packs/batch-schedulers/batch-schedulers/references/tri-diagnosis.md), preserving their execution identities during maintenance.

## Service setup and maintenance

### Installation and topology

Use the selected TRI release or build its source with `cargo build --locked --release --bins`. Set `CARGO_HOME` and `CARGO_TARGET_DIR` to the installation/build area; use the repository's private test area for test builds. Install `tri-server`, `tri-client` and `tri` from the same build. Keep the old binaries and service configuration for rollback.

One server owns the queue database. Each participating compute host runs a client with a unique node name; a single-host installation runs both. Run CLI commands (`tri`) on the server host over its local Unix socket (using SSH from remote hosts). Multi-host jobs need matching input, output and executable paths, usually through a shared filesystem. Keep the SQLite database on the server's local disk.

### Explicit environment configuration

Set absolute paths before starting the server. `TRI_DATA_DIR` defaults to `./data`, and `TRI_DB` defaults to `TRI_DATA_DIR/tri.db`; explicit settings make service restarts independent of the launch directory.

| Process | Settings |
| --- | --- |
| Server | `TRI_SOCKET`, `TRI_SOCKET_MODE`, `TRI_SERVER_ADDR`, `TRI_DATA_DIR`, `TRI_DB`, `TRI_NODE_TOKEN` (or `TRI_NODE_TOKENS_FILE`; legacy `TRI_AUTH_TOKEN`), `TRI_TLS_CERT`, `TRI_TLS_KEY`, `TRI_ADMINS`, `TRI_USER_MAX_CPUS`, `TRI_USER_MAX_GPUS`, `TRI_RESERVE_AFTER_SECONDS` |
| Compute client | `TRI_SERVER_ADDR`, `TRI_NODE_TOKEN` (legacy `TRI_AUTH_TOKEN`), `TRI_TLS_SERVER_FINGERPRINT` or `TRI_TLS_CA`, `TRI_NODE`, `TRI_TASK_USER` (or `TRI_ALLOW_USERS`/`TRI_ALLOW_GROUP`/`TRI_CHECK_USER`), `TRI_NODE_ADDRESS`, `TRI_NODE_CPUS`, `TRI_NODE_MEMORY`, `TRI_NODE_GPUS`, `TRI_NODE_GPU_DEVICES`, `TRI_NODE_SCRATCH` |
| CLI | `TRI_SOCKET` (local server Unix socket only; authenticates via `SO_PEERCRED` and multi-user RBAC managed with `tri user`) |

Store server/client settings in separate environment files readable by the service owner (mode `0600`). Systemd `EnvironmentFile` values use literal absolute paths, not shell expansions. For multi-node clusters, configure per-node tokens (`TRI_NODE_TOKENS_FILE`) or a shared `TRI_NODE_TOKEN` and enable TLS (`TRI_TLS_CERT`/`TRI_TLS_KEY` on server, `TRI_TLS_SERVER_FINGERPRINT` or `TRI_TLS_CA` on clients); non-loopback `tri-server` refuses to start without node authentication, and root-owned `tri-client` refuses plaintext non-loopback TCP unless `TRI_ALLOW_INSECURE_TRANSPORT=1`. Bind a single-host deployment to loopback.

Advertise CPUs, memory and GPUs actually available to the queue, reserving resources for other applications. Set a writable node-local `TRI_NODE_SCRATCH`. GPU clients discover device paths; use `TRI_NODE_GPU_DEVICES` for nonstandard devices. Allocated tasks receive CPU sets, GPU visibility/device rules and, when requested, a cgroup memory limit.

### Service definitions

First identify existing units with `systemctl --user list-unit-files 'tri*'` and `systemctl list-unit-files 'tri*'`. Match the deployed service scope when inspecting or changing units. Task execution may use a system-managed execution account or a delegated user manager. Follow the installed TRI version and service configuration; the client service scope alone does not establish the task scope.

For a new user-service installation, this server template goes in the selected user's systemd unit directory. Replace `/ABS/TRI_BIN` with the installed binary directory and create the referenced environment file first:

```ini
[Unit]
Description=TRI queue server
[Service]
Type=simple
EnvironmentFile=%h/.config/tri/server.env
ExecStart=/ABS/TRI_BIN/tri-server
Restart=on-failure
RestartSec=2
UMask=0077
[Install]
WantedBy=default.target
```

Create a corresponding `tri-client.service` using `client.env` and `tri-client` in the two relevant lines (for multi-user or GPU enforcement, prefer a root-owned system `tri-client.service` with `TRI_TASK_USER` or `TRI_ALLOW_USERS`/`TRI_ALLOW_GROUP`). Each host gets its own client configuration. Start the server, then clients, after `systemctl --user daemon-reload`. For persistent user services, configure login linger for the service account as part of host provisioning. On compute hosts verify cgroup v2, systemd manager and resource enforcement with `tri-client --check` and `tri node --check`.

Read service logs using `journalctl --user -u "$TRI_UNIT" -n 100 --no-pager` for user units, or the corresponding system journal for system units. Use actual discovered unit names.

### Acceptance and resource changes

After `tri node --check` succeeds, choose an absolute shared diagnostic directory `TRI_CHECK_DIR` and a fresh, installation-scoped `TRI_CHECK_ID`. Create the directory, then submit:

```bash
tri sub --json --name ops-check --request-id "$TRI_CHECK_ID" \
  --chdir "$TRI_CHECK_DIR" --cpu 1 --mem 64M --timeout 30 \
  --output 'tri-%j.out' --error 'tri-%j.err' -- /bin/echo tri-ready
```

Use the returned task ID to inspect status and logs. Completion is `done`, exit code zero and `tri-ready` in the output. This exercises node dispatch and output visibility. To change advertised capacity, update the relevant client environment and restart that client during the chosen maintenance window; verify the reported totals and existing task attempts afterward. Requests larger than any node's available capacity remain waiting.

For development tests, set socket, server address, database, data, scratch, build/cache and evidence paths to an isolated test setup. In this repository all test files belong under `local_debug/`. Use a distinct endpoint and node identity, and stop/remove the test services after checking task units have exited.

### Upgrade, backup and CoRAgent integration

Record active tasks and attempts before an upgrade. Take a consistent SQLite backup using the SQLite backup API, or stop the server for an offline backup that preserves its SQLite sidecar state. Preserve configuration and binary versions. Coordinate server/client upgrades because every request checks protocol compatibility. After restart, check node registration, existing attempts and the diagnostic job. For rollback, check database compatibility with the previous binary; restoring a historical database requires reconciling tasks launched since that snapshot.

CoRAgent Job integration and per-node software acceptance are documented in [batch schedulers](../packs/batch-schedulers/batch-schedulers/references/tri.md).

### History retention

For requested history maintenance, select a retention window and collect the needed Job outputs/receipts first. `tri admin clean --json --older-than SECONDS` (administrator only) removes old terminal records; the default window is 30 days. Cleanup also removes idempotency receipts and execution history, so retrying a cleaned request can create a new task; unfinished cancellations and unresolved `unknown` attempts are never removed. Choose the retention window to cover outstanding workflow recovery and retry needs; use `--all` only for an explicitly selected complete terminal-history removal.

During cancellation or node disconnection, inspect `cancel_confirmed`, `recovery_pending` and `completion_reason`. Lease expiration retains reserved resources and isolates the node without proving that the calculation process stopped; do not treat the attempt as terminal before stoppage is confirmed, and run `tri admin confirm-stopped` as administrator when automatic recovery cannot finish.
