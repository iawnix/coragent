# Installable extensions

[简体中文](EXTENSIONS.zh-CN.md)

CoRAgent is a research application on Pi Durable. Pi supplies the Harness, Registry,
model loop and durable execution. CoRAgent supplies research Tasks, evidence,
Artifacts, Jobs, trusted invocation context and resource ownership. Plugins supply
optional skills, integrations, scheduler adapters and environment recipes.
Core starts with no plugins installed.

Durable tools can call research, artifact, Job and Task operations through
`api.coragent.core` during execution, with the current workspace identity and
the same Core policy checks. See the [Core services API](PLUGIN_CORE_API.md).

## Install, distribute and select

```sh
./install.sh plugin pack /absolute/plugin --output /absolute/plugin.tar.gz
./install.sh plugin install /absolute/plugin.tar.gz --install-root /absolute/coragent
./install.sh plugin list --install-root /absolute/coragent
./install.sh plugin disable example --install-root /absolute/coragent
./install.sh plugin enable example --install-root /absolute/coragent
./install.sh plugin remove example --install-root /absolute/coragent
./install.sh plugin gc --dry-run --install-root /absolute/coragent
```

A directory containing only a standard `SKILL.md` and its resources can also be
installed; the installer creates a manifest in a temporary copy. Official source
packages live under `packs/`. Core distributions contain no bundled plugins; on an
installed Core, short names such as `chemical` resolve from official release archives
via `--release-url`, `--release-version`, `--expected-sha256`, or
`CORAGENT_PLUGIN_RELEASE_URL` (verified against `coragent-plugins-manifest.json`
SHA-256 digests), or you can pass an explicit local archive path.

`plugins/<name>.json` selects an immutable `plugins/.versions/<name>/<digest>/`.
Installing another revision atomically updates this selection. New sessions load
new selections; running Workers retain their snapshot. Disable/remove stops new
selection but retains old revisions for recovery. Unreferenced revisions can be
reclaimed explicitly with `install.sh plugin gc [--dry-run]`, which preserves all
revisions referenced by active/disabled selectors, persisted sessions, managed
resources, and workspace job adapter pins (failing closed on unreadable bindings).
Do not manually delete `.versions` while those references remain.
`CORAGENT_PLUGIN_DIRS` explicitly selects development sources; there is no implicit
source-tree fallback. Corrupt or unsatisfied optional plugins produce diagnostics.

## Manifest and namespaces

