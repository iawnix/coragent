"""Regression tests for Batch B: resource update/re-apply, Qrun SSH quoting, migration plugins, plugin gc & requires."""
from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from research_agent.bootstrap import migration
from research_agent.bootstrap.layout import paths as app_paths
from research_agent.foundation import plugin_sessions
from research_agent.foundation.plugin_manifest import portable_manifest
from research_agent.foundation.plugins import RESOURCES_SCHEMA
from coragent_packaging.installer import _plugin_resources as resources, _plugins

ROOT = Path(__file__).resolve().parents[2]


def _write_inventory(plugin_dir: Path) -> None:
    files = {}
    for path in sorted(plugin_dir.rglob("*")):
        if path.is_file() and path.name != "resources.json":
            rel = path.relative_to(plugin_dir).as_posix()
            files[rel] = "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()
    (plugin_dir / "resources.json").write_text(
        json.dumps({"schema_version": RESOURCES_SCHEMA, "files": files}, indent=2) + "\n",
        encoding="utf-8",
    )


def _install_provider(tmp_path: Path, root: Path, *, name: str = "prov", revision: str = "1", body: str | None = None) -> dict:
    src = tmp_path / f"{name}_{revision}"
    src.mkdir(parents=True)
    script = body or (
        "import json, sys\n"
        "from pathlib import Path\n"
        "req = json.load(sys.stdin)\n"
        "p = Path(req['spec']['path'])\n"
        "act = req['action']\n"
        "if act == 'plan':\n"
        "    if req['spec'].get('bad_plan'):\n"
        "        print(json.dumps({'schema_version':'coragent-resource-response/1','ok':False,'error':'plan rejected: invalid capacity'}))\n"
        "        raise SystemExit(2)\n"
        "elif act in {'apply', 'update'}:\n"
        "    p.write_text(json.dumps({'val': req['spec'].get('val', 1), 'rev': req['context']['plugin_digest']}))\n"
        "elif act == 'destroy':\n"
        "    if not req['spec'].get('retain'):\n"
        "        p.unlink(missing_ok=True)\n"
        "res = {'ready': p.exists() and act != 'destroy', 'removed': act == 'destroy', 'state_retained': bool(req['spec'].get('retain') and act == 'destroy'), 'rev': req['context']['plugin_digest'], 'val': req['spec'].get('val', 1)}\n"
        "print(json.dumps({'schema_version':'coragent-resource-response/1','ok':True,'result':res}))\n"
    )
    (src / "provider.py").write_text(script + f"# rev {revision}\n", encoding="utf-8")
    (src / "plugin.json").write_text(json.dumps(portable_manifest(
        name,
        version=f"{revision}.0.0",
        providers={"pool": {"command": ["{python}", "{plugin}/provider.py"]}},
    )), encoding="utf-8")
    _write_inventory(src)
    return _plugins.install_plugin(root, str(src))


def test_resource_update_reapply_after_destroy_and_error_detail(tmp_path: Path):
    root = tmp_path / "inst"
    v1 = _install_provider(tmp_path, root, name="prov", revision="1")
    target = tmp_path / "state_file"

    # Initial apply
    res1 = resources.operate(root, "apply", "pool", provider_id="prov.pool", spec={"path": str(target), "val": 1})
    assert res1["ready"] is True
    assert res1["rev"] == v1["digest"]

    # Upgrade provider plugin and update resource in place
    v2 = _install_provider(tmp_path, root, name="prov", revision="2")
    res2 = resources.operate(root, "update", "pool", spec={"path": str(target), "val": 2})
    assert res2["ready"] is True
    assert res2["rev"] == v2["digest"]
    assert res2["val"] == 2
    assert resources.registry(root)["instances"]["pool"]["plugin_digest"] == v2["digest"]

    # Failed plan surfaces provider error detail without mutating spec
    with pytest.raises(RuntimeError, match="plan rejected: invalid capacity"):
        resources.operate(root, "update", "pool", spec={"path": str(target), "val": 3, "bad_plan": True})
    assert resources.registry(root)["instances"]["pool"]["spec"]["val"] == 2

    # Destroy cleanly, then re-apply with a new spec
    destroyed = resources.operate(root, "destroy", "pool")
    assert destroyed["removed"] is True
    reapplied = resources.operate(root, "apply", "pool", provider_id="prov.pool", spec={"path": str(target), "val": 9})
    assert reapplied["ready"] is True
    assert reapplied["val"] == 9

    # Destroy with retained state blocks switching to a different provider
    resources.operate(root, "update", "pool", spec={"path": str(target), "val": 9, "retain": True})
    retained = resources.operate(root, "destroy", "pool")
    assert retained["state_retained"] is True
    _install_provider(tmp_path, root, name="other", revision="1")
    with pytest.raises(ValueError, match="retained state"):
        resources.operate(root, "apply", "pool", provider_id="other.pool", spec={"path": str(target), "val": 1})


