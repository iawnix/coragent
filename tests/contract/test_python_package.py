from __future__ import annotations

import json
import importlib.util
import os
import subprocess
import shutil
import sys
import tomllib
import zipfile
from pathlib import Path
import pytest

import research_agent

from coragent_packaging.build.check_package import (
    PACKAGE_VERSION,
    validate_python_project,
    validate_version_surfaces,
)
from coragent_packaging.build.wheel import build_wheel
from coragent_packaging.manifests._wheel import inspect_wheel, source_payload_sha256 as wheel_source_payload_sha256
from research_agent.bootstrap.env import python_payload_sha256


ROOT = Path(__file__).resolve().parents[2]


def test_runtime_resources_resolve_to_the_captured_package() -> None:
    from research_agent.bootstrap.env import resolve_package_root

    # Installed Python lives in a separate wheel overlay. Resource discovery
    # must still use this snapshot, not a coincidental ancestor checkout.
    assert resolve_package_root() == ROOT


def test_python_distribution_metadata_matches_pi_release() -> None:
    project = tomllib.loads((ROOT / "backend/pyproject.toml").read_text(encoding="utf-8"))
    package = json.loads((ROOT / "package.json").read_text(encoding="utf-8"))

    validate_python_project()
    validate_version_surfaces()
    assert project["project"]["name"] == "coragent"
    assert project["tool"]["setuptools"]["package-dir"] == {"": "src"}
    assert research_agent.__version__ == package["version"] == PACKAGE_VERSION


def test_python_payload_digest_covers_code_and_runtime_data() -> None:
    original = python_payload_sha256(ROOT)
    expected_paths = {
        "backend/src/research_agent/application/__init__.py",
        "backend/src/research_agent/application/execution.py",
        "backend/src/research_agent/foundation/path_safety.py",
        "backend/src/research_agent/application/command_catalog.json",
        "backend/src/research_agent/artifacts/__init__.py",
        "backend/src/research_agent/jobs/manager.py",
        "backend/src/research_agent/research/nodes.py",
        "backend/src/research_agent/foundation/protocol.json",
        "backend/src/research_agent/research/operational_ids.py",
        "backend/src/research_agent/artifacts/registry.py",
    }

    assert all((ROOT / path).is_file() for path in expected_paths)
    assert len(original) == 64
    assert wheel_source_payload_sha256(ROOT) == original


@pytest.mark.skipif(importlib.util.find_spec('setuptools') is None or importlib.util.find_spec('setuptools.build_meta') is None,
                    reason='local test environment lacks setuptools build backend')
def test_wheel_build_uses_a_temporary_source_copy(tmp_path: Path) -> None:
    # Other shards may create/remove temporary directories in the shared
    # snapshot. Observe only this build's own source tree, so a recursive scan
    # cannot race with another test's cleanup (or attribute its files to us).
    source = tmp_path / "source"
    shutil.copytree(ROOT / "backend", source / "backend",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.egg-info"))
    shutil.copy2(ROOT / "package.json", source / "package.json")
    before = sorted(path.relative_to(source).as_posix() for path in source.rglob("*.egg-info"))

    descriptor = build_wheel(source, tmp_path / "wheel")
    repeated = build_wheel(source, tmp_path / "wheel-repeated")

    wheel = tmp_path / "wheel" / descriptor["filename"]
    assert descriptor == inspect_wheel(wheel)
    assert descriptor["name"] == "coragent"
    assert descriptor["version"] == PACKAGE_VERSION
    assert descriptor["payload_sha256"] == python_payload_sha256(source) == python_payload_sha256(ROOT)
    assert repeated == descriptor
    assert sorted(path.relative_to(source).as_posix() for path in source.rglob("*.egg-info")) == before
    with zipfile.ZipFile(wheel) as archive:
        names = set(archive.namelist())
    assert not any(name.startswith(("research_compute/", "research_agent_provider_runtime/")) for name in names)
    assert not {"research_agent.research/model.py", "research_agent.research/decisions.py", "research_agent.research/evidence.py"} & names


@pytest.mark.skipif(importlib.util.find_spec('setuptools') is None or importlib.util.find_spec('setuptools.build_meta') is None,
                    reason='local test environment lacks setuptools build backend')
def test_built_wheel_installs_as_a_self_contained_kernel(tmp_path: Path) -> None:
    descriptor = build_wheel(ROOT, tmp_path / "wheel")
    wheel = tmp_path / "wheel" / descriptor["filename"]
    site = tmp_path / "site"
    installed = subprocess.run(
        [
            sys.executable,
            "-m",
            "pip",
            "install",
            "--disable-pip-version-check",
            "--no-deps",
            "--no-cache-dir",
            "--target",
            str(site),
            str(wheel),
        ],
        cwd=tmp_path,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    assert installed.returncode == 0, installed.stderr

    probe = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import importlib.metadata,json; from pathlib import Path; import research_agent.application,research_agent.research; "
                "root=Path(research_agent.application.__file__).resolve().parent; state=Path(research_agent.research.__file__).resolve().parent; "
                "from research_agent.research.operational_ids import allocate_id; "
                "print(json.dumps({'version': importlib.metadata.version('coragent'), "
                "'operations_schema': (state/'nodes.py').is_file(), "
                "'retired_model_export': hasattr(research_agent.research, 'ResearchMap'), "
                "'research_agent.research': (state/'nodes.py').is_file(), "
                "'web': False}))"
            ),
        ],
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(site), "PYTHONNOUSERSITE": "1"},
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    assert probe.returncode == 0, probe.stderr
    assert json.loads(probe.stdout) == {
        "version": PACKAGE_VERSION,
        "operations_schema": True,
        "retired_model_export": False,
        "research_agent.research": True,
        "web": False,
    }


def test_release_candidate_wheel_uses_normalized_distribution_version(tmp_path):
    import shutil
    source = tmp_path / 'source'; source.mkdir()
    shutil.copytree(ROOT / 'backend', source / 'backend', ignore=shutil.ignore_patterns('__pycache__', '*.egg-info'))
    package = json.loads((ROOT / 'package.json').read_text()); package['version'] = '0.19.0-rc.1'
    (source / 'package.json').write_text(json.dumps(package))
    (source / 'backend/src/research_agent/_version.py').write_text('__version__ = "0.19.0rc1"\n')
    descriptor = build_wheel(source, tmp_path / 'rc-wheel')
    assert descriptor['version'] == '0.19.0rc1'
    assert inspect_wheel(tmp_path / 'rc-wheel' / descriptor['filename']) == descriptor
