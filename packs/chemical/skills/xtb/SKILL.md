---
name: xtb
description: Run GFN2-xTB SP, optimization, Hessian, imaginary-mode refinement, and TS ±mode endpoint diagnostics, plus xTB calculators for scans, gradients, and path searches.
---

# xTB backend

[Chinese version](SKILL.zh-CN.md)

## Script routing

Select the executor in [Operation entrypoints](references/commands.md), then read the matching input and validation contract in this Skill. Ordinary invocation does not require source inspection; unlisted files under `scripts/` are internal helpers.

Use xTB for fast conformer refinement, fixed-geometry energy screening, Hessian/thermochemistry, imaginary-mode cleanup, TS endpoint diagnostics, constrained scans, gradient evaluation, and early reaction-path exploration. Keep charge, multiplicity, solvent, and optimization level explicit so results from different stages remain comparable.

## Registered wrapper

`chemical.xtb@1` runs GFN2-xTB from XYZ (or `art_<N>` artifact ID) input with `--task`:
- `sp` / `opt` / `opt-sp`: single point or optimization;
- `hess` / `ohess`: Hessian frequencies + thermochemistry at `--temperature` (default 298.15 K) (ZPE, H, G, imaginary-mode count), with optional optimization;
- `ohess-refine`: closed-loop minimum refinement that automatically displaces along the lowest imaginary mode (`--disp-step`, default `0.15` Å) and re-runs `--ohess` up to `--max-refine` cycles (default `2`) in one Job;
- `ts-verify`: single-Job TS diagnostics that runs `--hess`, checks for exactly 1 imaginary mode, displaces `±disp-step` along that eigenvector, runs `--ohess` on both endpoints in parallel, and reports barriers (`ΔE‡`, `ΔG‡`) and endpoint distinctness;
- `ts-opt-verify`: single-Job P-RFO/Bofill first-order saddle-point optimization (`--max-ts-steps`, `--hess-recalc`, `--grad-tol`) attempting saddle optimization followed by `ts-verify` endpoint diagnostics;
- `conformer-screen`: single-Job multi-frame XYZ conformer deduplication (`--rmsd-threshold`), parallel `ohess-refine`, and Boltzmann-weighted ensemble free energy (`--temperature`, default `298.15` K).

Main options: `--charge`, `--multiplicity`, `--opt-level normal|tight|verytight`, `--solvent <alpb_name>`, `--max-refine`, `--disp-step`, `--max-ts-steps`, `--grad-tol`, `--rmsd-threshold`, `--max-conformers`, `--temperature`.

```bash
"$CORAGENT_PYTHON" -m research_agent.application.executors --config "$CORAGENT_JOB_CONFIG" --executor chemical.xtb --version 1 --input geometry=art_1 --output prepared/xtb.json -- --task ohess-refine --charge 0 --multiplicity 1 --opt-level tight
```

The result contains the optimized geometry when requested, energy/thermochemistry/frequency summary, refinement or TS-diagnostic report, native output, state/solvent fields, and source digests. Prepare and start the request with the standard `job_start` lifecycle, then inspect the parser summary before handing a geometry onward.

## Reaction-path operations

`chemical.scan-xtb@1` is the constrained scan/preoptimization calculator used by `reaction-mechanism` and `reaction-mechanism`; `chemical.gradient-xtb@1` supplies gradients; `chemical.neb-xtb@2` runs the optional path_xTB calculator through ASE NEB v2. Custom Python scripts using `xtb` can also be prepared directly with `executors --script my_script.py --backend path_xtb` (the activated native binary path is exposed via `CORAGENT_BACKEND_COMMAND`). Use xTB for broad searches, then refine promising frames with CF22D or Gaussian when the study requires higher-level evidence.

Read [xTB executor](references/xtb_executor.md) and [backend contract](references/xtb_backend_contract.md) for fields and native output parsing. Other native xTB features can run in a generic Job with explicit control files and collected outputs.

## Scientific interpretation

The shortcut tasks produce `ts_diagnostics` with `scientific_validation: not_assessed`.
One imaginary frequency does not establish stationarity. RMSD differences do not
establish reaction connectivity or mapped endpoint identity; differing energies
do not make identical geometries different products. Use the stationary, mode,
and IRC evidence checks in `validation-energetics` with declared reactant/product
materials, electronic state and atom mapping. Compare E and G separately, and
require compatible temperature and standard state before interpreting barriers.

`--max-conformers` is an optional evaluation budget; omission evaluates all unique
input frames. The result records evaluated/deferred indices and termination reason.
Completing the supplied ensemble does not prove exhaustive chemical sampling.
Optimization/refinement iteration settings are adjustable algorithm budgets;
exhausting a budget is not convergence.
