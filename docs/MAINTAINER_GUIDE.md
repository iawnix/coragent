# Maintainer Guide

CoRAgent uses native Pi Harness. Host owns workspace routing and authentication; the SessionWorker owns durable input and task progression; Python Research Memory stores original requirements, problem Nodes, immutable Results and relations. `runtime-bridge` only transports commands; CoRAgent Web consumes the same read-only queries. See [architecture](ARCHITECTURE.md) for the current ownership boundaries.

## Development Setup

Install the pinned Pi source and the separate test environment with
`python3 tools/test/runner.py prepare`. It uses `tools/test/environment.lock.txt`
under `<repo>/local_debug`. `CORAGENT_TEST_ENV_ROOT` can select a
subdirectory of that private root; local runs reject paths outside it.
The root `environment.lock.txt` belongs to the minimal Host and does not include
scientific or pytest dependencies. Run the fast test suite before changing package layout:

```bash
python3 tools/test/runner.py fast -- -q
npm run lint:public
```

The full suite uses `python3 tools/test/runner.py source -- -q`. Use
`python3 tools/test/runner.py list` to inspect all lanes. The native lane
exercises the Harness Host, native Pi client, session-history isolation, Job Manager
delivery, CoRAgent Link, and the pinned Pi extension/provider boundaries. Use the pinned dependencies prepared in the private test root:

```bash
python3 tools/test/runner.py prepare
python3 tools/test/runner.py check --changed
python3 tools/test/runner.py native-pi
python3 tools/test/runner.py verify
```

The runner creates immutable source snapshots, isolated workspaces and process ledgers under `local_debug/`. It disables outbound networking for deterministic tests, preserves failure evidence locally, and terminates all owned services. Do not upload these files, logs or credentials. Runner-managed subdirectories (`deps/`, `cache/`, `runs/`, etc.) are owned exclusively by `tools/test/runner.py` (clean with `gc --dry-run` / `gc --apply`); place one-off manual scratch workspaces under `local_debug/scratch/<YYYYMMDD>-<topic>/` and remove them when done; keep long-lived local environments under `local_debug/keep/`. `replay --run <id> --failed` repeats the recorded bytes and dependencies.

The Native Pi Harness path (currently pinned to Pi 1.4) does not require tmux and is the only supported
runtime; the retired Pi 1.1 loader and legacy `.jsonl` session compatibility guard have been removed. Backend selection is not configurable. Do not
substitute an unpinned or modified Pi checkout to make the lane pass. The manifest currently marks `remote-smoke`, `live-eval` and `live-recovery`
as unavailable: remote smoke has no executable scenario, and the live scenarios
use retired contracts. Configuration alone does not enable them. A future real-model
or remote acceptance run needs a current scenario and explicit external-test authorization.

The authoritative lane and path definition is `tools/test/manifest.toml`,
dispatched by `tools/test/runner.py`. Python tests are grouped under
`tests/unit/`, `tests/contract/`, and `tests/integration/`; Node tests live under
`tests/node/`; shared fixtures are under `tests/support/`. External probes and
live scenarios belong to `tools/test/probes/` and `tests/scenarios/` and
must not be added to the default Python suite.

## Research Memory and Execution Boundaries

`workspace_manifest.json` uses `research_workspace/3`; Nodes use `research-node/2` and Tasks use `coragent-user-task/6`. Deploy the runtime, contracts and Skills together. Earlier Node/Task formats have no compatibility readers or field aliases. `research_agent.research` is the sole namespace, without a legacy state or global-progress protocol. Original messages, Node content revisions and runtime facts retain distinct origins. Stable Node directories preserve repeated attempts; immutable Results pin their basis.

Agent tools are research_read / research_search / research_create / research_update / research_result. Creation needs goal; a note needs node_id and note; publication needs node_id and conclusion. Recover and reuse the relevant question before creating another Node. Hypotheses and scientific methods belong to its plan, process decisions to notes, and reusable conclusions to Results; do not require duplicate recording in task progress. Task retains objective, criteria, next action, execution plan and control without a second scientific plan. The trusted adapter supplies identities, read basis, revisions and transactions. Background Jobs do not change Node content revision. Relations are stored once with generated reverse queries. Actual uses requires proven inputs; search is not evidence adoption.

Publishing with `as_assessment=true` saves the Result and selected Node assessment atomically; stale reads save neither. Ordinary publication and `supersedes` do not automatically select the latest result. Brief includes scoped recent notes and counts as a derived reading view; its summaries do not create Results or select assessments.

