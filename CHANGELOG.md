# Changelog

This file records user-visible changes. Current architecture is documented in
[the architecture guide](docs/ARCHITECTURE.md); earlier designs remain in Git history.

## Unreleased

- Unify session snapshots and events under Host/4 with bounded transport fragments for large histories;
  restore TUI input, Escape, paging and panel behavior. Host/3 clients must update.
- Separate TS diagnostics from scientific validation, require explicit Gaussian endpoint policy,
  and report conformer evaluation budgets and deferred inputs. Remove arbitrary scientific budget ceilings.
- Enforce plugin deadlines across pipe I/O, share installation maintenance state during uninstall,
  and require deterministic CI plus acceptance of the exact release archive before publication.

- Harden cross-layer plugin boundaries, fault isolation, and scale policies:
  - Isolate per-MCP-server startup/call failures from sibling capabilities and decouple
    immutable session interface contracts (`coragent-session-capabilities/2`) from
    transient service availability so offline MCP servers never block old session recovery.
  - Introduce the versioned controller-side Python adapter surface (`research_agent.public`)
    and declared plugin JSON commands (`email_v1`), removing all cross-plugin private
    imports (`notify_lib`) and Core/installer internal imports from `packs/` (enforced
    by `tools/lint_architecture.py`).
  - Add a persistent Python plugin resolver (`plugin-resolver.mjs` / `plugin_snapshot.py --serve`)
    with immutable-revision stat-fingerprint caching and configurable runtime policies
    (`docs/RUNTIME_POLICIES.md`), plus worker message pagination (`message-page.mjs`),
    durable request receipts, and adaptive worker/job observation recovery.
  - Unify large plugin result handling (`results.mjs` + `envelope.mjs`) across Process,
    Durable, and MCP tools via bounded artifact references (`coragent-plugin-result-reference/1`)
    while preserving trusted error envelopes and uncertain-write semantics.
- Add Agent2Agent delegation protocol (`apps/agent/delegation/` and `coragent delegate`),
  Plugin Core public API (`coragent.core.*`) with hardened nested hooks and reference
  plugin example, and align cross-layer schemas, transports, plugin manifests, and docs.
- Modularize four large Core modules into cohesive internal submodules while preserving
  public/internal entrypoints and rollback/monkeypatch contracts:
  - `packaging/coragent_packaging/installer/install_wizard.py` → `_wizard_logging`,
    `_wizard_config`, `_wizard_services`, `_wizard_interactive`
  - `backend/src/research_agent/bootstrap/launcher.py` → `_launcher_types`,
    `_launcher_env`, `_launcher_host`
  - `apps/agent/tasks/controller.mjs` → `controller-store`, `controller-reconcile`,
    `controller-mutations`
  - `backend/src/research_agent/application/execution.py` → `execution_staging`,
    `execution_start`
- Add reproducible official plugin release archive packaging (`build_plugins.py` and
  `coragent-plugins-manifest.json` in GitHub Releases), verified release download
  support (`--release-url`, `--release-version`, `--expected-sha256`) in
  `install.sh plugin install`, and the read-only `/plugins` slash command in the
  terminal TUI.
- Harden the unified Agent Plugins 1.0 host and installer lifecycle: restrict plugin
  Durable hooks to allowlisted `GenerationTask`/`ToolTask` admission points, enforce
  HTTPS/loopback and symlink/env confinement on MCP and process tools, scrub staged
  plaintext configs during job installation, invalidate execution manager caches on
  adapter plugin upgrades, add `install.sh plugin gc` and `requires` dependency
  checks, add `install.sh resource update` and `csh`/`tcsh`-safe Qrun SSH bootstrap,
  support plugin revision backup/rebind in `migration.py`, expose read-only session
  plugin diagnostics via `session/query` (`query="plugins"`), and move
  `chemical.report` email orchestration back to `packs/chemical`.
- Add Relay live-socket revocation checks (including out-of-band host revocation and
  token rotation), per-IP rate limiting on enrollment/pairing redemption endpoints,
  and remove the plaintext `--auth-token` CLI flag from the browser gateway.
