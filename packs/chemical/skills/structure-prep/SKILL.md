---
name: structure-prep
description: Prepare and screen chemical structures by resolving names/SMILES/materials, building 3D inputs, running geometry preflight safety and atom mapping, and inspecting structure metrics.
---

# Structure preparation and preflight

[Chinese version](SKILL.zh-CN.md)

## Script routing

Select the executor in [Operation entrypoints](references/commands.md), then read only the reference file for the stage you need. Ordinary invocation does not require source inspection; unlisted files under `scripts/` are internal helpers.

Use this Skill before running geometry optimization, transition-state searches, or energetic workflows. It covers three tightly coupled preparation stages:
1. **Input & material preparation**: resolve chemical names/identifiers, generate or import 3D molecular and material structures, and record provenance.
2. **Geometry preflight & atom mapping**: check steric clashes, valence/fragment sanity, charge/multiplicity consistency, local geometry diagnostics, and reactant-to-product atom mapping before expensive electronic-structure jobs.
3. **Structure assessment**: compute bond/angle/dihedral/RMSD metrics and compare candidate geometries quantitatively.

## Reference routing

- **Inputs and name resolution**:
  - [Name resolution](references/name_resolution.md) — resolve chemical names, formulas, and database identifiers into canonical SMILES/structures.
  - [Structure input](references/structure_input.md) — build, validate, and normalize molecular 3D inputs (XYZ, SMILES, conformers, charge/spin).
  - [Material input](references/material_input.md) — prepare periodic, slab, cluster, or material inputs with provenance metadata.
- **Preflight safety, diagnostics, and atom mapping**:
  - [Geometry safety](references/geometry_safety.md) — screen clashes, fragmented complexes, unusual contacts, and electronic-state consistency.
  - [Local diagnostics](references/local_diagnostics.md) — inspect local coordination, bond orders, and problematic motifs before optimization.
  - [Reaction mapping](references/reaction_mapping.md) — map reactant/product atoms and verify stoichiometry and connectivity changes.
- **Structure comparison and metrics**:
  - [Structure assessment](references/structure_assessment.md) — end-to-end structural quality review and candidate triage.
  - [Structure analysis](references/structure_analysis.md) — bond lengths, angles, dihedrals, RMSD, and geometric fingerprints.
- **Operations and scripts**:
  - [Operation entrypoints](references/commands.md) — registered executors, CLIs, and artifact contracts.
  - [Script layout](references/script_layout.md) — overview of preparation and preflight helper layout.

## Downstream handoff

Once structures pass preflight and stoichiometry/mapping checks, hand them to [Reaction mechanism](../reaction-mechanism/SKILL.md) for pathway/TS generation or to [Validation and energetics](../validation-energetics/SKILL.md) and engine backends ([xTB](../xtb/SKILL.md), [Gaussian](../gaussian/SKILL.md), [CF22D](../cf22d/SKILL.md), [CREST](../crest/SKILL.md)) for electronic-structure calculation.
