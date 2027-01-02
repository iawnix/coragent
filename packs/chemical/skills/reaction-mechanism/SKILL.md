---
name: reaction-mechanism
description: Investigate chemical reaction mechanisms by constructing reactive complexes, generating TS candidates and pathways (scans, NEB, LLM-guided TS), searching MECP/surface crossings, and recovering stalled searches.
---

# Reaction mechanism investigation

[Chinese version](SKILL.zh-CN.md)

## Script routing

Select the executor in [Operation entrypoints](references/commands.md), then load only the reference needed for the current mechanism stage. Ordinary invocation does not require source inspection; unlisted files under `scripts/` are internal helpers.

Use this Skill to plan and drive end-to-end reaction mechanism studies: modeling competing pathways, preparing reactive complexes and interpolated paths, generating TS/intermediate candidates (constrained scans, ASE NEB, LLM-guided TS construction), locating spin/state surface crossings (MECP), and recovering stalled or off-target searches.

For TS discovery, start with [structure preparation](../structure-prep/SKILL.md) and [candidate generation](references/candidate_generation.md). Check [atom mapping](../structure-prep/references/reaction_mapping.md) when correspondence is uncertain. Verify hydrogen ownership and the reaction center before using QST or a direct seed. Use the configured structure environment for numerical construction if local Python lacks scientific packages.

With both XYZ endpoints available, before making an atom-count, endpoint-balance, atom-mapping or invalid-input claim, run `chemical.endpoint-balance@1` as specified in [Reaction task interface](references/reaction_task_interface.md) and retain its report as evidence. For reactant-only exploration, leave the product and balance unresolved. Never invent product coordinates to run this check.

For Link 101, unsafe interpolation, a minimum, or an off-target mode, consult the [recovery playbook](references/recovery_playbook.md) and [search recovery](../validation-energetics/references/search_recovery.md). Preserve the diagnosis. Rebuild a physically distinct candidate or justify a numerical retry. Never substitute an unchanged endpoint to fill a pending item.

When interpolation fails or several optimizations stall, read [LLM TS construction](references/llm_ts_construction.md) before proposing another seed. Revisit the atom map and mechanism alongside the trajectory. Before stopping, check [recovery and stopping](references/reaction_investigation.md).

Recovery routing is an evidence-directed scientific decision owned by the Agent, not a hardcoded route state machine. Inspect primary scheduler, environment, input, or solver diagnostics first; run `chemical.attempt-diagnostics@1` (and `seed_audit` for direct seeds) only when applicable bond-order changes and geometry/trajectory evidence exist—handle pure execution, input, or conformational/torsional failures directly without fabricating bond changes. Then choose among input/execution repair, same-route numerical or seed revision, switching candidate-generation strategy by reaction topology, or revising the elementary-step hypothesis; record the changed variable and falsifier in the owning Node.

## Reference routing

- **Investigation planning & reflection**:
  - [Reaction investigation](references/reaction_investigation.md) — overall mechanism study workflow and decision gates.
  - [Pathway model](references/pathway_model.md) — represent competing pathways, intermediates, and elementary steps.
  - [Reaction task interface](references/reaction_task_interface.md) — standardize reaction study tasks and handoff payloads.
  - [Mechanism reflection](references/mechanism_reflection.md) — evaluate mechanistic hypotheses against computed evidence.
  - [Strategy reflection](references/strategy_reflection.md) — adapt search strategy when barriers, regioselectivity, or convergence diverge.
  - [Recovery playbook](references/recovery_playbook.md) — diagnose and recover failed optimizations, wrong modes, or stalled paths.
- **Reactive geometry & path preparation**:
  - [Reactive geometry](references/reactive_geometry.md) — assemble bimolecular/intramolecular reactive complexes and constrained contacts.
  - [Molecular preparation](references/molecular_preparation.md) — prepare aligned endpoint structures for reaction coordinate setup.
  - [Path preparation](references/path_preparation.md) — prepare mapped QST2 inputs and verify endpoint alignment.
- **Candidate generation, scans, NEB & surface crossing**:
  - [Candidate generation](references/candidate_generation.md) — generate TS and intermediate guesses from scans, interpolation, or heuristics.
  - [Path search](references/path_search.md) — run and inspect minimum-energy path searches.
  - [Pathway execution](references/pathway_execution.md) — execute multi-step pathway generation workflows.
  - [ASE NEB executor](references/ase_neb_executor.md) — run `chemical.neb-*@2` band searches with xTB or Gaussian calculators.
  - [LLM TS construction](references/llm_ts_construction.md) — synthesize targeted TS guess geometries from mechanistic coordinates.
  - [Crossing execution](references/crossing_execution.md) — locate minimum-energy crossing points (MECP) across spin/electronic states.
- **Capabilities, call cards & scripts**:
  - [Capability map](references/capability_map.md) — map reaction sub-tasks to executors and backends.
  - [Call cards](references/call_cards.md) — concise CLI invocation templates for mechanism executors.
  - [Operation entrypoints](references/commands.md) — registered executors, CLIs, and artifact contracts.
  - [Script layout](references/script_layout.md) — overview of mechanism/candidate/crossing helper layout.

## Downstream handoff

Send generated TS guesses, intermediates, and crossing points to [Validation and energetics](../validation-energetics/SKILL.md) and engine backends ([xTB](../xtb/SKILL.md), [Gaussian](../gaussian/SKILL.md), [CF22D](../cf22d/SKILL.md)) for closed-loop optimization, frequency/IRC verification, and barrier/kinetics analysis.
