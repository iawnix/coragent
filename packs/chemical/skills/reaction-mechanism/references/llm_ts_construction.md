# LLM-Directed TS Construction and Counterfactual Reflection

[中文](llm_ts_construction.zh-CN.md)

Use this guide when constructing transition-state candidates from chemical reasoning rather than relying solely on blind endpoint interpolation or rigid sequential edits. It separates **creative construction freedom** (mechanistic framing, Code-as-Geometry synthesis, pre-compute self-critique, visual inspection, and physical failure reflection) from **hard verification guardrails** (`structure-prep`, checked solver inputs, and `validation-energetics`).

Before submission, read back the final solver coordinates after all edits. Check the map and element order. Use `audit_ts_seed(reference, seed, forming=..., breaking=..., spectators=...)` from `ts_geometry_primitives.py` with mapped reactant and candidate arrays in Å and zero-based pairs. Include both sides of transfers and nearby unchanged bonds. Record the distances and signed changes. Review reversed or unchanged edits and spectator drift against the specific hypothesis, revising the geometry or explaining exceptions such as asynchronous motion. The tolerances are adjustable. Check clashes and absolute target distances separately. Repeating the same geometry with different optimizer settings tests numerical recovery only. Compare the trajectory to the predictions before choosing a new seed or revising the map.

### Check the serialized seed

Before direct refinement with declared bond changes and available coordinates, run `chemical.attempt-diagnostics@1` on the structure backend. Set `initial_coordinates` to the intended seed and add the following field to the diagnostic input described below. Generate it from the final file in a preparation script. All arrays use the declared atom order and Å.

```python
spec["seed_audit"] = {
    "reactant_coordinates": mapped_reactant,
    "gaussian_input": Path("ts.gjf").read_text(),
    "previous_seeds": {"first": earlier_seed},
    "spectators": unchanged_pairs,
}
```

Use zero-based indices for spectator pairs. For a first attempt omit `previous_seeds`. The optional input text supports one explicit Gaussian Cartesian seed or the third QST3 block in default or explicit angstrom units (such as `Units=(Angstrom,Deg)`). For other engines read back the seed as `initial_coordinates`. Review `seed_audit.review_flags`, distances and geometry safety. A mismatch requires checking the actual solver file. Rigid alignment compares the maximum atom displacement to `equivalence_tol` (default 0.0001 Å). An equivalent seed tests at most a numerical change. Use each `atom_id` and `reason` in `seed_audit.hydrogen_issues` to review incomplete or reversed transfers against the mapping. A clear audit cannot establish atom identity, a saddle or connectivity.

## Contents

