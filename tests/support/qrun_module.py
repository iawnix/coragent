"""Load the optional Qrun plugin directly; it is not part of the core wheel."""
import importlib.util
import os
from pathlib import Path
import sys

path = Path(os.environ['CORAGENT_TEST_QRUN_SCRIPT']) if os.environ.get('CORAGENT_TEST_QRUN_SCRIPT') else Path(__file__).resolve().parents[2] / 'packs/qrun/scripts/qrun.py'
spec = importlib.util.spec_from_file_location('test_qrun_plugin', path)
qrun = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = qrun
spec.loader.exec_module(qrun)