def test_qrun_provider_remote_ssh_command_is_csh_safe_and_supports_update(tmp_path: Path, monkeypatch):
    sys.path.insert(0, str(ROOT / "packs/qrun/scripts"))
    try:
        import provider as qrun_provider

        captured = {}

        def fake_run(cmd, **_kwargs):
            captured["cmd"] = cmd
            return subprocess.CompletedProcess(
                cmd, 0, json.dumps({"schema_version": "coragent-resource-response/1", "ok": True, "result": {"ready": True}}), ""
            )

        monkeypatch.setattr(subprocess, "run", fake_run)
        spec = {
            "state_dir": str(tmp_path / "qstate"),
            "work_roots": [str(tmp_path / "work")],
            "cpus": 2,
            "memory_mb": 1024,
            "transport": "ssh",
            "ssh_host": "hpc.example.invalid",
            "python": "/opt/python/bin/python3",
        }
        res = qrun_provider.run({"schema_version": "coragent-resource-request/1", "action": "update", "spec": spec, "context": {"owner": "coragent-" + "a" * 64}})
        assert res == {"ready": True}
        remote_cmd = captured["cmd"][-1]
        # Must not contain shell metacharacters that break csh/tcsh
        assert "$" not in remote_cmd and "!" not in remote_cmd and "\\" not in remote_cmd and "\n" not in remote_cmd
        assert remote_cmd.startswith('/opt/python/bin/python3 -B -c "import base64;exec(base64.b64decode(\'')
        b64_part = remote_cmd.split("b64decode('", 1)[1].split("'", 1)[0]
        decoded = base64.b64decode(b64_part).decode("ascii")
        assert "os.umask(0o077)" in decoded

        # Reject shell-injection python path
        bad_spec = {**spec, "python": "python3; rm -rf /"}
        with pytest.raises(ValueError, match="python executable"):
            qrun_provider.validate(bad_spec)
    finally:
        sys.path.pop(0)


def test_migration_backup_and_rebind_preserve_and_rewrite_plugin_bindings(tmp_path: Path):
    old_root = tmp_path / "old_install"
    old_layout = app_paths(old_root).initialize()

    # Install a plugin and bind a session to it
    src = tmp_path / "demo_plugin"
    src.mkdir()
    (src / "note.txt").write_text("hello\n", encoding="utf-8")
    (src / "plugin.json").write_text(json.dumps(portable_manifest("demo")), encoding="utf-8")
    _write_inventory(src)
    installed = _plugins.install_plugin(old_root, str(src))

    # Add an execution.d drop-in and resources.json
    old_layout.execution_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    (old_layout.execution_dir / "site.toml").write_text("[execution.platforms]\n", encoding="utf-8")
    (old_layout.state / "installation/resources.json").write_text(
        json.dumps({"schema_version": "coragent-managed-resources/1", "instances": {}}) + "\n", encoding="utf-8"
    )

    sess_dir = old_layout.sessions / "ws1" / "sess1"
    sess_dir.mkdir(parents=True, mode=0o700)
    (sess_dir / "meta.json").write_text(json.dumps({"cwd": str(old_layout.workspace_root / "ws1")}), encoding="utf-8")
    _plugins_list, binding, ext_path = plugin_sessions.bind_session(
        sess_dir, "sess1", "ws1", install_root=old_root
    )
    surface = {
        "schema_version": "coragent-session-capabilities/2",
        "binding_digest": binding["digest"],
        "tools": [],
        "extensions": [],
        "skills": [],
        "mcp_contracts": {},
        "unavailable": [],
    }
    cap_record = {**surface, "digest": migration._canonical_json_sha256(surface)}
    cap_path = sess_dir / "extension-capabilities.json"
    cap_path.write_text(json.dumps(cap_record, sort_keys=True, separators=(",", ":")) + "\n", encoding="utf-8")
    cap_path.chmod(0o600)

    # 1. Backup includes plugins, execution.d, resources.json, extensions.json, extension-capabilities.json
    bkp_dir = tmp_path / "backup"
    bkp = migration.backup_installation(old_root, output_dir=bkp_dir)
    assert bkp["ok"] is True
    assert (bkp_dir / "config/execution.d/site.toml").is_file()
    assert (bkp_dir / "state/installation/resources.json").is_file()
    assert (bkp_dir / "plugins/demo.json").is_file()
    assert (bkp_dir / f"plugins/.versions/demo/{installed['digest'][7:]}/plugin.json").is_file()
    assert (bkp_dir / "state/pi/sessions/ws1/sess1/extensions.json").is_file()
    assert (bkp_dir / "state/pi/sessions/ws1/sess1/extension-capabilities.json").is_file()

    # 2. Simulate moving installation to new_root and running rebind
    new_root = tmp_path / "new_install"
    shutil.copytree(old_root, new_root)
    rebound = migration.rebind_installation(new_root, old_install_root=old_root)
    assert rebound["ok"] is True
    assert rebound["changes"]["sessions_plugins"]

    new_sess_dir = app_paths(new_root).sessions / "ws1" / "sess1"
    restored_plugins, restored_binding = plugin_sessions.restore_plugins(new_sess_dir / "extensions.json")
    assert len(restored_plugins) == 1
    assert str(restored_plugins[0]["root"]).startswith(str(app_paths(new_root).plugins.resolve()))
    new_cap = json.loads((new_sess_dir / "extension-capabilities.json").read_text(encoding="utf-8"))
    assert new_cap["binding_digest"] == restored_binding["digest"]
    new_surface = {k: v for k, v in new_cap.items() if k != "digest"}
    assert migration._canonical_json_sha256(new_surface) == new_cap["digest"]


