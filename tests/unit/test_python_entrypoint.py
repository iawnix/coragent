"""Core staged entrypoint diagnostics remain distinct from environment probes."""

import json
from pathlib import Path
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[2]
LAUNCHER = ROOT / 'backend/src/research_agent/jobs/python_entrypoint.py'


def test_nonzero_entrypoint_exit_is_marked_after_probe(tmp_path):
    (tmp_path / 'tool.py').write_text('raise SystemExit(7)\n')
    run = subprocess.run(
        [sys.executable, '-I', '-S', str(LAUNCHER), '[]', 'tool.py'],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=10,
    )

    assert run.returncode == 7
    assert json.loads(run.stderr) == {
        'schema_version': 'entrypoint-exit/1',
        'stage': 'entrypoint_execution',
        'exit_code': 7,
    }