- [Mechanistic framing before coordinates](#mechanistic-framing-before-coordinates)
- [Code-as-Geometry and internal-coordinate synthesis](#code-as-geometry-and-internal-coordinate-synthesis)
- [Pre-compute self-critique and visual inspection](#pre-compute-self-critique-and-visual-inspection)
- [Counterfactual reflection with attempt diagnostics](#counterfactual-reflection-with-attempt-diagnostics)
- [Capturing reusable TS experience in Research Memory](#capturing-reusable-ts-experience-in-research-memory)

## Mechanistic framing before coordinates

Before placing a single atom, challenge whether the user-supplied `R >> P` string is genuinely a single elementary step:

1. **Elementary vs. stepwise**: Does the transformation require a high-strain four-center transition state that in reality proceeds via a zwitterion, radical/ion pair, tautomerization, ligand dissociation, or explicit solvent/acid–base **proton shuttle** (e.g., 1–2 explicit H₂O or ROH molecules forming a 6-membered relay)?
2. **Orthogonal hypothesis set**: Propose 2–4 chemically distinct candidates rather than betting on one textbook guess. Vary orthogonal dimensions explicitly:
   - **Hammond timing**: early (reactant-like) vs. late (product-like) forming/breaking distances;
   - **Stereoelectronics and faces**: backside vs. frontside, Bürgi–Dunitz angle (~105–110°), anti-periplanar vs. syn-coplanar elimination, *endo* vs. *exo* cycloaddition;
   - **Conformation and non-covalent preorganization**: intramolecular H-bonds, steric shields around the active site, axial vs. equatorial attack;
   - **Electronic/spin state**: closed-shell singlet vs. open-shell diradical/triplet or competing protonation states.
3. Record each competing hypothesis and its falsifying observation in the owning Node plan/notes before launching heavy calculations.

## Code-as-Geometry and internal-coordinate synthesis

Do **not** ask yourself to type raw 3D Cartesian `(x, y, z)` coordinates for a polyatomic TS from memory, and do **not** average endpoint Cartesian coordinates. Instead, express your chemical intent in **internal coordinates and local frames** inside a short, bounded Python task script executed through the generic Job runner (`--script <work_dir>/build_ts.py --backend structure`):

- Start from optimized monomer or reactant/product coordinates so every spectator bond, angle, and ring keeps its physical internal geometry.
- Import the pure-NumPy primitives in [_shared/ts_geometry_primitives.py](../../../_shared/ts_geometry_primitives.py) (when running via `--script <work_dir>/build_ts.py --backend structure`, stage it alongside the script with `--dependency <plugin-root>/_shared/ts_geometry_primitives.py=ts_geometry_primitives.py`, or compose equivalent NumPy/RDKit math):
  - `place_internal(a, b, c, distance, angle_deg, dihedral_deg)`: place a reaction-center atom using exact Z-matrix / NeRF internal coordinates (`r`, `∠`, `φ`).
  - `mount_fragment(fragment_coords, anchor_idx, axis_vector_local, target_anchor, target_axis, twist_deg=0.0, ref_vector_local=None, target_ref=None)`: rigidly translate and rotate an optimized fragment onto a reaction-center anchor and axis with zero internal distortion (e.g., preserving a bent O–O–H angle while making the donor–H–acceptor transfer axis near-linear).
  - `kabsch_align(mobile_coords, anchor_indices, target_points)`: rigidly dock a fragment onto 2+ simultaneous forming-bond targets (ideal for Diels–Alder, 1,3-dipolar cycloadditions, bidentate coordination, and multi-point H-bonded TS guesses) and inspect the anchor RMSD.
  - `pyramidalize_center(coords, center_idx, neighbor_indices, apex_direction, out_of_plane_deg, neighbor_groups=None)`: planarize an SN2 carbon (`0°`) or pyramidalize a carbonyl carbon (`12–20°`) while carrying attached substituent groups rigidly.
  - `connected_mobile_group(num_atoms, edges, fixed_idx, mobile_seed_idx)`: derive non-ring mobile substituent indices automatically from the bond graph so scripts do not miss atoms or tear rings.
- Always run `structure-prep` (`chemical.geometry-safety@1` with `profile: "ts_candidate"` and explicit `reaction_pairs` / `bonded_pairs` / `reference_coordinates`) on every scripted candidate before handing it to `chemical.qst-prepare@1` (as QST3 `guess`), `chemical.scan-xtb@1` (short restrained preoptimization), `chemical.neb-xtb@2` (custom `images`), or direct TS optimization (`chemical.gaussian-input@1` / `chemical.pyscf@1` / `chemical.cf22d@1`).

## Pre-compute self-critique and visual inspection

Before committing DFT resources to a candidate set, run an explicit **chemical self-critique** (or independent review pass) checking five questions:

1. **Stereoelectronics**: Do the approaching lone pair / $\pi$ orbital / $\sigma^*$ axis align with the declared bond changes?
2. **Steric occlusion**: Are bulky substituents, axial hydrogens, or spectator rings blocking the proposed approach face?
3. **Hammond consistency**: Are the forming and breaking bond lengths mutually consistent with the expected reaction exothermicity/endothermicity?
4. **Fragment integrity**: Did any spectator bond, angle, aromatic ring, or non-reactive stereocenter distort unintentionally?
5. **Visual check**: When 3D spatial layout is non-obvious (rings, congested catalysts, multi-fragment complexes, or failed-search frames), render the candidate with `chemical.render@1` and visually inspect the resulting `geometry.png` before refining. Visual inspection catches ring penetration, blocked faces, and misplaced transferring hydrogens that raw coordinate tables obscure.

Eliminate or revise candidates that fail this critique before submitting expensive saddle optimizations.

## Counterfactual reflection with attempt diagnostics

When a TS optimization, QST, scan, or NEB attempt fails, collapses, or yields an unwanted imaginary mode, **diagnose the physical trajectory first** instead of blindly retrying or mechanically switching routes.

For submission, environment or input errors, inspect the original diagnostic first. For conformational or torsional motion without bond changes, inspect the actual coordinate trace. Skip this executor if no bond changes or no geometry frames exist. Never invent a bond change.

When both are available, run `chemical.attempt-diagnostics@1` with a `chemical-attempt-diagnostics-input/1` JSON containing:

- `atom_ids`, `elements`, and `bond_changes` (`atoms`, `before`, `after`);
- `initial_coordinates`, `final_coordinates`, and/or `trajectory_coordinates` (optimization/scan/NEB frames in Å);
- Optional `gradients` (Cartesian `dE/dR` at the final frame), `energies_hartree`, `max_forces`, `frequencies_cm-1`, `normal_modes` (Cartesian N×3 per mode), `tracked_coordinates` (key angles/dihedrals), and `electronic` (`s2_actual`, `s2_expected`, `scf_converged`, `opt_converged`).

```text
"$CORAGENT_PYTHON" -m research_agent.application.executors --config "$CORAGENT_JOB_CONFIG" --executor chemical.attempt-diagnostics --version 1 --input input=<work_dir>/diag.json --input-artifact <source-ref> --output <work_dir>/diag-request.json
```

Use the collected `results/result.json` (`chemical-attempt-diagnostics/1`) to form a **physical attribution + counterfactual revision** before launching the next Job:

- **All forming/breaking bonds drift toward reactant** (`all_bond_changes_receding_toward_reactant`): the guess was likely too early or outside the reactive ridge—shorten forming distances, lengthen breaking bonds, or pre-pyramidalize the center toward the product side.
- **All bond changes advance toward product** (`all_bond_changes_advancing_toward_product`): the guess was too late—pull the reaction center back toward an earlier TS progress or run a short restrained scan across the ridge.
- **Spectator/torsion-dominated imaginary mode** (`spectator_imaginary_mode_present` with low `reaction_center_fraction`): displace along the spectator mode or adjust the offending torsion/conformer, or freeze the reactive coordinate briefly in xTB to relax spectator clashes before re-evaluating the Hessian.
- **Unexpected spectator bond shift** (`unexpected_spectator_geometry_shift`): an unintended side reaction (e.g., off-target H-transfer or ring opening) occurred—revise the approach face, steric separation, or elementary-step hypothesis.
- **Elevated spin contamination** (`elevated_spin_contamination`): reassess electronic state (broken-symmetry singlet, triplet, or charge/multiplicity) rather than tuning geometry alone.

Record the physical attribution, changed variable, and budget impact in the owning Node note and follow [search recovery](../../validation-energetics/references/search_recovery.md); when chemical evidence falsifies the current elementary-step hypothesis, revise the mechanism instead of mechanically rotating search routes.

## Capturing reusable TS experience in Research Memory

When a TS candidate succeeds through full `validation-energetics` (or reveals a decisive geometric/mechanistic failure trap), record a concise reusable note or Result in the owning Node (so `research_search` can retrieve it later):

- Reaction motif, electronic state, and environment;
- Effective forming/breaking bond-length ratios (normalized to covalent-radius sums) and critical angles/dihedrals that converged cleanly;
- Specific failure modes encountered (e.g., collapsed four-center guess resolved by 1-water proton shuttle) and which counterfactual change fixed them.
