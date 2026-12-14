"""Regression tests for deployability, offline Pi runtime, migration/rebind, config, Web/Relay, and lightweight compute envs."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import urllib.request

import pytest
from jsonschema import Draft202012Validator

from coragent_packaging.build import wheel as wheel_module
from coragent_packaging.installer import _conda_repair
from coragent_packaging.manifests import _component_release, _suite
from coragent_packaging.pi import prepare as pi_prepare
from research_agent.bootstrap import layout as layout_module
from research_agent.bootstrap import migration
from research_agent.configuration.configuration import Configuration
from research_agent.jobs import config_contract, environment_probe
from tests.support.platforms import execution_config


ROOT = Path(__file__).resolve().parents[2]


def test_conda_pycache_repair_creates_missing_pyc_only(tmp_path: Path):
    pkg = tmp_path / "pkg-1.0"
    (pkg / "info").mkdir(parents=True)
    (pkg / "info/paths.json").write_text(json.dumps({
        "paths": [
            {"_path": "lib/python3.11/site-packages/__pycache__/mod.cpython-311.pyc"},
            {"_path": "lib/python3.11/site-packages/mod.py"},
        ]
    }))
    repaired = _conda_repair.repair_conda_pycache_entries(tmp_path)
    assert repaired == 1
    assert (pkg / "lib/python3.11/site-packages/__pycache__/mod.cpython-311.pyc").is_file()
    assert not (pkg / "lib/python3.11/site-packages/mod.py").exists()


def test_stdlib_wheel_fallback_matches_source_payload(tmp_path: Path):
    out = tmp_path / "wheels"
    out.mkdir()
    built = wheel_module._build_stdlib_wheel(ROOT, ROOT / "backend", out)
    descriptor = wheel_module.inspect_wheel(built)
    assert descriptor["name"] == "coragent"
    assert descriptor["payload_sha256"] == wheel_module.source_payload_sha256(ROOT)


def test_component_release_id_rejects_unprefixed_hex(tmp_path: Path):
    digest = "a" * 64
    manifest = {
        "schema_version": "coragent-release/1",
        "release_id": "0123456789abcdef",
        "package": {"name": "@iawnix/coragent", "version": "0.19.0"},
        "python_distribution": {
            "name": "coragent", "version": "0.19.0",
            "path": "python-dist/coragent-0.19.0-py3-none-any.whl",
            "sha256": digest, "size_bytes": 123, "payload_sha256": digest,
        },
        "archive": {"filename": "coragent-0123456789abcdef.tgz", "sha256": digest, "size_bytes": 456},
        "source": {"git_commit": "0" * 40, "dirty": False},
        "created_at_utc": "2026-01-01T00:00:00Z",
    }
    manifest_file = tmp_path / "coragent-release.json"
    manifest_file.write_text(json.dumps(manifest))
    with pytest.raises(_component_release.ComponentArchiveError, match="release_id"):
        _component_release.load_manifest(manifest_file)


def test_prebuilt_pi_runtime_pack_and_offline_extract(tmp_path: Path):
    pin = pi_prepare.pin()
    src = tmp_path / "pi-src"
    for rel in (
        "packages/durable/src/index.ts",
        "packages/durable/dist/index.js",
        "packages/tui/dist/index.js",
        "packages/coding-agent/dist/bundle/cli.js",
        "packages/ai/src/providers/data/manifest.json",
        "node_modules/ws/wrapper.mjs",
    ):
        target = src / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("// fixture\n")
    pi_prepare._write_prebuilt_marker(src)
    archive = tmp_path / "pi-runtime.tgz"
    meta = pi_prepare.pack_runtime_archive(src, archive)
    assert meta["commit"] == pin["commit"]
    assert archive.is_file()

    install_root = tmp_path / "install"
    install_root.mkdir(mode=0o700)
    installed = pi_prepare.install_from_archive(archive, install_root, expected_sha256=meta["sha256"])
    assert installed == install_root / "runtimes/pi" / pin["commit"]
    assert pi_prepare.is_prebuilt_runtime(installed)

    # Validate suite component schema accepts pi_runtime descriptor.
    components = {
        "agent": {
            "release_id": f"0.19.0-sha256-{'b' * 16}",
            "version": "0.19.0",
            "archive": {"path": f"components/agent/coragent-0.19.0-sha256-{'b' * 16}.tgz", "sha256": "b" * 64, "size_bytes": 10},
            "python_distribution": {
                "name": "coragent", "version": "0.19.0",
                "path": "python-dist/coragent-0.19.0-py3-none-any.whl",
                "sha256": "c" * 64, "size_bytes": 10, "payload_sha256": "d" * 64,
            },
            "source": {"git_commit": "0" * 40, "dirty": False},
        },
        "pi_runtime": {
            "commit": meta["commit"],
            "version": meta["version"],
            "archive": {
                "path": f"components/pi-runtime/pi-runtime-{meta['commit'][:16]}.tgz",
                "sha256": meta["sha256"],
                "size_bytes": meta["size_bytes"],
            },
        },
    }
    validated = _suite.validate_components(components)
    assert validated["pi_runtime"]["commit"] == pin["commit"]


def test_backup_rebind_and_gc_installation(tmp_path: Path, monkeypatch):
    install_root = tmp_path / "app"
    old_ws_root = tmp_path / "old-workspaces"
    new_ws_root = tmp_path / "new-workspaces"
    monkeypatch.delenv("CORAGENT_CONFIG", raising=False)
    layout = layout_module.paths(install_root)
    layout.initialize()

    # Seed workspace + catalog + Pi 1.4 session SQLite + meta.json under old path, then move directory.
    ws_dir = new_ws_root / "chem-1"
    ws_dir.mkdir(parents=True)
    old_ws_dir = old_ws_root / "chem-1"
    (ws_dir / "workspace_manifest.json").write_text(json.dumps({"workspace_id": "chem-1", "workspace_root": str(old_ws_dir)}))
    cat_dir = new_ws_root / ".coragent-catalog"
    cat_dir.mkdir(parents=True)
    (cat_dir / "workspaces.json").write_text(json.dumps({"workspaces": {"chem-1": {"workspace_id": "chem-1", "source_root": str(old_ws_dir)}}}))

    sess_dir = layout.sessions / "chem-1" / "sess-1"
    sess_dir.mkdir(parents=True)
    (sess_dir / "meta.json").write_text(json.dumps({"createdAt": 1700000000000, "cwd": str(old_ws_dir), "workspaceId": "chem-1"}))
    db_path = sess_dir / "session.sqlite"
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE docs (id TEXT, doc TEXT)")
    conn.execute("INSERT INTO docs VALUES (?, ?)", ("pi.agent", json.dumps({"cwd": str(old_ws_dir)})))
    conn.commit()
    conn.close()

    # Backup before rebind.
    bkp = migration.backup_installation(install_root, output_dir=tmp_path / "bkp-1")
    assert bkp["ok"] is True and bkp["sessions_count"] == 1
    assert (tmp_path / "bkp-1/backup-manifest.json").is_file()

    # Rebind to new workspace root.
    rebound = migration.rebind_installation(install_root, new_workspace_root=new_ws_root, old_workspace_root=old_ws_root)
    assert rebound["ok"] is True
    assert json.loads((ws_dir / "workspace_manifest.json").read_text())["workspace_root"] == str(ws_dir.resolve())
    assert json.loads((cat_dir / "workspaces.json").read_text())["workspaces"]["chem-1"]["source_root"] == str(ws_dir.resolve())
    assert json.loads((sess_dir / "meta.json").read_text())["cwd"] == str(ws_dir.resolve())
    conn2 = sqlite3.connect(str(db_path))
    doc_text = conn2.execute("SELECT doc FROM docs WHERE id='pi.agent'").fetchone()[0]
    conn2.close()
    assert json.loads(doc_text)["cwd"] == str(ws_dir.resolve())

    # GC removes unreferenced read-only old releases while preserving current.
    rel_old = layout.releases / "0.18.0-old"
    rel_cur = layout.releases / "0.19.0-cur"
    for r in (rel_old, rel_cur):
        (r / "agent").mkdir(parents=True)
        (r / "agent/file.txt").write_text("data")
    rel_old.chmod(0o500)
    layout.current.symlink_to("releases/0.19.0-cur")
    gc_res = migration.gc_installation(install_root, keep_releases=1)
    assert gc_res["removed_releases"] == ["0.18.0-old"]
    assert not rel_old.exists() and rel_cur.exists()


def test_config_plaintext_secret_permission_and_settings_projection(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("CORAGENT_CONFIG", raising=False)
    root = tmp_path / "app"
    layout = layout_module.paths(root).initialize()
    cfg = layout.config_file
    cfg.write_text(
        'schema_version = 1\n'
        '[models]\n'
        'default_provider = "demo"\n'
        'default_model = "demo-model"\n'
        '[models.providers.demo]\n'
        'apiKey = "sk-plaintext-secret"\n'
        '[runtime]\n'
        'http_proxy = "http://127.0.0.1:7890"\n'
    )
    cfg.chmod(0o644)
    with pytest.raises(ValueError, match="mode 0600"):
        Configuration(cfg).read()
    cfg.chmod(0o600)
    layout.materialize()
    settings = json.loads((layout.pi_config / "settings.json").read_text())
    assert settings["defaultProvider"] == "demo"
    assert settings["defaultModel"] == "demo-model"
    assert settings["httpProxy"] == "http://127.0.0.1:7890"
    models = json.loads((layout.pi_config / "models.json").read_text())
    assert "default_provider" not in models
    report = layout_module.inspect_installation(root)
    assert report["paths"]["software_root"] == str(root.resolve())


def test_lightweight_requirements_python_binding_schema_and_probe():
    custom_py = {"manager": "custom", "executable": str(Path(sys.executable).resolve()), "verification": "requirements"}
    document = {"execution": execution_config("cluster", {
        "cluster": {'handler': ['qrun', 'handler'],
            "executor": "qrun", "transport": "local", "work_root": "/srv/jobs",
            "bindings": {"custom_sci": {"python": custom_py}},
        }
    })}
    Draft202012Validator(config_contract.job_config_schema()).validate(document)
    validated = config_contract.validate_job_config(document)
    binding = validated["targets"]["cluster/main"]["backends"]["custom_sci"]["python"]
    assert config_contract.python_command(binding)[-1] == custom_py["executable"]
    observed = environment_probe.inspect_python(binding, {"imports": ["json", "math"]}, require_receipt=True)
    assert observed["verification"] == "requirements"
    assert observed["receipt_sha256"] is None
    assert observed["lock_sha256"] is None
    with pytest.raises(environment_probe.EnvironmentMismatch, match="environment_dependency_missing"):
        environment_probe.inspect_python(binding, {"imports": ["nonexistent_module_xyz_123"]}, require_receipt=True)


def test_web_health_exempt_from_auth_and_base_path(tmp_path: Path):
    sys.path.insert(0, str(ROOT / "apps/web"))
    from coragent_web.server import create_server

    class FakeProvider:
        def request(self, action, **_kwargs):
            return {"ok": True, "action": action}

    server = create_server("127.0.0.1", 0, tmp_path, provider=FakeProvider(), auth_token="secret_token_123", base_path="/coragent")
    port = server.server_address[1]
    import threading
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        # Healthcheck works without Bearer token under base_path.
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/coragent/api/health", timeout=5) as resp:
            assert resp.status == 200
            assert json.loads(resp.read())["ok"] is True
        # Protected route still requires Bearer token.
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/coragent/api/workspaces", timeout=5)
        assert exc.value.code == 401
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/coragent/api/workspaces",
            headers={"Authorization": "Bearer secret_token_123"},
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            assert resp.status == 200
            assert json.loads(resp.read())["action"] == "catalog"
    finally:
        server.shutdown()
        server.server_close()


def test_relay_ipv6_loopback_and_host_management_cli(tmp_path: Path):
    db = tmp_path / "relay.db"
    # Verify IPv6 loopback URL is handled properly in server.mjs (Node URL.hostname returns "[::1]").
    server_src = (ROOT / "apps/relay/server.mjs").read_text(encoding="utf-8")
    assert '"[::1]"' in server_src
    # Test RelayStore host management (enroll, list, rotate, revoke, prune) directly with stdlib node:sqlite.
    store_script = (
        f"import {{ RelayStore }} from {json.dumps(str(ROOT / 'apps/relay/store.mjs'))}; "
        f"const store = new RelayStore({json.dumps(str(db))}); "
        "const enr = store.createEnrollment({ ttlSeconds: 600 }); "
        "const hostId = '11111111-1111-4111-8111-111111111111'; "
        "const redeemed = store.redeemEnrollment({ code: enr.code, hostId, name: 'demo-host' }); "
        "const hosts = store.listHosts(); "
        "const rotated = store.rotateHostToken(hostId); "
        "const revoked = store.revokeHost(hostId); "
        "const pruned = store.prune(); "
        "store.close(); "
        "console.log(JSON.stringify({ hosts, rotated: Boolean(rotated.hostToken && rotated.hostToken !== redeemed.hostToken), revoked, pruned }));"
    )
    out = subprocess.check_output(["node", "--input-type=module", "-e", store_script], text=True)
    result = json.loads(out)
    assert len(result["hosts"]) == 1 and result["hosts"][0]["name"] == "demo-host"
    assert result["rotated"] is True
    assert result["revoked"]["revoked"] is True
    assert result["pruned"]["expiredEnrollments"] == 1
