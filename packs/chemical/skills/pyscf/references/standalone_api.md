# Standalone PySCF Python API Conventions

[Chinese version](standalone_api.zh-CN.md)

Use these conventions when a target compute pool has no registered `pyscf` binding and a task submits a standalone PySCF Python script directly via `job_start`.

## 1. Optimization output and post-optimization SCF

`pyscf.geomopt.geometric_solver.kernel(mf, ...)` returns `(converged, opt_mol)`, where `opt_mol` is a new `Mole` object at the optimized coordinates; the input `mf` remains bound to the initial geometry. Build a fresh SCF object on `opt_mol` and converge `mf_opt.kernel()` before reporting energies or computing Hessians.

```python
from pyscf.geomopt.geometric_solver import kernel as geometric_kernel

converged, opt_mol = geometric_kernel(mf, maxsteps=150, transition=is_ts)
if not converged:
    raise RuntimeError("geometry optimization did not converge")

mf_opt = build_mf(opt_mol)
energy = mf_opt.kernel()
if not mf_opt.converged:
    raise RuntimeError("SCF at optimized geometry did not converge")
```

## 2. Analytic Hessian and harmonic frequency analysis

Compute the Hessian through the converged SCF instance (`mf_opt.Hessian().kernel()`), which produces a tensor of shape `(natm, natm, 3, 3)`. Pass `(opt_mol, hess, imaginary_freq=False)` to `pyscf.hessian.thermo.harmonic_analysis` so frequencies are returned as JSON-serializable signed real wavenumbers (negative values for imaginary modes) alongside vibrational normal modes `norm_mode`.

```python
from pyscf.hessian import thermo

hess = mf_opt.Hessian().kernel()
freq = thermo.harmonic_analysis(opt_mol, hess, imaginary_freq=False)
wavenumbers = [float(v) for v in freq["freq_wavenumber"]]
```

## 3. Coordinates and normal-mode displacements

Use `opt_mol.atom_coords(unit="Angstrom")` to export coordinates directly in angstroms. For endpoint relaxation from a saddle candidate, displace along the selected imaginary normal mode `freq["norm_mode"][idx]` (shape `(natm, 3)`) scaled to a bounded atomic step (typically `0.10–0.20 Å`) in both `+` and `-` directions, then optimize each displaced geometry as a minimum (`transition=False`).

## 4. Script verification and staged outputs

Validate a newly written script end-to-end on a minimal test input (tiny basis and small step limit) before launching an expensive production Job. Persist intermediate geometries (such as an optimized structure) to output files immediately after each stage so subsequent frequency or endpoint steps can resume directly from saved geometries.
