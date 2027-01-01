# Installation and configuration

CoRAgent uses one operator-owned `config.toml` and an adjacent private
`credentials.json`. The new layout does not read the retired installation-root
`etc/` or `var/` directories and does not migrate or remove existing deployments.

## Layout

| Content | Default location |
| --- | --- |
| Releases, Pi and Host environments | `~/soft/coragent/` |
| Independent uninstall and maintenance code | `~/soft/coragent/libexec/maintenance/` |
| Configuration and credentials | `~/soft/coragent/config/` |
| Installation receipts, Host state, sessions, logs and caches | `~/soft/coragent/state/` |
| Research workspaces and Job files | `~/DATA/coragent/workspaces/` |

Configure `paths.software_root`, `paths.state_root` and `paths.workspace_root`.
The selected configuration file determines its configuration directory. These roots
must be dedicated directories; configuration and state may use the software root’s `config/` and `state/` children. Research workspaces remain separate. Configured data aliases are normalized;
workspace-internal path validation remains enforced. Installation ownership binds
the software root, configuration file and local state root. Relocation requires
explicit redeployment.

The software root contains an `installation.json` locator without credentials.
By default it also contains `config/`, `state/`, `generated/`, `jobs/` and `backups/`.
With an external `paths.state_root`, `generated/`, `jobs/` and `backups/` live
under that state root. Configuration follows the selected `--config` path.
Local state contains `installation/`, `host/`, `pi/sessions/`, `logs/` and `cache/`.
`generated/` and `pi/agent/models.json` are generated component inputs, never a
second operator-owned configuration source.
The flow is one way: validate the installation candidate, save `config.toml` and
`credentials.json`, then derive component inputs. Generated files are never read
back to infer user settings.

See [installation layout](APP_LAYOUT.md) for directory responsibilities, migration
of the old maintenance location and runtime environment paths.

## Configuration

Use [config.example.toml](../config/config.example.toml) and
[credentials.example.json](../config/credentials.example.json), adjusting absolute
paths to the service account. Keep configuration directories private (0700) and
credentials at 0600.

Sections cover paths, service and Web settings, models, execution targets,
plugin configuration namespaces and remote terminal profiles. Merge the
`[execution]` table from `config/job.execution.example.toml` directly; do not nest
an additional `execution` table. `models.providers` uses native Pi provider definitions.

Execution, email and online name lookup are optional. An installation without
those settings can create workspaces, maintain research records and run research
tasks. It does not create a Qrun pool or enable PubChem/OPSIN. Bind a platform and
scheduler entry when a task first needs calculation; ordinary shell commands stay
local. Structure input and local graph checks do not require an online resolver.

Startup checks the core configuration and records optional component errors in
`generated/configuration-status.json`. A malformed optional configuration is
reported as unavailable for that operation; it is not silently replaced by a
different service. Ordinary startup does not probe SMTP, SSH or HTTP services.
Installation validates configured components before activation, while each
operation checks the external resources it needs.

Credentials have `models` and `secrets` objects. `models` contains native Pi
provider credentials, including refreshed OAuth credentials. `secrets` contains
named strings; reference them as `credential:NAME` in configuration fields.
For SMTP, set `plugins.email.smtp.password = "credential:smtp_password"`, or use
an explicit external `password_file`/`password_env`. External credential files are
not removed during uninstall. Pi updates its credential section under the canonical
file lock while preserving other sections; startup never copies stale auth back.
In a model's `thinkingLevelMap`, use `false` for an unsupported thinking level;
generated Pi configuration restores its native `null` value.

Email process tools forward only `CORAGENT_SMTP_PASSWORD`. To use `password_env`,
choose this name and list it explicitly in `service.pass_environment`; supply its
value through the service manager. Installation never captures that value.
Alternatively use a credential reference or an absolute private `password_file`.

## Install and update

```sh
./install.sh --config /absolute/path/config.toml --dry-run
./install.sh --source local --config /absolute/path/config.toml
```