`plugin.json` follows the [Agent Plugins 1.0 schema](https://agent-plugins.org/schemas/1.0.0/plugin.schema.json).
CoRAgent declarations live only under `extensions.org.coragent`:

```json
{
  "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
  "name": "example",
  "version": "1.0.0",
  "extensions": {
    "org.coragent": {
      "api": 1,
      "skills": ["skills"],
      "requires": {},
      "tools": [{
        "name": "inspect",
        "description": "Inspect an external resource.",
        "parameters": {"type": "object", "properties": {}},
        "effect": "read",
        "command": ["{python}", "{plugin}/scripts/inspect.py"],
        "timeout_seconds": 60
      }]
    }
  }
}
```

Names use the portable schema's lowercase letters, digits, dots and hyphens, up to
64 characters. Default Skill discovery uses `skills/`; explicit `skills` overrides
it. Skill names are `<plugin>/<skill>`. Tool names include a normalized namespace
and identity hash, remain within 64 characters, and distinguish punctuation.
Execution catalog IDs begin with `<plugin>.`; environment bindings use
`PLATFORM/ENTRY:<plugin>.<recipe>`. `requires` maps dependency names to exact versions
or `*`; missing versions and cycles make dependent plugins unavailable.
`optional_requires` documents operation-specific dependencies without disabling the
whole plugin. The consumer resolves a versioned public command at invocation time;
chemical declares email as optional and requires the `email_v1` command for delivery.

`resources.json` uses `coragent-resources/1`; `files` contains SHA-256 hashes of every
file except the inventory itself, including `plugin.json` and `mcp.json`. Symlinks,
path traversal, changed and missing resources are rejected. Maintainers update it
with `python3 tools/update_resources.py`. Python performs canonical resolution;
Node consumes `coragent-capabilities/1` through the selected Host Python.
The old `coragent-plugin/1` manifest is rejected.

## Phone file formats

A plugin may request workspace file suffixes through `extensions.org.coragent.material_extensions`.
Use up to 64 distinct suffixes, each a dot and 1–16 lowercase ASCII letters or digits.
The Host only accepts suffixes approved for that plugin ID in the installed release.
Maintainers review changes to bundled manifests under `packs/` and regenerate the
approval list with `python3 tools/update_resources.py`. A third-party installation
cannot expand the list. See the [file access contract](../contracts/files/README.md).

Upgrade Core before installing a plugin with this field. Older plugins without
the field still load, but phone access to their additional formats requires a
plugin update. Disabling the plugin removes access on the next request.

## Configuration and process tools

Configuration lives under `[plugins.<name>.<section>]` and is projected to private
`generated/plugins/<name>/<filename>` files. `config_sections` declares each
validator, validator function and generated filename. Validators run in bounded
stdlib Python subprocesses. Credential references resolve only into private runtime
configuration. Different plugins may use identical section names.

A process Tool reads `coragent-plugin-tool-request/1` from stdin: `tool`, `arguments`,
plugin identity, and trusted `context` with workspace/session/operation/task identity,
`resource_root` and `config_dir`. It writes `coragent-plugin-tool-response/1`:
`{"ok":true,"result":...}` or `{"ok":false,"error":"..."}`, with the schema field.
`{python}` selects the Host interpreter; `{plugin}/...` selects verified resources.
`pass_environment` explicitly forwards named variables. `config_environment`, e.g.
`["smtp.password_env"]`, forwards the variable named in that private configuration
field; it does not expose credentials in a capability snapshot.

Tools use CoRAgent's existing envelope, effect policy, task gate, timeout,
cancellation and bounded output. Effects are `read` or `external_write`. External
writes never automatically replay; an uncertain result requires reconciliation.
Plugin code executes as the service user; verification is not an OS sandbox.

## Durable extensions and MCP

`durable: ["extension.mjs"]` declares an explicitly trusted Pi Durable adapter.
Its default factory receives immutable plugin identity, workspace/config/data roots
and `resource(relativePath)`, plus `host.pi` (hook, section and the supported Pi task types). It returns `{tools, hooks, sections, dispose}`. Tools
must declare their effect and are wrapped by CoRAgent before registration. Hooks and sections use Pi Durable's native interfaces; Core host admission hooks are
installed first, before plugin extensions, so plugins cannot preempt Core policy.
Pi Coding Agent ExtensionAPI modules are a different API and are not loaded.
Installing a plugin containing executable extensions is the explicit trust action.
Dispose releases connections and timers on Worker exit or failed registration.

A root `mcp.json` uses the [standard MCP schema](https://agent-plugins.org/schemas/1.0.0/mcp.schema.json).
Supported transports are `stdio` and `streamable-http`, via Pi's MCP client.
`${PLUGIN_ROOT}` and `${PLUGIN_DATA}` resolve to host-owned paths for stdio.
Tools default to `external_write`; `mcp_policy: {server: {tool: "read"}}` explicitly
marks a read. `mcp_config: {server: "section"}` binds HTTP headers to a declared
private TOML configuration section containing a `[headers]` table.
Connections close on registration failure and Worker shutdown. Calls have bounded
timeouts and support cancellation. Legacy SSE and arbitrary Pi CLI extensions are
not supported. HTTP headers stay in private configuration, never Skill text.

## Commands, execution adapters and managed resources

`commands`, `adapters` and `providers` are maps from capability name to
`{command: [...], timeout_seconds: 180, description: "..."}`. Commands run explicitly:

```sh
./install.sh plugin run --install-root /absolute/coragent batch-schedulers verify_nodes -- --help
```

A scheduler entry can use `adapter = "batch-schedulers.tri"`. Local handler argv
comes from the selected plugin. SSH still requires an explicit handler on the
submission host; installing a controller plugin never deploys scheduler services.
New Jobs require the selected adapter revision to remain enabled. Persisted Jobs
record `adapter` and `adapter_pin`, so recovery verifies and uses the original
revision after update, disable or removal. Existing explicit handler argv also works.

Managed resources use a separate lifecycle:

```sh
./install.sh resource plan pool --provider qrun.pool --spec /absolute/pool.json --install-root /absolute/coragent
./install.sh resource apply pool --provider qrun.pool --spec /absolute/pool.json --install-root /absolute/coragent
./install.sh resource inspect pool --install-root /absolute/coragent
./install.sh resource reconcile pool --install-root /absolute/coragent
./install.sh resource destroy pool --install-root /absolute/coragent
```

Provider stdin uses `coragent-resource-request/1`: action, spec, previous result,
cancel/purge flags and trusted owner/resource/operation/plugin context. The immutable
`creation_operation_id` survives later reconciliation attempts. stdout uses
`coragent-resource-response/1` with `ok` and an object `result`. `ready` and `removed`
report lifecycle outcomes. Plan must be side-effect free. The host records intent and plugin digest before apply/update/reconcile/destroy; lost responses retain `unknown`.
Use `install.sh resource update <id> --spec ...` to validate and apply in-place spec or provider-revision upgrades on a `ready` instance, and `apply` may recreate an instance after clean destruction.
It never blindly repeats creation or rebinds an existing instance to another provider.
Recovery and removal use the pinned revision even after plugin removal.

Installing packages never creates pools, environments or remote services.
Environment recipes retain the separate `compute attach/prepare/verify` workflow.
The generic uninstaller retires recorded resources before removing plugin code;
failed retirement retains ownership and the maintenance entrypoint. Retained workspace or resource history also retains plugin revision files. See [Qrun](QRUN.md)
for its provider specification. No Qrun-specific installation CLI remains.

## Session binding and recovery

A new session records its plugin IDs, versions, SHA-256 digests and immutable
revision paths in private `extensions.json` before opening Pi storage. It also
records the actual tool names, schemas, descriptions, effect/replay metadata and
extension section keys and plugin Skill digests in `extension-capabilities.json`. Worker recovery uses
these records, including an empty selection. Python capability consumers within
the Worker use the same selection. Backup both files with `session.sqlite`;
plugin revision directories must remain at their recorded paths.

Updating, disabling or removing a plugin changes **new sessions**. Existing
sessions retain the originally trusted revision after restart. Disabling a plugin
is not revocation of an existing session; stop/remove those sessions separately
if that is required. New Job submissions still require their adapter revision to
be currently enabled. Historical Jobs and owned resources retain pinned recovery.

Missing/corrupt records, changed code, missing revisions, and runtime tool or
section interface drift fail recovery of that session explicitly. Other sessions
remain usable. There is no migration from an old database lacking these records:
restore a matching backup or start a new session. A failed plugin at first startup
has no bound tools; adding those capabilities requires a new session.
Development directories modified in place cannot restore the old revision; use
installed immutable packages for persistent sessions. Unreferenced revisions
can be reclaimed explicitly via `install.sh plugin gc [--dry-run]`, which
retains every revision referenced by active/disabled selectors, session
`extensions.json` bindings, managed resource pins, and workspace job adapter
pins (failing closed if any session binding or resource registry is corrupt).
`migration.py backup` archives plugins and session bindings alongside
`session.sqlite`, and `migration.py rebind` rewrites moved session plugin roots
and capability binding digests. Active sessions also expose read-only plugin
bindings and sanitized diagnostics via `session/query` (`query="plugins"`).

Secrets and live connections are not serialized in the bindings. Private config
is read anew on startup and credentials can rotate as long as the registered
interface remains identical. Do not put secrets in tool descriptions or schemas.
For remote MCP, this verifies the exposed interface, not remote implementation
bytes or behavior: deploy/version-pin the server separately. Transport failure
or cancellation of an external write is an unknown outcome, never an automatic
retry. Reconcile with the service before explicitly retrying.

Source-only, independently packaged starters are in
[`examples/plugins`](../examples/plugins/README.md): Skill, process Tool/MCP and
Durable factory, scheduler adapter, and owned resource Provider.


### MCP availability and large results

Capability sidecar version 2 records MCP tool contracts separately from live health.
A service connection failure does not remove the same plugin's process/Durable tools,
hooks, sections or Skills, and does not make its dependants unavailable. Recovery
registers the recorded MCP tools without requiring a live connection. The first call
connects and checks the complete interface; a changed interface returns
`plugin_mcp_contract_changed` before dispatch. Offline calls return
`service_unavailable` with transient, not-executed status. Subsequent invocations may
reconnect; dispatched writes are never automatically replayed. Diagnostics are live.
A service that supplied no tools at first binding needs a new session to expose tools.

Capability sidecars require `coragent-session-capabilities/2`; older v1 sidecars
are rejected fail-closed rather than migrated implicitly. Missing or corrupt code
and local interface changes fail recovery. Credentials are read on reconnect and
never persisted in the interface contract.

All plugin tool kinds share managed Artifact overflow, including errors. See
[runtime policies](RUNTIME_POLICIES.md) for inline versus transport limits, paging
and immutable-revision validation reuse.