Job Manager owns execution receipts; Artifact Store owns bytes and provenance. Job Manager next_run delivery depends on event and delivery identity, never Memory sequence or checkpoint. Email receipts own deduplication; Memory failure cannot trigger resending. Old workspaces are rejected without migration or mixed writes.

## Repair research views

Inspect the workspace, rebuild derived views when the diagnostic identifies a projection problem, then inspect again:

```bash
"$CORAGENT_PYTHON" apps/cli/workspace.py doctor --root /absolute/workspace
"$CORAGENT_PYTHON" apps/cli/workspace.py rebuild --root /absolute/workspace
"$CORAGENT_PYTHON" apps/cli/workspace.py doctor --root /absolute/workspace
```

Rebuild uses immutable records and results to restore Node/map indexes, search and readable views. It does not invent scientific results, change execution/email receipts or migrate old workspace formats. Missing or inconsistent originals require repairing the actual source. Use public tools for research changes; the CLI has no expected-version / observed-sequence global-progress arguments.

## Deterministic Tool Contracts

Scientific command builders and parsers live in
`packs/chemical/<skill>/scripts/`, with shared helpers in
`packs/chemical/_shared/`. `packs/chemical/` is an optional, self-contained Plugin
selectable via `--core-only` or `--pack` in the installer. Core packages
(`backend/src/research_agent/`, `skills/core/`, `apps/`) must remain domain-neutral
without hardcoded domain config sections, quantum-chemistry thread/GPU assumptions,
or domain environment injection; `tools/lint_architecture.py` (`npm run lint:architecture`)
enforces this boundary statically.

Generic local and remote execution lives
in `backend/src/research_agent/jobs/` (with unified log reading in
`backend/src/research_agent/jobs/log_reader.py`); `backend/src/research_agent/application/` records Job facts and registers
collected materials in Artifact Store. Public command fields are declared in
`contracts/commands/`; generated Python and Node catalogs are checked at build time.
Compute platform definitions support zero-restart hot reload via `execution.d` drop-ins
and standalone `coragent compute` (`attach`/`detach`/`list`/`verify`) and `qrun`
(`sub`/`wait`, GPU probing, CPU pinning) CLIs. Scheduler adapters—including TriQueue v4
(`tri node --json` per-node resource reporting), Slurm, and PBS—are maintained under
`packs/batch-schedulers/batch-schedulers/`. Every Artifact needs
a content digest and a verified location. Preserve earlier evidence when
recording scheduler state, Job identity, commands, and collection results.

## Scientific Analysis Maintenance

Independent analyses run Skill scripts through generic Jobs. Registered
validators and acceptance profiles are declared in `packs/chemical/execution.json`;
`backend/src/research_agent/application/validators.py` verifies and stages the
declared validator and inputs. Python owns execution catalog validation independently of Pi Skill discovery. Pi loads product and domain Skills from `package.json.pi.skills`; `tools/update_resources.py` generates resource digests. New scientific algorithms require
bounded inputs, explicit applicability, counterexamples, replayable candidates
and a version change when deterministic output semantics change. Keep domain
schemas out of the always-loaded tools. Do not add scientific successor routing.

Job state and recovery belong to Job Manager. Preserve the
workspace transaction boundary around dispatch intentions, execution observations,
and collected evidence; keep inspection, collection and cancellation available.
Test the Native Harness client and Pi resource and scientific execution contracts,
Job Manager retry/acknowledgement behavior, wheel
installation, Memory Node/Result Web queries and retrieval, and source-tampering rejection.
Use the stable operations guide and focused test suites as the current evidence;
superseded plans and one-off reports remain in Git history. Unimplemented proposals
are labeled and indexed separately from current operating instructions.

Maintain English `SKILL.md` and Chinese translations together: English is the discovery entrypoint. See [Skills and the execution catalog](EXTENSIONS.md).

## Documentation Ownership

- [ARCHITECTURE.md](ARCHITECTURE.md) — runtime and scientific boundaries.
- [SOURCE_LAYOUT.md](SOURCE_LAYOUT.md) — source ownership, dependency rules, and release layout.
- [INSTALLATION.md](INSTALLATION.md) — installer, services, upgrades, and recovery.
- [TERMINAL.md](TERMINAL.md) — Native Pi TUI, Host, Phone, and Monitor usage.
- [EXECUTION_PLATFORMS.md](EXECUTION_PLATFORMS.md), [QRUN.md](QRUN.md), [TRI_OPERATIONS.md](TRI_OPERATIONS.md) — compute platforms, `execution.d`, Qrun, and TRI operations.
- [EXTENSIONS.md](EXTENSIONS.md) — Skill discovery, prompt assembly, and Plugin execution declarations.
- [PI_1_4_MIGRATION.zh-CN.md](PI_1_4_MIGRATION.zh-CN.md), [PI_RUNTIME_PATCHES.md](PI_RUNTIME_PATCHES.md) — pinned Pi 1.4 runtime integration, patches, and rollback boundaries.
- `skills/core/` and `packs/chemical/` — user-facing core procedures, scientific methods, and references.
- `contracts/coragent-web/` — optional browser transport schemas for Memory context, Nodes, Results and records.