def test_plugin_requires_enforcement_and_safe_gc(tmp_path: Path):
    root = tmp_path / "inst"
    layout = app_paths(root).initialize()

    def make_plug(pid: str, version: str = "1.0.0", requires: dict | None = None, extra: str = "a") -> Path:
        src = tmp_path / f"{pid}_{version}_{extra}"
        src.mkdir(parents=True)
        (src / "data.txt").write_text(extra + "\n", encoding="utf-8")
        (src / "plugin.json").write_text(json.dumps(portable_manifest(
            pid, version=version, requires=requires or {},
        )), encoding="utf-8")
        _write_inventory(src)
        return src

    # Installing dependent without base fails cleanly and does not leave selector
    dep_src = make_plug("child", requires={"base": "1.0.0"})
    with pytest.raises(ValueError, match="dependency check failed"):
        _plugins.install_plugin(root, str(dep_src))
    assert not (layout.plugins / "child.json").exists()

    # Install base v1, then child succeeds
    base_v1 = _plugins.install_plugin(root, str(make_plug("base", "1.0.0", extra="v1")))
    _plugins.install_plugin(root, str(dep_src))

    # Disabling or removing base while child is enabled is refused
    with pytest.raises(ValueError, match="required by enabled plugin"):
        _plugins.set_enabled(root, "base", False)
    with pytest.raises(ValueError, match="required by enabled plugin"):
        _plugins.remove_plugin(root, "base")

    # Disable child first, then base can be upgraded/disabled
    _plugins.set_enabled(root, "child", False)
    base_v2 = _plugins.install_plugin(root, str(make_plug("base", "1.0.0", extra="v2")))
    base_v3 = _plugins.install_plugin(root, str(make_plug("base", "1.0.0", extra="v3")))

    # Pin base_v1 in a session binding so GC keeps v1 (session) and v3 (active) and child (disabled),
    # while removing ONLY unreferenced base_v2!
    sess_dir = layout.sessions / "ws1" / "s1"
    sess_dir.mkdir(parents=True, mode=0o700)
    ext_body = {
        "schema_version": plugin_sessions.SCHEMA,
        "session_id": "s1",
        "workspace_id": "ws1",
        "plugins": [{"id": "base", "version": "1.0.0", "digest": base_v1["digest"], "root": base_v1["path"]}],
        "diagnostics": [],
    }
    ext_body["digest"] = plugin_sessions._digest(ext_body)
    (sess_dir / "extensions.json").write_text(json.dumps(ext_body), encoding="utf-8")

    dry = _plugins.gc_plugins(root, dry_run=True)
    assert f"base/{base_v2['digest'][7:]}" in dry["removed"]
    assert f"base/{base_v1['digest'][7:]}" in dry["kept"]
    assert f"base/{base_v3['digest'][7:]}" in dry["kept"]
    assert Path(base_v2["path"]).is_dir()  # dry_run did not delete

    applied = _plugins.gc_plugins(root, dry_run=False)
    assert applied["removed"] == [f"base/{base_v2['digest'][7:]}"]
    assert not Path(base_v2["path"]).exists()
    assert Path(base_v1["path"]).is_dir()
    assert Path(base_v3["path"]).is_dir()

    # Corrupt session binding causes GC to fail closed
    (sess_dir / "extensions.json").write_text("{corrupt", encoding="utf-8")
    with pytest.raises(ValueError, match="cannot gc plugins"):
        _plugins.gc_plugins(root, dry_run=False)
