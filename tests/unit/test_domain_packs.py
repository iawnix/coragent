"""Tests for optional, self-contained CoRAgent Domain Packs (coragent-domain-pack/1)."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tarfile

import pytest

from research_agent.application.execution_catalog import installed_catalogs
from research_agent.bootstrap.name_resolver_config import parse_config
from research_agent.foundation.packs import PACK_DIRS_ENV, discover_packs, verify_pack
from coragent_packaging.installer import _job_install, _packs, install_wizard


ROOT = Path(__file__).resolve().parents[2]


def _make_sample_pack(base: Path, *, pack_id: str = "demo-pack", skill_name: str = "demo-skill") -> Path:
    pack = base / pack_id
    skill_dir = pack / skill_name
    skill_dir.mkdir(parents=True)
    skill_md = skill_dir / "SKILL.md"
    skill_md.write_text(
        f"---\nname: {skill_name}\ndescription: Sample optional domain pack skill for testing.\n---\n# Demo\n",
        encoding="utf-8",
    )
    manifest = {
        "schema_version": "coragent-domain-pack/1",
        "id": pack_id,
        "name": f"Sample Pack {pack_id}",
        "version": "1.0.0",
        "description": "Synthetic pack for tests",
        "skills": ["."],
        "execution": [],
        "environments": [],
        "resources": "resources.json",
    }
    (pack / "pack.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    files = {}
    for file_path in sorted(pack.rglob("*")):
        if file_path.is_file():
            rel = file_path.relative_to(pack).as_posix()
            files[rel] = "sha256:" + hashlib.sha256(file_path.read_bytes()).hexdigest()
    (pack / "resources.json").write_text(
        json.dumps({"schema_version": "coragent-resources/1", "files": files}, indent=2) + "\n",
        encoding="utf-8",
    )
    return pack


def test_core_runs_cleanly_without_any_domain_packs(monkeypatch, tmp_path: Path):
    monkeypatch.setenv(PACK_DIRS_ENV, "")
    assert discover_packs(package_root=ROOT) == []
    assert installed_catalogs(package_root=ROOT) == []
    assert _job_install.profiles(ROOT) == {}
    assert parse_config({}, package_root=ROOT) == {}
    with pytest.raises(ValueError, match="Domain Pack"):
        parse_config({"backends": {"pubchem": {"enabled": True}}}, package_root=ROOT)


def test_chemical_pack_is_valid_self_contained_domain_pack():
    pack = verify_pack(ROOT / "packs/chemical", verify_resources=True)
    assert pack["id"] == "chemical"
    assert len(pack["execution"]) == 1
    assert len(pack["environments"]) == 1
    assert pack["name_resolver_config"] is not None
    assert pack["name_resolver_config"].is_file()


def test_pack_install_list_remove_from_id_directory_and_archive(tmp_path: Path, monkeypatch):
    install_root = tmp_path / "coragent-install"
    install_root.mkdir()
    monkeypatch.delenv(PACK_DIRS_ENV, raising=False)
    monkeypatch.setenv("CORAGENT_INSTALL_ROOT", str(install_root))

    # Fresh installation has zero packs by default
    assert _packs.list_packs(install_root) == []
    assert discover_packs(package_root=ROOT, install_root=install_root) == []
    assert installed_catalogs(package_root=ROOT, install_root=install_root) == []

    # Install bundled chemical pack by ID
    installed = _packs.install_pack(install_root, "chemical", source_root=ROOT)
    assert installed["id"] == "chemical"
    assert len(_packs.list_packs(install_root)) == 1
    assert len(installed_catalogs(package_root=ROOT, install_root=install_root)) == 1
    assert _job_install.profiles(ROOT, install_root=install_root)

    # Install an external standalone pack from a directory
    external_dir = _make_sample_pack(tmp_path / "external", pack_id="materials", skill_name="materials-guide")
    installed_ext = _packs.install_pack(install_root, str(external_dir))
    assert installed_ext["id"] == "materials"
    assert [p["id"] for p in _packs.list_packs(install_root)] == ["chemical", "materials"]

    # Install a pack from a .tar.gz archive
    archive_pack = _make_sample_pack(tmp_path / "archive-src", pack_id="bio", skill_name="bio-guide")
    archive_path = tmp_path / "bio-pack.tar.gz"
    with tarfile.open(archive_path, "w:gz") as tar:
        tar.add(archive_pack, arcname="bio")
    installed_arc = _packs.install_pack(install_root, str(archive_path))
    assert installed_arc["id"] == "bio"
    assert [p["id"] for p in _packs.list_packs(install_root)] == ["bio", "chemical", "materials"]

    # Tampered file inside installed pack is detected
    (install_root / "packs/bio/bio-guide/SKILL.md").write_text("tampered\n", encoding="utf-8")
    with pytest.raises(ValueError, match="digest mismatch"):
        discover_packs(package_root=ROOT, install_root=install_root)

    # Removal restores clean state
    removed = _packs.remove_pack(install_root, "bio")
    assert removed["removed"] is True
    assert [p["id"] for p in _packs.list_packs(install_root)] == ["chemical", "materials"]


def test_pack_rejects_symlinks_and_installer_defaults_to_core_only(tmp_path: Path):
    pack = _make_sample_pack(tmp_path / "sym-src", pack_id="sympack", skill_name="sym-skill")
    outside = tmp_path / "secret.txt"
    outside.write_text("secret\n", encoding="utf-8")
    (pack / "leak.txt").symlink_to(outside)
    with pytest.raises(ValueError, match="symlink"):
        verify_pack(pack, verify_resources=True)

    # Installer dry-run defaults to zero packs; --pack chemical opts in
    default_args = install_wizard.parse_args(
        ["--install-root", str(tmp_path / "inst"), "--non-interactive", "--yes", "--dry-run"],
        use_environment=False,
    )
    assert default_args.pack is None

    pack_args = install_wizard.parse_args(
        ["--install-root", str(tmp_path / "inst"), "--pack", "chemical", "--non-interactive", "--yes", "--dry-run"],
        use_environment=False,
    )
    assert pack_args.pack == ["chemical"]

    # CLI entrypoint: installer.py install pack list --install-root ...
    completed = subprocess.run(
        [sys.executable, "-B", str(ROOT / "packaging/coragent_packaging/installer/installer.py"),
         "install", "pack", "list", "--install-root", str(tmp_path / "inst"), "--json"],
        capture_output=True, text=True, check=True,
    )
    payload = json.loads(completed.stdout)
    assert payload["packs"] == []