CoRHub documentation and mobile release tooling are maintained in the
independent `corhub` repository. CoRAgent owns the small authenticated Host bridge
and optional browser gateway; it must not add a second Pi renderer, Phone
broker, or alternate session owner.

## Contract Change Matrix

| Change | Required updates |
| --- | --- |
| CoRAgent Host protocol or service | `apps/agent/`, launcher tests, CoRHub client, architecture docs |
| Pinned Pi source or patches | `packaging/coragent_packaging/pi/`, `apps/agent/runtime/source.mjs`, `PI_RUNTIME_PATCHES.md`, `PI_1_4_MIGRATION.zh-CN.md`, `native-pi` suite |
| Workspace schema | Research Memory runtime contract, bootstrap, validation tests, workspace references |
| Compute platforms / schedulers / `execution.d` / Qrun | `packs/batch-schedulers/batch-schedulers/`, `backend/src/research_agent/jobs/`, `EXECUTION_PLATFORMS*.md`, `QRUN*.md`, `TRI_OPERATIONS*.md` |
| Plugin and Core boundary | `packs/<name>/`, `tools/update_resources.py`, `tools/lint_architecture.py`, `EXTENSIONS*.md` |
| Scientific software | Skill scripts/parsers, environment configuration, focused Skill references, tests |
| Scientific analysis | script, validator/profile manifest when applicable, input and output validation, scientific counterexamples, execution and Skill resource digests |
| Job execution and recovery | dispatch and receipt transactions, native tools, restart and reconciliation tests |
| Package inventory | `package.json`, `packaging/coragent_packaging/manifests/package_inventory.py`, package layout tests |
| Installer/service path | `packaging/coragent_packaging/installer/`, uninstall logic, installation docs |

## Release Procedure

The repository uses a dual-branch `main` + `dev` workflow:

- `main`: stable release branch updated only from validated `dev` merges or urgent hotfixes; stable releases are tagged `vX.Y.Z` on `main`.
- `dev`: active development and integration branch for new features, refactoring, and prereleases (`vX.Y.Z-rc.N`).
- `.github/workflows/ci.yml` runs all 8 deterministic test suites on pushes to `main` and `dev` and on all pull requests.
- `.github/workflows/release.yml` runs automatically on pushes of `v*` tags: it verifies that the tag matches `package.json` and `tools/version.py check`, runs all pre-release static and package boundary checks, builds the suite archive with `SHA256SUMS.txt`, and publishes an immutable GitHub Release (tags containing `-` are automatically marked as prereleases; existing releases are never overwritten).

Local pre-release validation and tagging steps:

1. Run full deterministic verification and architecture checks (`python3 tools/test/runner.py verify` and `npm run lint:architecture`).
2. Bump versions consistently with `python3 tools/version.py set <version>` (e.g. `0.20.0-rc.1` for prereleases, `0.20.0` for stable) and confirm with `npm run version:check`.
3. Build and validate the Agent component (`npm run release:agent`, optional) and the suite package (`npm run release:build`), then inspect its manifest.
4. Test installation into a fresh private scratch directory (e.g. `local_debug/scratch/<YYYYMMDD>-release/`), start one installation Host, and remove the scratch directory afterward.
5. Commit the version update, push the target branch (`dev` for prereleases; merge into `main` and push `main` for stable releases), then create and push the matching annotated tag (`git tag -a v<version> -m "Release v<version>" && git push origin v<version>`) to trigger the automated Release workflow.

The package manifest, archive digest, selected Agent component, and Pi source
commit must agree. Never publish a dirty source tree or modify a release after
it has been content-addressed.

## Rollback Discipline

Stop the Host service, select a prior validated release under
`releases`, and restart the single Host. Workspace JSONL and
scientific records are independent of the package release and must not be
deleted during rollback. Note that Pi 1.4 upgrades session SQLite databases from
schema version 1 to 2 (creating a pre-migration backup alongside each database,
e.g. `session.sqlite.pre-pi-1.4`); rolling back to a pre-Pi-1.4 release requires
restoring both the pre-migration SQLite backup and its matching workspace state
as documented in [PI_1_4_MIGRATION.zh-CN.md](PI_1_4_MIGRATION.zh-CN.md).
