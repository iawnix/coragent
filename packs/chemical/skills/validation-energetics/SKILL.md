---
name: validation-energetics
description: Select computational chemistry backends and levels of theory, validate minima/TS/IRC connectivity and job health, and compute consistent thermochemistry, barriers, and kinetics.
---

# Validation, energetics, and method selection

[Chinese version](SKILL.zh-CN.md)

## Script routing

Select the executor in [Operation entrypoints](references/commands.md), then load only the reference for your validation, energetics, or backend-selection step. Ordinary invocation does not require source inspection; unlisted files under `scripts/` are internal helpers.

Use this Skill to choose consistent levels of theory and backends, validate stationary points (minima, transition states, IRC/endpoint connectivity, Gaussian/runner outputs), and assemble comparable energies, free-energy profiles, and reaction kinetics.

## Reference routing

- **Method & backend selection**:
  - [Method selection](references/method_selection.md) — choose functionals, basis sets, solvation, and screening-vs-refinement tiers.
  - [Operation backend map](references/operation_backend_map.md) — map chemical operations to supported backends.
  - [Operation backend registry](references/operation_backend_registry.md) — authoritative machine-checked operation-to-backend registry.
  - [Capabilities](references/capabilities.md) — backend capability matrix across xTB, Gaussian, CF22D, CREST, and optional engines.
  - [Backend contract](references/backend_contract.md) — common backend request/result contract and parity rules.
  - [Runtime environment](references/runtime_environment.md) — environment/backend binding expectations for chemical jobs.
  - [Request preparation](references/request_preparation.md) — prepare standardized job requests and inputs.
  - [xTB operation recipes](references/xtb_operation_recipes.md) — recommended xTB recipes for rapid screening and refinement.
  - [QBICS backend](references/qbics_backend.md) — optional QBICS engine notes when configured in the host environment.
- **Structure, TS & IRC validation**:
  - [General checks](references/general_checks.md) — baseline convergence, stoichiometry, and state-consistency checks.
  - [Structure validation](references/structure_validation.md) — verify optimized minima, imaginary-mode absence, and bond preservation.
  - [Transition-state validation](references/transition_state_validation.md) — verify single imaginary mode, eigenvector character, and barrier consistency.
  - [Connectivity validation](references/connectivity_validation.md) — compare molecular graphs across optimization and reaction endpoints.
  - [TS connectivity](references/ts_connectivity.md) — confirm TS endpoints connect intended reactant and product basins.
  - [IRC preparation](references/irc_preparation.md) — configure forward/reverse IRC or ±mode displacement checks.
  - [IRC validation](references/irc_validation.md) — audit IRC endpoint energies, convergence, and identity.
  - [Gaussian validation](references/gaussian_validation.md) — audit Gaussian termination, SCF/grid/spin contamination, and frequency tables.
  - [Runner results](references/runner_results.md) — inspect normalized executor result JSONs and diagnostics.
  - [Job probes](references/job_probes.md) — probe running or failed computational chemistry jobs before retrying.
  - [Search recovery](references/search_recovery.md) — recover validation failures, imaginary modes, or disconnected IRC endpoints.
- **Energetics, thermochemistry & kinetics**:
  - [Energetics](references/energetics.md) — assemble consistent electronic, enthalpy, and Gibbs free-energy profiles.
  - [Energy execution](references/energy_execution.md) — run single-point refinement, solvation corrections, and profile aggregation.
  - [Kinetics execution](references/kinetics_execution.md) — compute TST rate constants, branching ratios, and temperature-dependent kinetics.
  - [Operation entrypoints](references/commands.md) — registered executors, CLIs, and artifact contracts.

## Downstream handoff

Once stationary points, IRC connectivity, and free-energy profiles pass validation, summarize findings with [Chemical report](../chemical-report/SKILL.md).