The default source is GitHub. `--source local` uses a local checkout;
`--source package` consumes a complete release package. Add
`--non-interactive --yes` for unattended installation. Preview neither installs
nor starts services and does not print credentials.

The installer prepares CoRAgent's own Python/Pi runtime and generated services,
and checks configured execution bindings. By default it installs **core only**
(`skills/core/` without plugins). Pass `--plugin chemical` (or a local pack
directory / `.tar.gz` archive) to install an optional Plugin under
`<install_root>/plugins/`, or manage packs after installation with:

```sh
./install.sh plugin install chemical --install-root /absolute/coragent
./install.sh plugin list --install-root /absolute/coragent
./install.sh plugin remove chemical --install-root /absolute/coragent
```

CoRAgent Core, Plugins, Qrun queues, and compute-node software environments
have independent lifecycles. Pass `--core-only` to `./install.sh` to install or
upgrade CoRAgent Core without provisioning compute environments. External resources
always have a separate lifecycle:

```sh
./install.sh plugin install /absolute/qrun.tar.gz --install-root /absolute/coragent
./install.sh resource apply pool --provider qrun.pool --spec /absolute/pool.json --install-root /absolute/coragent
./install.sh resource list --install-root /absolute/coragent
./install.sh compute attach ./com30.toml --install-root /absolute/coragent --verify
./install.sh compute list --install-root /absolute/coragent
./install.sh compute detach com30 --install-root /absolute/coragent
./install.sh compute prepare --install-root /absolute/coragent --plugin chemical --job-profile local/main:chemical.structure
./install.sh compute verify --install-root /absolute/coragent
./install.sh plugin run --install-root /absolute/coragent batch-schedulers verify_nodes -- --config /absolute/path/config.toml --platform cluster --nodes '["node1"]' --directory /absolute/verify-dir
```

Compute environments do **not** have to be configured when CoRAgent Core is
installed. You can start with `--core-only` and attach, update (`--replace`),
or detach individual platform TOML files under `<config_dir>/execution.d/` at
any time via `install.sh compute attach|detach|list`. Changes are validated and
merged into `generated/job.toml` atomically, and running CoRAgent processes hot-
reload the updated compute targets on the next job preparation or submission
without restarting Core.

Prepare scientific environments
separately and bind their paths in `execution.platforms.<platform>.bindings`
(or an entry override). The core installer does not provision scientific environments.
Execution target selection uses `PLATFORM/ENTRY`; see [execution platforms](EXECUTION_PLATFORMS.md). See
[Scientific operations](SCIENTIFIC_CAPABILITIES_OPERATIONS.md) for environment preparation.

There is no implicit import from `~/.pi/agent`. Import model and execution settings
explicitly with `--agent-config-dir` and `--job-config`. Configure optional services
under `[plugins.<id>.<section>]`. Legacy `--pack`, email flags,
`--name-resolver-config`, and top-level notification/resolver sections are rejected.

Online name lookup belongs to `[plugins.chemical.name_resolver]`; its local
projection is `generated/plugins/chemical/name-resolver.toml`. Remote bindings
must reference a path readable on the compute node. Installing a plugin does not
provision compute environments or start remote services.

Restart the Host after changing model or notification configuration. Rerun the
installer to apply service settings such as service scope or Web listen addresses.
Python backend connections are checked before model requests and automatic task
continuations. A closed connection gets at most two replacement attempts per
session worker, with a read-only workspace check and no replay of failed requests.
If recovery fails, the independent Pi task store records `runtime_transport` with
`attention_required`; normal assistant replies do not clear this condition.
Inspect original Job/transaction receipts for uncertain operations, repair the
runtime, and explicitly resume the task. Repeated failures exhaust the worker's
replacement budget; replacing that worker (for example by restarting the Host)
resets it. Compute subprocesses use isolated stdin, never the backend's JSONL
instruction stream.
Updates use the same configuration and a local maintenance record. Failures before
activation restore the prior release and configuration; failures after activation
retain the new state and require rerunning the installer for forward repair.
The updated installer writes maintenance tools to `libexec/maintenance/` and
removes `runtimes/maintenance/` after completing the bundle and updating the
uninstall entrypoint. Updating only these tools does not upgrade the application
release selected by `current`.

