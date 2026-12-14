---
name: pyscf
description: Run general PySCF DFT workflows (sp, opt, ts, freq, thermo, opt_freq_refine, ts_verify) across declared functionals and standalone PySCF API conventions.
---

# PySCF electronic-structure backend

[Chinese version](SKILL.zh-CN.md)

## Script routing

Select the executor in [Operation entrypoints](references/commands.md). Use `chemical.pyscf@1` when the target platform provides a registered `pyscf` binding and the chosen method is any PySCF/Libxc functional (such as `b3lyp`, `pbe0`, `m06-2x`, or `CF22D`). When a study is locked to CF22D, `chemical.cf22d@1` in the `cf22d` Skill enforces `xc=CF22D`.

When a target platform has no registered `pyscf` binding and a task submits a standalone PySCF script through direct `job_start`, follow [Standalone PySCF Python API conventions](references/standalone_api.md).

## Task vocabulary

`chemical.pyscf@1` shares the PySCF/geomeTRIC execution engine with `cf22d` and supports:
- `sp`, `opt`, `opt-sp`, `ts`, `freq`, `thermo`, `opt_freq`, `ts_freq`;
- closed-loop single-Job operators `opt_freq_refine` (displace along the lowest imaginary mode and re-optimize) and `ts_verify` (`ts_freq` plus `±` normal-mode endpoint `opt_freq` and unified `ts_diagnostics`).

`--xc` is required on `chemical.pyscf@1` so the functional is always declared explicitly. Optional flags include `--density-fit` (DF acceleration for SCF, gradients, and Hessians) and `--disp` (explicit dispersion tag such as `d3bj`, `d3zero`, or `d4`, requiring `pyscf-dispersion`).

## Typical request

```bash
"$CORAGENT_PYTHON" -m research_agent.application.executors --config "$CORAGENT_JOB_CONFIG" --executor chemical.pyscf --version 1 --input geometry=input.xyz --output prepared/pyscf.json -- --task opt-sp --xc b3lyp --basis def2-tzvp --charge 0 --multiplicity 1 --threads 8 --memory-mb 8000
```

Submit the prepared request with `job_start`, wait via `task_update(action="wait")`, and collect with `job_collect`. Output files (`results/result.json`, `results/geometry.xyz`, and per-step `pyscf.out`, `pyscf_result.json`, `pyscf_frequencies.json`, `pyscf_modes.json`, `pyscf_thermo.json`) follow the shared [runner result contract](../validation-energetics/references/runner_results.md).

## Scientific interpretation

- Optimizer convergence alone does not establish a minimum or first-order saddle point; evaluate analytic frequencies at the optimized geometry.
- `ts_verify` reports `ts_diagnostics` with `scientific_validation: not_assessed`; complete stationary, mode, connectivity, and atom-mapping checks in `validation-energetics`.
- Keep charge, multiplicity (`2S+1`, converted internally to PySCF `spin = 2S`), functional, basis, density fitting, dispersion, and grid level consistent across species before comparing energies or free energies.
