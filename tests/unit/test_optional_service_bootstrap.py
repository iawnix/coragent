"""Installer service contracts also work before third-party Python is installed."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

from coragent_packaging.installer.install_from_github import install_uninstaller


def test_recovery_bundle_contains_the_complete_stdlib_configuration_boundary(tmp_path):
    source = Path(__file__).resolve().parents[2]
    root = tmp_path / "installation"
    install_uninstaller(root, source)
    maintenance = root / "libexec/maintenance"
    env = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}
    script = """
import json, pathlib, sys
maintenance = pathlib.Path(sys.argv[1])
source = pathlib.Path(sys.argv[2])
sys.path[:0] = [str(maintenance / 'backend/src'), str(maintenance / 'packaging')]
from research_agent.integrations.email_config import parse_email_config
from research_agent.bootstrap.name_resolver_config import parse_config
from coragent_packaging.installer import _configuration
from coragent_packaging.installer.uninstall import parse_args
missing_pack_error = None
try:
    parse_config({'backends': {}}, package_root=maintenance)
except ValueError as exc:
    missing_pack_error = str(exc)
print(json.dumps({'email': parse_email_config({'enabled': False}),
                  'missing_pack_error': missing_pack_error,
                  'resolver': parse_config({'backends': {}}, package_root=source),
                  'has_locked_publication': hasattr(_configuration, 'locked_publication'),
                  'site_loaded': 'site' in sys.modules}))
"""
    result = subprocess.run([sys.executable, "-S", "-B", "-c", script, str(maintenance), str(source)],
                            cwd=tmp_path, env=env, capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["email"] == {"enabled": False}
    assert "Domain Pack" in (payload["missing_pack_error"] or "")
    assert payload["resolver"] == {"default_resolver": "auto", "backends": {}}
    assert payload["has_locked_publication"] is True
    assert payload["site_loaded"] is False
