"""Tests for decoupled Qrun CLI, compute CLI, --core-only, and generic Domain Pack config_sections."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import sys

import pytest

from research_agent.bootstrap.layout import paths as app_paths
from research_agent.foundation.packs import (
    PACK_DIRS_ENV,
    discover_pack_config_sections,
    validate_pack_config_section,
)
from coragent_packaging.installer import (
    _job_install,
    install_compute,
    install_qrun,
    install_wizard,
)

ROOT = Path(__file__).resolve().parents[2]
INSTALLER_CLI = ROOT / "packaging/coragent_packaging/installer/installer.py"


def _make_pack_with_config_section(base: Path) -> Path:
    pack = base / "materials"
    (pack / "guide").mkdir(parents=True)
    (pack / "scripts").mkdir(parents=True)
    (pack / "guide/SKILL.md").write_text(
        "---\nname: materials-guide\ndescription: Synthetic materials pack for testing config sections.\n---\n# Guide\n",
        encoding="utf-8",
    )
    (pack / "scripts/cfg.py").write_text(
        "def parse_materials_cfg(value):\n"
        "    if not isinstance(value, dict) or value.get('endpoint') == 'bad':\n"
        "        raise ValueError('invalid materials endpoint')\n"
        "    return value\n",
        encoding="utf-8",
    )
    manifest = {
        "schema_version": "coragent-domain-pack/1",
        "id": "materials",
        "name": "Materials Pack",
        "version": "1.0.0",
        "skills": ["."],
        "execution": [],
        "environments": [],
        "config_sections": {
            "materials_db": {
                "validator": "scripts/cfg.py",
                "validator_function": "parse_materials_cfg",
                "generated_filename": "materials-db.toml",
                "env_var": "CORAGENT_MATERIALS_DB_CONFIG",
                "inject_backends": ["dft_prep"],
                "remote_cache_subdir": "cache/materials-db",
            }
        },
        "resources": "resources.json",
    }
    (pack / "pack.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    files = {}
    for path in sorted(pack.rglob("*")):
        if path.is_file():
            rel = path.relative_to(pack).as_posix()
            files[rel] = "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()
    (pack / "resources.json").write_text(
        json.dumps({"schema_version": "coragent-resources/1", "files": files}, indent=2) + "\n",
        encoding="utf-8",
    )
    return pack


def test_generic_pack_config_section_validation_and_dynamic_env_injection(tmp_path: Path, monkeypatch):
    pack = _make_pack_with_config_section(tmp_path / "packs")
    monkeypatch.setenv(PACK_DIRS_ENV, str(pack))

    sections = discover_pack_config_sections(package_root=ROOT)
    assert "materials_db" in sections
    assert sections["materials_db"]["env_var"] == "CORAGENT_MATERIALS_DB_CONFIG"
    assert sections["materials_db"]["inject_backends"] == ["dft_prep"]

    assert validate_pack_config_section("materials_db", {"endpoint": "https://db.local"}, package_root=ROOT) == {
        "endpoint": "https://db.local"
    }
    with pytest.raises(ValueError, match="invalid materials endpoint"):
        validate_pack_config_section("materials_db", {"endpoint": "bad"}, package_root=ROOT)

    # Generic [packs.<pack_id>] table in config.toml drives dynamic env injection in _job_install.plan()
    install_root = tmp_path / "inst"
    layout = app_paths(install_root).initialize()
    layout.configuration.update(packs={"materials": {"materials_db": {"endpoint": "https://db.local"}}})
    job_toml = tmp_path / "job.toml"
    job_toml.write_text(
        '[execution]\nschema_version = 2\ndefault_platform = "local"\n'
        '[execution.platforms.local]\ndefault_scheduler = "main"\nschedulers.main.executor = "external"\n'
        'schedulers.main.handler = ["/bin/true"]\ntransport = "local"\nstorage.work_root = "/fixture/jobs"\n'
        'submission = {resources = {cpus = 1, memory_mb = 512}}\n'
        '[execution.platforms.local.bindings.dft_prep]\ncommand = "/usr/bin/true"\n',
        encoding="utf-8",
    )
    args = install_wizard.parse_args(
        ["--install-root", str(install_root), "--job-config", str(job_toml), "--pack", str(pack), "--core-only"],
        use_environment=False,
    )
    plan = _job_install.plan(args, ROOT)
    env = plan["settings"]["targets"]["local/main"]["backends"]["dft_prep"]["environment"]
    assert env["CORAGENT_MATERIALS_DB_CONFIG"].endswith("generated/packs/materials/materials-db.toml")


def test_qrun_cli_export_status_and_standalone_dry_run(tmp_path: Path):
    exported = tmp_path / "bin" / "qrun"
    completed = subprocess.run(
        [sys.executable, "-B", str(INSTALLER_CLI), "install", "qrun", "export", "--output", str(exported), "--json"],
        capture_output=True, text=True, check=True,
    )
    info = json.loads(completed.stdout)
    assert info["ok"] is True
    assert exported.is_file()
    assert bool(exported.stat().st_mode & stat.S_IXUSR)
    assert info["sha256"] == "sha256:" + hashlib.sha256(exported.read_bytes()).hexdigest()

    # Exported standalone qrun runs --help cleanly with isolated stdlib Python (-I -S not needed, just -I)
    help_run = subprocess.run([sys.executable, "-I", str(exported), "--help"], capture_output=True, text=True, check=True)
    assert "qrun" in help_run.stdout.lower()

    # Standalone install dry-run needs zero CoRAgent installation
    standalone = subprocess.run(
        [
            sys.executable, "-B", str(INSTALLER_CLI), "install", "qrun", "install",
            "--standalone", "--state-dir", str(tmp_path / "qrun-state"),
            "--work-root", str(tmp_path / "work"),
            "--cpus", "4", "--memory-mb", "4096", "--dry-run", "--json",
        ],
        capture_output=True, text=True, check=True,
    )
    plan = json.loads(standalone.stdout)
    assert plan["dry_run"] is True and plan["mode"] == "standalone"
    assert plan["pool"]["cpus"] == 4 and plan["pool"]["memory_mb"] == 4096

    # Installation status works cleanly with zero managed pools
    inst_root = tmp_path / "inst"
    status_run = subprocess.run(
        [sys.executable, "-B", str(INSTALLER_CLI), "install", "qrun", "status", "--install-root", str(inst_root), "--json"],
        capture_output=True, text=True, check=True,
    )
    status = json.loads(status_run.stdout)
    assert status["pools"] == []


def test_compute_cli_prepare_dry_run_and_core_only_guard(tmp_path: Path):
    inst_root = tmp_path / "inst"
    job_toml = tmp_path / "job.toml"
    job_toml.write_text(
        '[execution]\nschema_version = 2\ndefault_platform = "local"\n'
        '[execution.platforms.local]\ndefault_scheduler = "main"\nschedulers.main.executor = "qrun"\n'
        'transport = "local"\nstorage.work_root = "/fixture/jobs"\n'
        'submission = {resources = {cpus = 1, memory_mb = 512}}\n'
        '[execution.platforms.local.bindings.xtb]\ncommand = "/usr/bin/xtb"\n',
        encoding="utf-8",
    )

    # compute prepare --dry-run plans environments without touching Qrun pools
    completed = subprocess.run(
        [
            sys.executable, "-B", str(INSTALLER_CLI), "install", "compute", "prepare",
            "--install-root", str(inst_root),
            "--job-config", str(job_toml),
            "--pack", "chemical",
            "--job-profile", "local/main:wrapper",
            "--dry-run", "--json",
        ],
        capture_output=True, text=True, check=True,
    )
    payload = json.loads(completed.stdout)
    assert payload["dry_run"] is True
    assert payload["action"] == "compute_prepare"
    assert payload["scientific_execution"]["qrun_pools"] == []
    assert len(payload["scientific_execution"]["environments"]) == 1
    assert payload["scientific_execution"]["environments"][0]["profile"] == "wrapper"

    # --core-only sets without_managed_qrun and rejects conflicting compute/qrun flags
    core_args = install_wizard.parse_args(
        ["--install-root", str(inst_root), "--core-only", "--non-interactive", "--yes", "--dry-run"],
        use_environment=False,
    )
    assert core_args.core_only is True and core_args.without_managed_qrun is True

    with pytest.raises(ValueError, match="--core-only cannot be combined"):
        install_wizard.parse_args(
            ["--install-root", str(inst_root), "--core-only", "--manage-qrun", "local/main"],
            use_environment=False,
        )