```sh
python3 /absolute/coragent/current/agent/packaging/coragent_packaging/installer/app_layout_doctor.py \
  --config /absolute/path/config.toml --json
```

Replace `/absolute/coragent` with the software root. From a source checkout,
use `packaging/coragent_packaging/installer/app_layout_doctor.py` relative to that checkout.

## Preview cleanup after an update

From a source checkout, review the installation cleanup plan before deleting anything.

```sh
PYTHONPATH=backend/src python3 -m research_agent.bootstrap.migration --install-root /absolute/coragent gc --keep-releases 2 --dry-run
./install.sh plugin gc --install-root /absolute/coragent --dry-run
```

The first command counts the active release toward the limit and fills the remaining slots with the newest release directories by modification time. Each retained release protects its Pi runtime and Python kernel overlay. Multiple releases can share one overlay. Check `release_kernels` for the mapping. A non-null `kernel_gc_skipped` explains why all overlays were preserved, for example when a retained release lacks verifiable metadata. Release and Pi cleanup may still proceed.

Plugin versions have their own [reference checks](EXTENSIONS.md). Review the two plans independently. Removing `--dry-run` applies only that command's cleanup.

## Cluster boundary

TRI is independently deployed cluster infrastructure. CoRAgent submits, queries
and cancels Jobs through its external handler; it does not manage TRI servers,
clients, node registration, cluster authentication or queue databases.

Install shared software once on its writable host and validate it separately on
each compute node. Keep caches and scratch node-local. An online TRI node does
not imply that every scientific backend is available. See
[EXTERNAL_JOBS.md](EXTERNAL_JOBS.md) for the current submission interface.

Job records remain under each workspace's `runs/jobs/<job-id>/`. External targets
can use `file_mode="shared"` to execute there directly; staging remains the default.
See [external Jobs](EXTERNAL_JOBS.md) for storage checks and configuration.

Qrun pools are explicitly managed by the plugin Provider. Core installation never
creates queues or rewrites handlers. See [Qrun operations](QRUN.md) for resource
specifications, returned handler argv, reconciliation and retirement.

## Uninstall

```sh
./uninstall.sh --config /absolute/path/config.toml
```

Default uninstall removes application releases and matching services while
preserving configuration, sessions and research workspaces. `--purge-config`
removes the selected configuration, credentials and generated inputs;
`--purge-workspaces` explicitly removes workspaces, sessions and local managed Job files;
`--purge-runtime` only removes CoRAgent-owned runtime environments with matching
ownership records. Scientific environments and TRI remain independently managed.
Owned local and SSH Qrun services are removed, retaining queue history and
calculation directories by default. Unfinished Jobs block removal unless
`--cancel-resource-jobs` is supplied. `--purge-resource-state` deletes queue history;
`--purge-all` includes history cleanup but does not imply Job cancellation.
Configuration cleanup does not recursively delete unrelated files in its parent.
The installation-root `uninstall.sh` loads independent code from
`libexec/maintenance/`, so removing the source checkout does not prevent uninstall.
Without `--install-root`, `--config` or `CORAGENT_CONFIG`, the maintenance tools
infer the installation root from their own location. Explicit arguments and
configuration take precedence. Default uninstall retains these tools;
`--purge-config` also removes the maintenance bundle and uninstall entrypoint,
including any old `runtimes/maintenance/` bundle.

Backups are retained unless `--purge-backups` or `--purge-all` is selected. `--remove-root` also requires backup and Qrun state purge flags when those retained data exist inside the root. Ordinary uninstall preserves nested configuration, Job data and queue history.

## Local verification

Keep every test installation, dependency environment, cache, temporary file and
artifact under repository `local_debug/`. Use deterministic local models and fake
credentials, stop and remove test services, and never publish the private test root
in Git, packages, external caches or attachments.
