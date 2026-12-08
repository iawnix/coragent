# Candidate-generation script layout

The scripts are grouped by operation and execution role:

- `scripts/path/` prepares mapped endpoints, QST inputs and shared path contracts.
  Validation owns a separate IRC input preparer under `validation/scripts`; it does not import candidate-generation path code.
- `scripts/search/` orchestrates QST, bounded scans, gradient evidence, route recovery, and physical attempt diagnostics (`attempt_diagnostics.py`).
- [_shared/ts_geometry_primitives.py](../../../_shared/ts_geometry_primitives.py) provides pure-NumPy internal-coordinate placement, rigid fragment mounting, Kabsch docking, and center pyramidalization helpers for LLM-authored Code-as-Geometry task scripts.
- `scripts/backends/` adapts Gaussian and xTB calculators to the shared path
  contract; it does not define the scientific operation's scope.
- `scripts/neb/` owns the ASE/NEB calculator loop and its CLI.

Root-level forwarding scripts are removed. Jobs and executors must use the
categorized paths directly and include the corresponding module paths in their
staging closure.