- Unify `JobState` terminal/active state sets in `research_agent.jobs.models` and
  remove the hardcoded scheduler enum from `contracts/commands/jobs.json`.

- Move independent maintenance tools to `libexec/maintenance/`. Upgrades write the
  complete bundle and uninstall entrypoint before removing `runtimes/maintenance/`.
  Retain entrypoint support for the old location and fix custom installation-root
  detection from the maintenance bundle.

- Consolidate job execution, background tracking and event delivery under Job Manager.
  Monitor names the management interface; Task Controller owns continuation policy.
  Execution records distinguish authenticated producer from execution reason.
- Replace the research Review lifecycle with research-brief/1. Refresh context when
  scoped facts change, independently of input producer. Track projection completeness
  and optional model synthesis separately; remove review_pending.
- Breaking contracts: coragent-host/4, coragent-user-task/3 and
  chemical-research-report-input/2, with execution-observation/2 for Job observations. Retired input producers and Review interfaces are
  rejected without compatibility aliases. Upgrade clients and explicitly bind retained
  research records in a new session for older Tasks.

- Remove optional model icon font installation, bundled font assets and launcher
  activation. Terminal icons use existing fonts; previously installed fonts are untouched.

- Persist natural-language user pause/resume/cancel instructions in the Task Controller,
  preventing automatic continuation after research stops. Cancel task scheduling before
  contacting Job backends; retry pending cleanup without waking the model.

- Add ASE NEB v2 with Gaussian/xTB calculators, FIRE/BFGS, optional IDPP,
  evaluation budgets and preserved partial paths; remove the former NumPy NEB
  implementation and v1 entries. Old requests require preparation with v2 units.
- Add independent local geometry diagnostics, trajectory/mode illustrations and
  evidence-bound illustrated reports, plus practical search and failure-recovery guidance.

- Add authenticated Host `files/list`, `files/stat`, `files/read` and `files/pin`
  capabilities for CoRHub 0.20.0+64: bounded material browsing and version-checked
  file snapshots over the existing Link, without waking Pi or exposing state files.

- **0.19.0 breaking rename:** the product and repository are CoRAgent / `coragent`.
  Commands, package identities, services, installation metadata and environment
  variables use `coragent` / `CORAGENT_`; no legacy aliases or fallback readers.
  The internal Python import namespace remains `research_agent`.
- Host/Relay use `coragent-host/2`, `coragent-link.v1`, `cah_` and `cad_`.

- Updated the pinned Pi runtime and SDK packages to 1.1.0, retaining protocol 8
  and request admission with the new context API and token estimator.
- Research tool cards display recorded execution time, including after reconnect;
  Job submission time remains distinct from the background computation duration.
- Added general chemistry materials, mapping/conformer comparison, CREST ensembles,
  complex sampling, xTB/Gaussian scans and ASE NEB, QST2/QST3 preparation, and
  reaction-independent stationary-point/mode/IRC checks.
- Added thermochemistry and conformer free energies, multistep pathway checks,
  conditional TST/branching, and mass-action kinetic networks.
- Added bounded Gaussian TD/TDA calculations, supplied-tensor state tracking, and
  local different-spin crossing searches with independent numerical checks.
  Deterministic acceptance does not substitute for real-solver scientific benchmarks;
  see the [capability inventory](skills/chemical/method-selection/references/capabilities.md).
- Improved terminal slash completion, focus/draft preservation, semantic field colors,
  system-prompt rendering, and task/connection status in the Monitor row.
- Removed the retired ordinary-Pi runtime from the supported package surface;
  Native Pi Harness is the only runtime entrypoint.
- Clarified the Research Memory, bounded turn context, capability catalog, and
  Monitor wake-up boundaries.
- Added repository governance documents and automated Skill contract checks.
- Added the Apache-2.0 license and SPDX metadata for project-owned source.

There is no published release tag for this entry yet. Release notes must include
the package version, pinned Pi revision, migration notes, and the test lanes run.
