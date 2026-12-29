---
name: cf22d
description: Run CF22D through the PySCF binding for single points, optimizations, frequencies, thermochemistry, and bounded transition-state searches.
---

# CF22D electronic-structure backend

[Chinese version](SKILL.zh-CN.md)

## Script routing

Select the executor in [Operation entrypoints](references/commands.md), then read the matching input and validation contract in this Skill. Ordinary invocation does not require source inspection; unlisted files under `scripts/` are internal helpers.

Use this Skill when CF22D is the chosen electronic method. It translates an XYZ material and explicit electronic settings into the registered PySCF/CF22D runner, writes parser-readable evidence, and returns geometries, energies, gradients, frequencies, and thermochemistry fields when the task provides them.

## Task vocabulary

`chemical.cf22d@1` supports:

- `sp`: one energy/gradient evaluation at the supplied geometry;
- `opt`: geometry optimization;
- `opt-sp`: optimization followed by a single point on the optimized geometry;
- `ts`: transition-state optimization using the initial-Hessian TS setup;
- `freq`: frequency analysis at the supplied geometry;
- `thermo`: thermal quantities from a frequency result;
- `opt_freq` and `ts_freq`: optimization or TS optimization followed by frequencies;
- `opt_freq_refine`: closed-loop minimum refinement that displaces along the lowest imaginary mode (`--disp-step`, `--max-refine`) and re-runs `opt_freq` in one Job;
- `ts_verify`: single-Job TS optimization + frequency + `±` imaginary-mode endpoint `opt_freq` diagnostics reporting unified `ts_diagnostics` barriers (`ΔE‡`, `ΔG‡`) and endpoint RMSD.

Use `opt`/`opt_freq` for minima, `ts`/`ts_freq` for a TS candidate, `sp` for a fixed-geometry comparison, and `freq`/`thermo` after the geometry and state are the intended ones.

## Input choices

Provide an XYZ file in angstroms, a basis (default `def2-tzvp`), charge, multiplicity `2S+1`, exchange-correlation label, grid level, convergence tolerances, maximum cycles/steps, temperature, pressure, thread count, and memory. Keep charge and multiplicity identical across endpoint, candidate, and frequency jobs unless the reaction explicitly changes electronic state. Dispersion and CF22D settings are recorded in the result for energy comparisons.

## Typical request

```bash
"$CORAGENT_PYTHON" -m research_agent.application.executors --config "$CORAGENT_JOB_CONFIG" --executor chemical.cf22d --version 1 --input geometry=input.xyz --output prepared/cf22d.json -- --task opt-sp --basis def2-tzvp --charge 0 --multiplicity 1 --threads 8 --memory-mb 8000
```

Start the prepared request with `job_start`, then submit and collect the Job. The result contains `results/result.json`, `results/geometry.xyz`, task output, units, convergence fields, and raw provenance. Use `chemical.cf22d-doctor@1` when the PySCF/CF22D environment needs diagnosis.

## Practical method use

Use CF22D for consistent screening and geometry refinement when its basis, state, and convergence settings are controlled. For TS work, provide a chemically constructed candidate from `reaction-mechanism`, run the TS task, and send the output to `validation-energetics`. For barriers or free energies, pair compatible CF22D energies with frequencies and pass the collected results to `validation-energetics`.

The detailed task schema and artifact names are in [CF22D workflow](references/cf22d_workflow.md), [environment diagnosis](references/environment_doctor.md), and the shared [runner result contract](../validation-energetics/references/runner_results.md).

## Scientific interpretation

The shortcut tasks produce `ts_diagnostics` with `scientific_validation: not_assessed`.
One imaginary frequency does not establish stationarity. RMSD differences do not
establish reaction connectivity or mapped endpoint identity; differing energies
do not make identical geometries different products. Use the stationary, mode,
and IRC evidence checks in `validation-energetics` with declared reactant/product
materials, electronic state and atom mapping. Compare E and G separately, and
require compatible temperature and standard state before interpreting barriers.

`opt_freq` and `ts_freq` include thermochemistry. TS thermo excludes the unstable
mode from the partition function; the imaginary mode remains in the frequency
evidence. Thermochemistry alone does not qualify a geometry as a minimum.

Set program memory (`--memory-mb`) and total Job memory (`--job-memory-mb`) explicitly
to choose the overhead budget. Program memory must not exceed the total; the
default reserve applies only when program memory is omitted. The preparation
receipt records `memory_policy` and `overhead_budget_mb`, not a peak RSS guarantee.
