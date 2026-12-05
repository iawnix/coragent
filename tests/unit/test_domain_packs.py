"""Tests for optional, self-contained CoRAgent Plugins (coragent-plugin/1)."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tarfile

import pytest

from research_agent.application.execution_catalog import installed_catalogs
from research_agent.bootstrap.layout import paths as app_paths
from research_agent.foundation.plugins import validate_plugin_config_section

def parse_config(value, **kwargs):
    return validate_plugin_config_section('name_resolver', value, plugin_id='chemical', **kwargs)

from research_agent.foundation.plugins import PLUGIN_DIRS_ENV, discover_plugins, verify_plugin
from coragent_packaging.installer import _job_install, _plugins, install_wizard


ROOT = Path(__file__).resolve().parents[2]


def _make_sample_pack(base: Path, *, pack_id: str = "demo-pack", skill_name: str = "demo-skill") -> Path:
    pack = base / pack_id
    skill_dir = pack / skill_name
    skill_dir.mkdir(parents=True)
    skill_md = skill_dir / "SKILL.md"
    skill_md.write_text(
        f"---\nname: {skill_name}\ndescription: Sample optional plugin skill for testing.\n---\n# Demo\n",
        encoding="utf-8",
    )
    manifest = {
        "schema_version": "coragent-plugin/1",
        "id": pack_id,
        "name": f"Sample Pack {pack_id}",
        "version": "1.0.0",
        "description": "Synthetic pack for tests",
        "skills": ["."],
        "execution": [],
        "environments": [],
        "resources": "resources.json",
    }
    (pack / "plugin.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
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
    monkeypatch.setenv(PLUGIN_DIRS_ENV, "")
    assert discover_plugins(package_root=ROOT) == []
    assert installed_catalogs(package_root=ROOT) == []
    assert _job_install.profiles(ROOT) == {}
    for value in ({}, {"backends": {"pubchem": {"enabled": True}}}):
        with pytest.raises(ValueError, match="Plugin"):
            parse_config(value, package_root=ROOT)


def test_chemical_pack_is_valid_self_contained_domain_pack():
    pack = verify_plugin(ROOT / "packs/chemical", verify_resources=True)
    assert pack["id"] == "chemical"
    assert len(pack["execution"]) == 1
    assert len(pack["environments"]) == 1
    section = pack["config_sections"]["name_resolver"]
    assert section["validator_path"].is_file()
    assert section["validator_sha256"] == pack["resources"][section["validator"]]
    assert section["generated_filename"] == "name-resolver.toml"


def test_pack_validator_runs_only_verified_bytes_and_rejects_removed_manifest_key(tmp_path: Path):
    from research_agent.foundation.plugins import validate_plugin_config_section
    pack = _make_sample_pack(tmp_path / "src", pack_id="materials", skill_name="materials-guide")
    manifest = json.loads((pack / "plugin.json").read_text())
    (pack / "cfg.py").write_text("def parse(value):\n    return {'ok': value}\n", encoding="utf-8")
    manifest["config_sections"] = {"materials_db": {"validator": "cfg.py", "validator_function": "parse"}}
    (pack / "plugin.json").write_text(json.dumps(manifest), encoding="utf-8")
    files = {p.relative_to(pack).as_posix(): "sha256:" + hashlib.sha256(p.read_bytes()).hexdigest()
             for p in sorted(pack.rglob("*")) if p.is_file() and p.name != "resources.json"}
    (pack / "resources.json").write_text(json.dumps({"schema_version": "coragent-resources/1", "files": files}))
    spec = verify_plugin(pack)["config_sections"]["materials_db"]
    assert spec["generated_filename"] == "materials_db.toml"
    assert validate_plugin_config_section("materials_db", 1, spec=spec) == {"ok": 1}
    # Swapping the validator after the integrity check must not execute the new bytes.
    (pack / "cfg.py").write_text("raise SystemExit('pwned')\n", encoding="utf-8")
    with pytest.raises(ValueError, match="changed since integrity check"):
        validate_plugin_config_section("materials_db", 1, spec=spec)
    manifest["name_resolver_config"] = "cfg.py"
    (pack / "plugin.json").write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ValueError, match="unsupported plugin manifest field"):
        verify_plugin(pack, verify_resources=False)


def test_pack_install_list_remove_from_id_directory_and_archive(tmp_path: Path, monkeypatch):
    install_root = tmp_path / "coragent-install"
    install_root.mkdir()
    monkeypatch.delenv(PLUGIN_DIRS_ENV, raising=False)
    monkeypatch.setenv("CORAGENT_INSTALL_ROOT", str(install_root))

    # Fresh installation has zero packs by default
    assert _plugins.list_plugins(install_root) == []
    assert discover_plugins(package_root=ROOT, install_root=install_root) == []
    assert installed_catalogs(package_root=ROOT, install_root=install_root) == []

    # Install bundled chemical pack by ID
    installed = _plugins.install_plugin(install_root, "chemical", source_root=ROOT)
    assert installed["id"] == "chemical"
    assert len(_plugins.list_plugins(install_root)) == 1
    assert len(installed_catalogs(package_root=ROOT, install_root=install_root)) == 1
    assert _job_install.profiles(ROOT, install_root=install_root)

    # Install an external standalone pack from a directory
    external_dir = _make_sample_pack(tmp_path / "external", pack_id="materials", skill_name="materials-guide")
    installed_ext = _plugins.install_plugin(install_root, str(external_dir))
    assert installed_ext["id"] == "materials"
    assert [p["id"] for p in _plugins.list_plugins(install_root)] == ["chemical", "materials"]

    # Install a pack from a .tar.gz archive
    archive_pack = _make_sample_pack(tmp_path / "archive-src", pack_id="bio", skill_name="bio-guide")
    archive_path = tmp_path / "bio-pack.tar.gz"
    with tarfile.open(archive_path, "w:gz") as tar:
        tar.add(archive_pack, arcname="bio")
    installed_arc = _plugins.install_plugin(install_root, str(archive_path))
    assert installed_arc["id"] == "bio"
    assert [p["id"] for p in _plugins.list_plugins(install_root)] == ["bio", "chemical", "materials"]

    # Tampered file inside installed pack is detected
    (Path(installed_arc["path"]) / "bio-guide/SKILL.md").write_text("tampered\n", encoding="utf-8")
    with pytest.raises(ValueError, match="digest mismatch"):
        discover_plugins(package_root=ROOT, install_root=install_root)

    # Removal restores clean state and drops generated config (may hold resolved secrets)
    generated = app_paths(install_root).generated / "plugins" / "bio"
    generated.mkdir(parents=True)
    (generated / "bio.toml").write_text("token = 'resolved-secret'\n", encoding="utf-8")
    assert _plugins.main(["remove", "bio", "--install-root", str(install_root), "--json"]) == 0
    assert not generated.exists()
    assert [p["id"] for p in _plugins.list_plugins(install_root)] == ["chemical", "materials"]


def test_pack_rejects_symlinks_and_installer_defaults_to_core_only(tmp_path: Path):
    pack = _make_sample_pack(tmp_path / "sym-src", pack_id="sympack", skill_name="sym-skill")
    outside = tmp_path / "secret.txt"
    outside.write_text("secret\n", encoding="utf-8")
    (pack / "leak.txt").symlink_to(outside)
    with pytest.raises(ValueError, match="symlink"):
        verify_plugin(pack, verify_resources=True)

    # Installer dry-run defaults to zero packs; --plugin chemical opts in
    default_args = install_wizard.parse_args(
        ["--install-root", str(tmp_path / "inst"), "--non-interactive", "--yes", "--dry-run"],
        use_environment=False,
    )
    assert default_args.plugin is None

    pack_args = install_wizard.parse_args(
        ["--install-root", str(tmp_path / "inst"), "--plugin", "chemical", "--non-interactive", "--yes", "--dry-run"],
        use_environment=False,
    )
    assert pack_args.plugin == ["chemical"]

    # CLI entrypoint: installer.py install pack list --install-root ...
    completed = subprocess.run(
        [sys.executable, "-B", str(ROOT / "packaging/coragent_packaging/installer/installer.py"),
         "install", "plugin", "list", "--install-root", str(tmp_path / "inst"), "--json"],
        capture_output=True, text=True, check=True,
    )
    payload = json.loads(completed.stdout)
    assert payload["plugins"] == []
