from __future__ import annotations

import pytest
import json
import shlex
import shutil
import sys
import venv
import runpy
from pathlib import Path

from research_agent.jobs.config_contract import binding_digest


@pytest.fixture(scope="session")
def _execution_target_template(tmp_path_factory):
    """Build and probe the fixture venv once per session; tests clone it locally."""

    root = tmp_path_factory.mktemp("exec-target-template")
    conda = root / "fixture-conda"
    prefix = root / "target-python"
    venv.EnvBuilder(with_pip=False, symlinks=True).create(prefix)
    site = next(prefix.glob('lib/python*/site-packages'))
    # Wheel tests import scientific dependencies from the base and CoRAgent from
    # the overlay. Keep both installed package directories in this test target.
    packages = [path for path in sys.path if Path(path).name in {'site-packages', 'dist-packages'}]
    (site / 'fixture-packages.pth').write_text('\n'.join(packages) + '\n')
    lock = root / "fixture.lock"
    checksum = 'a' * 64
    lock_text = '@EXPLICIT\nhttps://fixture.invalid/python.conda#' + checksum + '\n'
    lock.write_text(lock_text)
    metadata = prefix / 'conda-meta'
    metadata.mkdir()
    (metadata / 'python-3.11-fixture.json').write_text(json.dumps({'fn': 'python.conda', 'sha256': checksum}))
    # Target probes read prefix records directly; any Conda listing is a regression.
    conda.write_text("#!/bin/sh\nset -eu\nif [ \"$1\" = list ]; then exit 97; else shift 5; exec "
                    + shlex.quote(str(prefix / 'bin/python')) + ' "$@"; fi\n')
    conda.chmod(0o700)
    install = runpy.run_path(str(Path(__file__).resolve().parents[2] / 'packaging/coragent_packaging/installer/install_job_environment.py'))['install']
    receipt = install({'manager': 'conda', 'conda_executable': str(conda), 'prefix': str(prefix), 'lock_ref': str(lock)}, adopt=True)
    return {'prefix': prefix, 'lock_text': lock_text, 'receipt': receipt}


@pytest.fixture(autouse=True)
def execution_target_fixture(tmp_path, monkeypatch, _execution_target_template):
    """Give unit tests an explicit local environment without production fallbacks."""

    config = tmp_path / "job.toml"
    conda = tmp_path / "fixture-conda"
    prefix = tmp_path / "target-python"
    lock = tmp_path / "fixture.lock"
    shutil.copytree(_execution_target_template['prefix'], prefix, symlinks=True)
    lock.write_text(_execution_target_template['lock_text'])
    conda.write_text("#!/bin/sh\nset -eu\nif [ \"$1\" = list ]; then exit 97; else shift 5; exec "
                    + shlex.quote(str(prefix / 'bin/python')) + ' "$@"; fi\n')
    conda.chmod(0o700)
    binding = {'manager': 'conda', 'conda_executable': str(conda), 'prefix': str(prefix), 'lock_ref': str(lock)}
    template_receipt = _execution_target_template['receipt']
    receipt = {
        **template_receipt,
        'binding_sha256': binding_digest(binding),
        'python': {**template_receipt['python'], 'prefix': str(prefix.resolve())},
    }
    (prefix / 'coragent-environment.json').write_text(json.dumps(receipt, indent=2) + '\n')
    config.write_text(
        '[execution]\nschema_version = 2\ndefault_platform = "local"\n\n[execution.platforms.local]\ndefault_scheduler = "main"\nschedulers.main.executor = "qrun"\nschedulers.main.handler = ["qrun", "handler"]\ntransport = "local"\nstorage.work_root = "/fixture/qrun/jobs"\nsubmission = {resources = {cpus = 1, memory_mb = 512}}\n\n[execution.platforms.local.bindings.validation]\n[execution.platforms.local.bindings.validation.python]\nmanager = "conda"\nconda_executable = CONDA_PATH\nprefix = PYTHON_PREFIX\nlock_ref = LOCK_PATH\n\n[execution.platforms.local.bindings.structure.python]\nmanager = "conda"\nconda_executable = CONDA_PATH\nprefix = PYTHON_PREFIX\nlock_ref = LOCK_PATH\n\n[execution.platforms.local.bindings.gaussian]\ncommand = "g16"\n\n[execution.platforms.local.bindings.xtb]\ncommand = "xtb"\n\n[execution.platforms.local.bindings.crest]\ncommand = "crest"\n\n[execution.platforms.local.bindings.ase_neb_xtb]\ncommand = "xtb"\n'.replace("CONDA_PATH", json.dumps(str(conda))).replace("PYTHON_PREFIX", json.dumps(str(prefix)))
        .replace("LOCK_PATH", json.dumps(str(lock))),
        encoding="utf-8",
    )
    monkeypatch.setenv("CORAGENT_JOB_CONFIG", str(config))


@pytest.fixture
def mock_environment_probe(monkeypatch):
    """Routing-only tests use nonexistent hosts; guard behavior has real tests."""
    import importlib
    from research_agent.jobs.config_contract import binding_digest
    # Load every module that holds an alias before replacing the original.
    # Otherwise a lazy import can retain the fake after monkeypatch teardown.
    modules = [importlib.import_module(name) for name in (
        'research_agent.jobs.environment',
        'research_agent.application.executors',
        'research_agent.application.execution_environment',
        'research_agent.application.environment_check',
    )]
    def probe(settings, selected, requirements):
        observation = {"files": {}, "python": {"fixture": "routing-only"}}
        return {"schema_version": "job-environment/1", "requirements": requirements,
                "observation": observation, "sha256": binding_digest(observation)}
    for module in modules:
        monkeypatch.setattr(module, 'probe_binding', probe)


@pytest.fixture(autouse=True)
def optional_source_plugins(monkeypatch):
    monkeypatch.setenv('CORAGENT_PLUGIN_DIRS', str(Path(__file__).resolve().parents[2] / 'packs'))
