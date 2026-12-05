---
name: candidate-generation
description: Build and search transition-state and reaction-path candidate geometries from mapped endpoints, reaction coordinates, and structural evidence.
---

# Transition-state candidate generation

[Chinese version](SKILL.zh-CN.md)

## Script routing

Select the executor in [Operation entrypoints](references/commands.md), then read the matching input and validation contract in this Skill. Ordinary invocation does not require source inspection; unlisted files under `scripts/` are internal helpers.

Use this Skill to turn a reaction hypothesis into one or more geometries that a TS or path solver can search. The input is a mapped elementary step: reactants/products or fragments, bond changes, charge, multiplicity, relevant conformers, and any evidence about approach, proton transfer, or stereochemistry. The output is a candidate set with method, constraints, source frame, and the next validation action.

Before selecting a costly search, read [method selection](../method-selection/SKILL.md) and identify the exploration/refinement levels. Reuse verified structures and failed-search evidence; compare actual mapped geometry, torsions and stereochemistry before treating filenames or random embeddings as distinct candidates.

## Choose a construction method

- **LLM-directed Code-as-Geometry / internal-coordinate synthesis**: use as a first-class option when coupled coordinates, ring closure, pericyclic alignment, stereoelectronic orientation, or solvent/proton relays make blind interpolation or sequential edits brittle. Write a bounded Python task script (`--script <file.py> --backend structure`) starting from optimized fragments and [_shared/ts_geometry_primitives.py](../_shared/ts_geometry_primitives.py), run a pre-compute chemical/visual critique (`chemical.render@1`), and screen with `geometry-preflight`; see [LLM TS construction](references/llm_ts_construction.md).
- **QST2**: use when mapped reactant and product geometries are available and the step is a single, smooth rearrangement. Keep atom order and charge/spin aligned.
- **QST3**: use when the endpoints are reliable but the reaction-center structure needs a chemically informed middle guess. Supply an explicit mapped TS-like geometry so the intended reaction-center structure controls the middle guess.
- **Reactive pose + restrained scan**: use for separate fragments, association, substitution, cycloaddition, proton transfer, or unclear approach direction. Generate several faces/distances, then relax a forming/breaking coordinate with `chemical.scan-xtb@1` or `chemical.scan-gaussian@1`.
- **Relaxed 1D/2D scan**: use when one or two bond distances, angles, or dihedrals control the event and endpoints are not enough to locate the ridge. Select high-energy or curvature-changing frames as TS seeds.
- **NEB**: use when both endpoint minima are known and the path has several coupled coordinates. Start with compatible mapped endpoints; use `chemical.neb-xtb@2` or `chemical.neb-gaussian@2`, then refine the highest path region with a TS optimizer.
- **Direct TS optimization**: use when an imaginary mode, previous TS, literature geometry, or a good QST/scan/scripted frame already identifies the reaction direction. Use `chemical.gaussian-input@1` or `chemical.cf22d@1` with the TS task.
- **Conformer/pose enumeration**: use CREST or `reactive-geometry` before any of the above when torsion, face, or fragment orientation is the dominant uncertainty.

Challenge whether the given `R >> P` is truly one elementary step before placing atoms (consider stepwise intermediates, explicit solvent/proton shuttles, and electronic/spin states). Keep 2–4 orthogonal site, face, early/late, conformer, and mechanism hypotheses until validation or energetics distinguishes them. A scan maximum, NEB image, QST interpolation, or scripted geometry is a candidate record and restart frame; it becomes a TS claim only after `validation`.

Do not average the Cartesian coordinates of unaligned endpoints or type raw polyatomic TS Cartesian coordinates from memory. Establish atom mapping and a common frame first; even an aligned midpoint can collapse bonds or rotate fragments through one another. Use internal-coordinate/local-frame synthesis, mapped QST preparation, or a justified reactive pose/path method, then inspect contacts, fragment geometry, and (when non-obvious) a rendered image before Gaussian refinement.

## Recommended loop

1. Frame the elementary step: check atom mapping, bond changes, electronic state, and competing mechanistic hypotheses (concerted vs. stepwise/solvent-assisted, faces, early/late TS).
2. Construct 2–4 orthogonal candidates via Code-as-Geometry (`ts_geometry_primitives.py`), `chemical.reactive-sites@1`/`chemical.reactive-pose@1`, or `chemical.path-candidates@1` (`chemical.qst-prepare@1`); self-critique stereoelectronics/sterics and visually inspect complex 3D poses with `chemical.render@1`.
3. Screen candidates with `geometry-preflight`, then run bounded scan, gradient, QST, NEB, or direct TS calculations and inspect convergence, reaction-center distances, and path frames.
4. On failure, collapse, or an off-target imaginary mode, run `chemical.attempt-diagnostics@1` to inspect bond-length drift, force tendencies, mode atom participation, and unexpected spectator shifts; write a physical attribution and counterfactual revision before calling `chemical.search-recovery@1` for route discipline.
5. Keep the best few chemically distinct frames, attach their source digests, and send them to a TS optimizer and `validation`.
6. Record reusable geometric motifs and failure lessons in Research Memory so future `research_search` queries benefit from them.

Do not require one independent TS for every starting conformer by default. A
conformer may first relax to another conformer and then enter the same reactive
basin. Distinguish a conformational-access path from a distinct reaction
saddle, and state which one the calculation tests. Promote only chemically
distinct, geometry-checked candidates to an expensive Gaussian refinement.

## Registered operations

- `chemical.path-candidates@1`: mapped QST/path input preparation.
- `chemical.qst-prepare@1`: QST2/QST3 request preparation.
- `chemical.scan-xtb@1`, `chemical.scan-gaussian@1`: bounded relaxed scans.
- `chemical.gradient-xtb@1`, `chemical.gradient-gaussian@1`: gradient/path calculators.
- `chemical.neb-xtb@2`, `chemical.neb-gaussian@2`: ASE NEB v2 searches.
- `chemical.search-recovery@1`: evidence-directed next-route decisions after a failed search.
- `chemical.attempt-diagnostics@1`: observational bond-drift, force, imaginary-mode participation, and spectator-shift diagnostics for counterfactual revision.

Both QST preparers use the shared Cartesian serializer in [_shared/gaussian_input.py](../_shared/gaussian_input.py). It reads generated blocks back and checks their state, ordered elements and coordinates against the mapped request before producing the input. Supply the explicit atom mapping to the preparer; coordinate serialization preserves that ordering. Pass the generated `.gjf` to `chemical.gaussian-input@1` for checked preparation and submit its prepared request with `job_start`.

Read [candidate-generation criteria](references/candidate_generation.md), [path operations](references/path_search.md), [QST preparation](references/path_preparation.md), and [NEB executor details](references/ase_neb_executor.md). Use [reactive geometry](../reactive-geometry/SKILL.md) for pose construction and [validation](../validation/SKILL.md) for saddle/IRC evidence.

## Further references

- [reaction task interface](references/reaction_task_interface.md)
- [script layout](references/script_layout.md)
