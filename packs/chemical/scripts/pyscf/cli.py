"""General PySCF argument contract delegating to the shared PySCF engine."""
from __future__ import annotations

import importlib.util
from pathlib import Path
import sys

_SHARED_CLI_PATH = Path(__file__).resolve().parents[1] / "cf22d" / "cli.py"


def _load_shared_cli():
    name = "_coragent_pyscf_shared_cli"
    spec = importlib.util.spec_from_file_location(name, _SHARED_CLI_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load shared PySCF CLI from {_SHARED_CLI_PATH}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def build_parser():
    return _load_shared_cli().build_parser(allow_any_xc=True)


def parse_arguments(argv=None):
    return _load_shared_cli().parse_arguments(argv, allow_any_xc=True)
