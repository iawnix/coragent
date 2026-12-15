"""Command-line entrypoint for general PySCF workflows (arbitrary DFT functionals)."""
from __future__ import annotations

import importlib.util
from pathlib import Path
import sys

_CF22D_DIR = Path(__file__).resolve().parents[1] / "cf22d"
_cf22d_str = str(_CF22D_DIR)
if _cf22d_str in sys.path:
    sys.path.remove(_cf22d_str)
sys.path.insert(0, _cf22d_str)


def _load_shared_run():
    name = "_coragent_pyscf_shared_run"
    run_path = _CF22D_DIR / "run.py"
    spec = importlib.util.spec_from_file_location(name, run_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load shared PySCF runner from {run_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def build_parser():
    return _load_shared_run().build_parser(allow_any_xc=True)


def main(argv: list[str] | None = None) -> int:
    return _load_shared_run().run_workflow(argv, allow_any_xc=True, entrypoint=__file__)


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = ["build_parser", "main"]
