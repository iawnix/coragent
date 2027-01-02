# Candidate Generation

Candidate generation creates structures for transition-state optimization and
characterization.

Before direct construction or reseeding after a failed interpolation, read [LLM TS construction](llm_ts_construction.md). Compare plausible element-preserving maps by hydrogen ownership, conserved heavy-atom bonds, stereochemistry and the full edit set. Fewer edits suggest a hypothesis but cannot prove a mechanism. Separate numerical retries of one geometry from independent seeds. A monotone single-coordinate scan tests only that coordinate. Reassess alternatives within scope before stopping.

Direct refinement requires evidence for a reactive seed, such as a path maximum, a restrained frame or a constructed geometry with the intended signed changes. Compare the final input against the reactant and previous seeds using the [seed audit](llm_ts_construction.md). A renamed input, changed checkpoint filename or resource allocation alone contributes no independent chemical evidence.

## Root Choice

Choose candidate generation by **reaction topology and available evidence**, not a fixed linear fallback chain. When the target level is hybrid or range-separated DFT, prefer fast **xTB** screening or Code-as-Geometry construction to generate seeds in seconds, then refine directly at the target DFT level (`Opt=(TS,CalcFC,NoEigenTest)`):

| Reaction regime | Preferred primary branch | Notes |
| --- | --- | --- |
| Known compatible R & P, multi-coordinate or coupled rearrangements | `chemical.neb-xtb@2` (IDPP + CI-NEB) | xTB-optimized compatible endpoints suffice for xTB NEB; do not require upfront DFT `Opt Freq` during screening |
| 1–2 dominant internal coordinates (bond formation/cleavage, proton transfer, rotation) | `chemical.scan-xtb@1` (default `sequential` seeding) | Promote only after checking `candidate.is_interior_peak` vs. a boundary wall |
| Clashing interpolation, stereoelectronic control, bimolecular docking, or coupled active centers | Code-as-Geometry Python script (`_shared/ts_geometry_primitives.py`) + `chemical.geometry-safety@1` + `seed_audit` | Preferred over verbose declarative `reactive-geometry` / `path-candidates` wrappers for flexible construction |
| Flexible/crowded complexes or R-only exploration | CREST / conformer & complex sampling + mechanistic hypothesis enumeration | QST/NEB cannot run without compatible product endpoints |
| Clean compatible endpoints (plus checked TS guess for QST3) | `chemical.qst-prepare@1` | Optional path; set `scf: "XQC"` when needed; pivot away promptly if Link 101 fails |
| Spin or electronic-state change | `chemical.mecp-gaussian@1` / crossing workflow | Classical single-surface TS certification does not apply |

Before QST2/QST3, verify atom count/order or an explicit map, charge/spin,
endpoint preparation/optimization status and conformational compatibility. Assess
whether the pair is a plausible elementary-step hypothesis; supplied R/P may span
several steps. Record why this interpolation tests the proposed step.

## Execution without a reaction-specific recipe

Express the hypothesis as mapped reactant/product structures, the complete proposed
bond changes, charge/spin and relevant geometric coordinates. Preserve atom identity
and order through endpoint preparation, candidate construction and solver input.
Reaction labels may explain the hypothesis but are not execution prerequisites.

For QST2/QST3, prepare explicit Gaussian inputs from compatible endpoints (and a
candidate TS geometry for QST3), then use chemical.gaussian-input through the existing
prepare/start/collect workflow. For scans, direct TS optimization or NEB, select the
appropriate solver interface and declare its actual inputs and outputs. When chemically
informed synthesis needs coupled internal coordinates, multi-anchor fragment docking,
or reaction-center pyramidalization, treat a bounded Code-as-Geometry Python task script
(reusing [_shared/ts_geometry_primitives.py](../../../_shared/ts_geometry_primitives.py) in the configured scientific
environment) as a first-class workflow; see [LLM TS construction](llm_ts_construction.md).
Registering a new executor for each reaction class is not required.

Choose mode-displacement and endpoint checks from the proposed transformation.
Do not apply a bundled helper's fixed bond count, topology or electronic-state rules
to unrelated reactions. Generic execution does not guarantee a successful search or
a valid scientific result; retain unsupported checks and failed attempts as evidence.

## Recording

Read and continue the existing Node for this question. Put candidate hypotheses and the investigation approach in its plan, and preserve changes in notes. Create another Node only for a new research objective needing its own continuing investigation and judgment, not for each candidate or calculation step.
Bind all seeds through logical artifact IDs. Link every immutable compute intent
and preserve method/parameters. After collection, record candidate coordinates,
energies, constraints, and provenance when useful; distinguish these evidence types within
the same note or Result rather than requiring a record for each item.

Use research notes for distorted geometry, atom-map ambiguity, fragment collapse,
unexpected bonding, electronic-state concern, or missing conformers.

## Follow-Up

A candidate still requires scientifically appropriate optimization and
characterization. For a classical TS, distinguish these evidence types:

- stationary-point/convergence evidence;
- imaginary-mode/reaction-coordinate assignment;
- bidirectional connectivity and endpoint identity;
- additional state, robustness, stereochemical, or thermochemical checks.

Use the existing node_id. Record observations, scientific criteria and next-step decisions in a research_update note, or publish a reusable conclusion with research_result, citing collected materials and limitations. Do not duplicate the same finding in both records or task progress. A completed computation does not establish a scientific conclusion or require a new Node or Result.

Supplied material endpoints can use `chemical.qst-prepare@1`; bounded scan and
xTB NEB recipes are documented in [path operations](path_search.md). These
interfaces do not certify that an endpoint pair describes one elementary step.

For new NEB paths, use [ASE v2](ase_neb_executor.md). Choose restart frames by geometry, force and reaction-coordinate evidence, not the lowest energy of a failed TS search; see [search recovery](../../validation-energetics/references/search_recovery.md).
