"""Load the optional Qrun plugin directly; it is not part of the core wheel."""
import importlib.util
from pathlib import Path
import sys

path = Path(__file__).resolve().parents[2] / 'packs/qrun/scripts/qrun.py'
spec = importlib.util.spec_from_file_location('test_qrun_plugin', path)
qrun = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = qrun
spec.loader.exec_module(qrun)
