"""Cleanup outcomes and public error summaries are runner contracts."""
import json
import subprocess
from types import SimpleNamespace

import pytest
from tools.test import runner


@pytest.mark.parametrize('record_status', ['running', 'failed', None])
def test_doctor_reports_failed_cleanup_for_every_stale_owner(tmp_path, monkeypatch, capsys, record_status):
    run = tmp_path / 'runs/stale'; run.mkdir(parents=True)
    (tmp_path / 'registry').mkdir()
    (run / 'services.json').write_text(json.dumps({'owner': {'pid': 999999}}))
    if record_status:
        (run / 'run.json').write_text(json.dumps({'status': record_status, 'socket_root': str(tmp_path / 's')}))
    monkeypatch.setattr(runner, 'alive', lambda _: False)
    monkeypatch.setattr(runner, 'audit', lambda: {})
    monkeypatch.setattr(runner.environment, 'dependency_paths', lambda *_: {})
    monkeypatch.setattr(runner.subprocess, 'run', lambda *_a, **_k: SimpleNamespace(returncode=0))
    monkeypatch.setattr(runner, 'reap', lambda _: {'status': 'failed'})
    from tools.test import units
    monkeypatch.setattr(units, 'cleanup_units', lambda _: {'status': 'passed'})
    assert runner.doctor(tmp_path) == 2
    assert json.loads(capsys.readouterr().out)['cleanup'] == 'failed'


def test_prepare_failure_does_not_print_private_log_content(tmp_path, monkeypatch, capsys):
    (tmp_path / 'registry').mkdir()
    (tmp_path / 'registry/prepare-python-fixture.log').write_text('Error: secret-fixture-value\n')
    monkeypatch.setattr(runner.environment, 'configure_paths', lambda _: None)
    monkeypatch.setattr(runner, 'prepare_toolchain', lambda _: None)
    monkeypatch.setattr(runner.environment, 'dependency_paths', lambda *_: {'python': tmp_path / 'deps/python'})
    def fail(*_): raise subprocess.CalledProcessError(7, ['conda', 'create'])
    monkeypatch.setattr(runner.environment, 'prepare', fail)
    assert runner.main(['prepare', '--env-root', str(tmp_path), '--components', 'python', '--job-profiles', '']) != 0
    output = capsys.readouterr().out
    assert 'secret-fixture-value' not in output
    assert json.loads(output)['returncode'] == 7


def test_tool_changes_select_all_deterministic_suites(monkeypatch):
    import argparse
    monkeypatch.setattr(runner, 'changes', lambda _: ['tools/generate_contracts.py'])
    selected, _ = runner.select(argparse.Namespace(command='check', files=None, scope=None, changed=True, base=None))
    assert selected == runner.DETERMINISTIC
