"""Regression tests for Batch A plugin host, installer, and adapter hardening."""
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
from research_agent.foundation import plugin_mcp, plugin_sessions
from research_agent.foundation.plugin_manifest import portable_manifest
from research_agent.foundation.plugins import RESOURCES_SCHEMA, verify_plugin
from research_agent.jobs.config_contract import validate_job_config
from coragent_packaging.installer import _job_acceptance, _job_install, _plugin_resources, _plugins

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


def _run_snapshot(request: dict, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    merged_env = {**os.environ, "PYTHONPATH": f"{ROOT / 'backend/src'}:{ROOT / 'packaging'}"}
    if env:
        merged_env.update(env)
    return subprocess.run(
        [sys.executable, "-B", "-m", "research_agent.foundation.plugin_snapshot"],
        input=json.dumps(request),
        text=True,
        capture_output=True,
        env=merged_env,
        check=False,
    )


def test_plugin_mcp_rejects_reserved_names_insecure_http_traversal_and_restricted_env():
    def doc(servers):
        return {"$schema": plugin_mcp.SCHEMA, "mcpServers": servers}

    for reserved in ("process", "tool", "extension"):
        with pytest.raises(ValueError, match="invalid MCP server"):
            plugin_mcp.validate_mcp(doc({reserved: {"type": "stdio", "command": "./server.py"}}))

    with pytest.raises(ValueError, match="HTTPS"):
        plugin_mcp.validate_mcp(doc({"remote": {"type": "streamable-http", "url": "http://example.com/mcp"}}))

    # Loopback HTTP and HTTPS are allowed.
    parsed = plugin_mcp.validate_mcp(doc({
        "loop": {"type": "streamable-http", "url": "http://127.0.0.1:8080/mcp", "headers": {"X-Test": "ok"}},
        "tls": {"type": "streamable-http", "url": "https://api.example.invalid/mcp"},
    }))
    assert set(parsed) == {"loop", "tls"}

    with pytest.raises(ValueError, match="path"):
        plugin_mcp.validate_mcp(doc({"srv": {"type": "stdio", "command": "./../escape.py"}}))

    with pytest.raises(ValueError, match="environment"):
        plugin_mcp.validate_mcp(doc({"srv": {"type": "stdio", "command": "./srv.py", "env": {"LD_PRELOAD": "/tmp/x.so"}}}))

    with pytest.raises(ValueError, match="header"):
        plugin_mcp.validate_mcp(doc({
            "tls": {
                "type": "streamable-http",
                "url": "https://api.example.invalid/mcp",
                "headers": {"X-Bad": "val\r\nInjected: 1"},
            }
        }))


def test_verify_plugin_blocks_restricted_pass_env_symlink_mcp_and_allows_long_command_names(tmp_path: Path):
    # Restricted pass_environment rejected
    bad_env = tmp_path / "bad_env"
    bad_env.mkdir()
    (bad_env / "run.py").write_text("print('ok')\n", encoding="utf-8")
    (bad_env / "plugin.json").write_text(json.dumps(portable_manifest(
        "bad-env",
        tools=[{
            "name": "ping",
            "description": "Ping",
            "parameters": {"type": "object"},
            "effect": "read",
            "command": ["{python}", "{plugin}/run.py"],
            "pass_environment": ["OPENAI_API_KEY"],
        }],
    )), encoding="utf-8")
    _write_inventory(bad_env)
    with pytest.raises(ValueError, match="invalid plugin tool environment variable"):
        verify_plugin(bad_env)

    # Long command name (>24 chars, <=64 chars) accepted
    long_cmd = tmp_path / "long_cmd"
    long_cmd.mkdir()
    (long_cmd / "run.py").write_text("print('ok')\n", encoding="utf-8")
    cmd_name = "verify_cluster_nodes_with_long_name_32c"
    (long_cmd / "plugin.json").write_text(json.dumps(portable_manifest(
        "long-cmd",
        commands={cmd_name: {"command": ["{python}", "{plugin}/run.py"]}},
    )), encoding="utf-8")
    _write_inventory(long_cmd)
    verified = verify_plugin(long_cmd)
    assert cmd_name in verified["commands"]

    # Symlinked mcp.json rejected
    outside = tmp_path / "outside.json"
    outside.write_text('{"mcpServers":{}}', encoding="utf-8")
    sym_mcp = tmp_path / "sym_mcp"
    sym_mcp.mkdir()
    (sym_mcp / "plugin.json").write_text(json.dumps(portable_manifest("sym-mcp")), encoding="utf-8")
    _write_inventory(sym_mcp)
    (sym_mcp / "mcp.json").symlink_to(outside)
    with pytest.raises(ValueError, match="symlink"):
        verify_plugin(sym_mcp)


def test_plugin_snapshot_enforces_expected_digest_symlink_and_restricted_env(tmp_path: Path):
    plugin_dir = tmp_path / "cfg_plugin"
    plugin_dir.mkdir()
    (plugin_dir / "validator.py").write_text("def check(v): return v\n", encoding="utf-8")
    (plugin_dir / "run.py").write_text("print('ok')\n", encoding="utf-8")
    (plugin_dir / "plugin.json").write_text(json.dumps(portable_manifest(
        "cfg-plugin",
        config_sections={
            "auth": {
                "validator": "validator.py",
                "validator_function": "check",
                "generated_filename": "auth.toml",
            }
        },
        tools=[{
            "name": "probe",
            "description": "Probe",
            "parameters": {"type": "object"},
            "effect": "read",
            "command": ["{python}", "{plugin}/run.py"],
            "config_environment": ["auth.secret_env"],
        }],
    )), encoding="utf-8")
    _write_inventory(plugin_dir)
    plugin = verify_plugin(plugin_dir)

    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir(mode=0o700)
    cfg_file = cfg_dir / "auth.toml"
    cfg_file.write_text('secret_env = "LD_PRELOAD"\n', encoding="utf-8")
    cfg_file.chmod(0o600)

    # Digest mismatch rejected
    wrong = _run_snapshot({
        "action": "environment",
        "root": str(plugin_dir),
        "expected_digest": "sha256:" + "0" * 64,
        "tool": "probe",
        "config_dir": str(cfg_dir),
    })
    assert wrong.returncode == 2
    assert "changed" in json.loads(wrong.stdout)["error"]

    # Restricted env var rejected
    restricted = _run_snapshot({
        "action": "environment",
        "root": str(plugin_dir),
        "expected_digest": plugin["digest"],
        "tool": "probe",
        "config_dir": str(cfg_dir),
    })
    assert restricted.returncode == 2
    assert "invalid configured credential environment variable" in json.loads(restricted.stdout)["error"]

    # Ancestor symlink rejected
    sym_dir = tmp_path / "cfg_link"
    sym_dir.symlink_to(cfg_dir)
    cfg_file.write_text('secret_env = "fixture_token"\n', encoding="utf-8")
    sym_res = _run_snapshot({
        "action": "environment",
        "root": str(plugin_dir),
        "expected_digest": plugin["digest"],
        "tool": "probe",
        "config_dir": str(sym_dir),
    }, env={"fixture_token": "abc123"})
    assert sym_res.returncode == 2
    assert "private regular file" in json.loads(sym_res.stdout)["error"]

    # Valid lowercase credential variable works with matching digest
    ok = _run_snapshot({
        "action": "environment",
        "root": str(plugin_dir),
        "expected_digest": plugin["digest"],
        "tool": "probe",
        "config_dir": str(cfg_dir),
    }, env={"fixture_token": "abc123"})
    assert ok.returncode == 0
    assert json.loads(ok.stdout) == {"fixture_token": "abc123"}


def test_plugin_sessions_rejects_symlinked_lock_file(tmp_path: Path):
    session_dir = tmp_path / "session"
    session_dir.mkdir(mode=0o700)
    target = tmp_path / "outside.lock"
    target.write_text("", encoding="utf-8")
    (session_dir / ".extensions.lock").symlink_to(target)
    with pytest.raises((OSError, ValueError), match="symlink"):
        plugin_sessions.bind_session(session_dir, "sess-1", "ws-1", plugin_dirs=[])


def test_job_install_prepare_scrubs_staged_secrets_on_failure_and_success(tmp_path: Path, monkeypatch):
    inst = tmp_path / "inst"
    layout = app_paths(inst).initialize()
    assert layout.plugins.is_dir()
    assert stat.S_IMODE(layout.plugins.stat().st_mode) == 0o700

    # Add an unrelated broken plugin selector to verify plan() uses strict=False.
    (layout.plugins / "broken.json").write_text("{not-json", encoding="utf-8")

    # Minimal execution config with a local secret-bearing plugin_env_binding
    settings = validate_job_config({
        "execution": {
            "schema_version": 2,
            "default_platform": "local",
            "platforms": {
                "local": {
                    "transport": "local",
                    "default_scheduler": "main",
                    "storage": {"work_root": str(tmp_path / "work")},
                    "schedulers": {"main": {"executor": "external", "handler": ["/bin/true"]}},
                    "submission": {"resources": {"cpus": 1, "memory_mb": 256}},
                    "bindings": {"shell": {"command": "/bin/sh", "environment": {}}},
                }
            },
        }
    })
    value = {
        "schema_version": "coragent-job-install/1",
        "settings": settings,
        "environments": [],
        "targets": ["local/main"],
        "inputs": {},
        "dropin_platforms": [],
        "core_only": False,
        "plugin_env_bindings": [{
            "target": "local/main",
            "backend": "shell",
            "env_var": "CORAGENT_SMTP_CONFIG",
            "plugin_id": "email",
            "section": "smtp",
            "filename": "smtp.toml",
            "content": 'password = "top-secret-plaintext"\n',
        }],
        "remote_plugin_configs": {},
        "configuration_source": "supplied",
        "profiles": {},
        "install_root": str(inst),
        "previous_execution_sha256": None,
    }

    class DummyArgs:
        job_offline = False
        job_check_timeout = 30

    # Simulate failed acceptance: staged job.toml and plugins/ must still be deleted.
    def fail_run(command, **_kwargs):
        cfg = Path(command[command.index("--config") + 1])
        assert cfg.is_file()
        assert (cfg.parent / "plugins/email/smtp/smtp.toml").is_file()
        return subprocess.CompletedProcess(command, 1, "", "boom")

    monkeypatch.setattr(subprocess, "run", fail_run)
    with pytest.raises(RuntimeError, match="Job acceptance failed"):
        _job_install.prepare(value, DummyArgs(), ROOT, sys.executable)
    candidates = list((layout.cache / "job-install").glob("candidate-*"))
    assert len(candidates) == 1
    assert not (candidates[0] / "job.toml").exists()
    assert not (candidates[0] / "plugins").exists()

    # Simulate successful acceptance: staged job.toml and plugins/ must also be deleted.
    def ok_run(command, **_kwargs):
        report = Path(command[command.index("--report") + 1])
        report.write_text(json.dumps({"targets": {"local/main": {"status": "execution_verified"}}}), encoding="utf-8")
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(subprocess, "run", ok_run)
    prepared = _job_install.prepare(value, DummyArgs(), ROOT, sys.executable)
    stage = Path(prepared["stage"])
    assert not (stage / "job.toml").exists()
    assert not (stage / "plugins").exists()


def test_plugin_run_and_provider_scrub_secrets_and_use_active_layout(tmp_path: Path, monkeypatch):
    inst = tmp_path / "inst"
    layout = app_paths(inst).initialize()

    # Fake installed package root and managed python manifest
    pkg = layout.current / "agent"
    pkg.mkdir(parents=True)
    (pkg / "package.json").write_text('{"name":"coragent"}\n', encoding="utf-8")
    (layout.runtime_home / "env.json").write_text(
        json.dumps({"python_executable": sys.executable}) + "\n", encoding="utf-8"
    )

    plugin_src = tmp_path / "env_dump"
    plugin_src.mkdir()
    dump_out = tmp_path / "run_env.json"
    (plugin_src / "cmd.py").write_text(
        "import json, os, sys; from pathlib import Path; "
        "Path(sys.argv[1]).write_text(json.dumps(dict(os.environ)))\n",
        encoding="utf-8",
    )
    (plugin_src / "prov.py").write_text(
        "import json, os, sys; req=json.load(sys.stdin); "
        "print(json.dumps({'schema_version':'coragent-resource-response/1','ok':True,"
        "'result':{'ready':True,'has_secret':'OPENAI_API_KEY' in os.environ,"
        "'install_root':os.environ.get('CORAGENT_INSTALL_ROOT')}}))\n",
        encoding="utf-8",
    )
    (plugin_src / "plugin.json").write_text(json.dumps(portable_manifest(
        "env-dump",
        commands={"dump": {"command": ["{python}", "{plugin}/cmd.py"]}},
        providers={"check": {"command": ["{python}", "{plugin}/prov.py"]}},
    )), encoding="utf-8")
    _write_inventory(plugin_src)
    _plugins.install_plugin(inst, str(plugin_src))

    monkeypatch.setenv("OPENAI_API_KEY", "sk-should-not-leak")
    monkeypatch.setenv("MY_CUSTOM_SECRET", "top-secret")
    monkeypatch.setenv("PYTHONPATH", "/tmp/unwanted-host-pythonpath")
    assert _plugins.main(["run", "--install-root", str(inst), "env-dump", "dump", "--", str(dump_out)]) == 0
    captured = json.loads(dump_out.read_text(encoding="utf-8"))
    assert "OPENAI_API_KEY" not in captured
    assert "MY_CUSTOM_SECRET" not in captured
    assert "PYTHONPATH" not in captured
    assert captured["CORAGENT_PACKAGE_ROOT"] == str(pkg.resolve())
    assert captured["CORAGENT_PLUGIN_CONFIG_ROOT"] == str(layout.generated / "plugins")
    assert captured["CORAGENT_PLUGIN_DATA_ROOT"] == str(layout.state / "plugins")
    assert captured["PYTHONNOUSERSITE"] == "1"

    # Provider subprocess also scrubs host secrets
    plan_res = _plugin_resources.operate(
        inst, "plan", "res1", provider_id="env-dump.check", spec={"ok": True}
    )
    assert plan_res["has_secret"] is False
    assert plan_res["install_root"] == str(inst.resolve())


def test_job_acceptance_scopes_and_restores_install_root(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("CORAGENT_INSTALL_ROOT", "/original/root")
    seen = {}

    def fake_scoped(config, package, directory, targets, timeout, **_kwargs):
        seen["install_root"] = os.environ.get("CORAGENT_INSTALL_ROOT")
        seen["package_root"] = os.environ.get("CORAGENT_PACKAGE_ROOT")
        return {"targets": {}}

    monkeypatch.setattr(_job_acceptance, "_accept_scoped", fake_scoped)
    cfg = tmp_path / "job.toml"
    cfg.write_text("[execution]\nschema_version = 2\n", encoding="utf-8")
    _job_acceptance.accept(cfg, ROOT, tmp_path / "jobs", [], 10, install_root=tmp_path / "inst")
    assert seen["install_root"] == str(tmp_path / "inst")
    assert os.environ.get("CORAGENT_INSTALL_ROOT") == "/original/root"


def test_execution_runtime_invalidates_manager_cache_on_adapter_upgrade(tmp_path: Path, monkeypatch):
    from research_agent.application import execution

    inst = tmp_path / "inst"
    app_paths(inst).initialize()

    def build_adapter(version: str) -> dict:
        src = tmp_path / f"adapter_{version}"
        src.mkdir()
        (src / "handler.py").write_text(f"# version {version}\nprint('{{}}')\n", encoding="utf-8")
        (src / "plugin.json").write_text(json.dumps(portable_manifest(
            "demo.adapter",
            version=version,
            adapters={"queue": {"command": ["{python}", "{plugin}/handler.py"]}},
        )), encoding="utf-8")
        _write_inventory(src)
        return _plugins.install_plugin(inst, str(src))

    first = build_adapter("1.0.0")
    job_toml = tmp_path / "job.toml"
    job_toml.write_text(
        "[execution]\nschema_version = 2\ndefault_platform = 'local'\n"
        "[execution.platforms.local]\ntransport = 'local'\ndefault_scheduler = 'main'\n"
        "[execution.platforms.local.storage]\nwork_root = '" + str(tmp_path / "work") + "'\n"
        "[execution.platforms.local.schedulers.main]\nexecutor = 'external'\nadapter = 'demo.adapter.queue'\n"
        "[execution.platforms.local.submission.resources]\ncpus = 1\nmemory_mb = 256\n"
        "[execution.platforms.local.bindings.shell]\ncommand = '/bin/sh'\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("CORAGENT_INSTALL_ROOT", str(inst))
    monkeypatch.delenv("CORAGENT_PLUGIN_DIRS", raising=False)
    monkeypatch.delenv("CORAGENT_SESSION_PLUGIN_LOCK", raising=False)
    monkeypatch.setenv("CORAGENT_JOB_CONFIG", str(job_toml))
    execution._JOB_MANAGERS.clear()

    _, mgr1 = execution._load_execution_runtime()
    assert mgr1.platforms["local/main"].config["adapter_pin"]["digest"] == first["digest"]

    # Upgrade adapter plugin WITHOUT modifying job.toml
    second = build_adapter("2.0.0")
    assert second["digest"] != first["digest"]

    _, mgr2 = execution._load_execution_runtime()
    assert mgr2.platforms["local/main"].config["adapter_pin"]["digest"] == second["digest"]


def test_email_delivery_honors_plugin_config_root_for_split_state_root(tmp_path: Path, monkeypatch):
    sys.path.insert(0, str(ROOT / "packs/email/email/scripts"))
    try:
        from notify_lib import delivery
        split_cfg = tmp_path / "custom_state/generated/plugins"
        smtp_toml = split_cfg / "email/smtp.toml"
        smtp_toml.parent.mkdir(parents=True)
        smtp_toml.write_text("enabled = true\n", encoding="utf-8")
        smtp_toml.chmod(0o600)

        monkeypatch.delenv("CORAGENT_EMAIL_CONFIG", raising=False)
        monkeypatch.setenv("CORAGENT_INSTALL_ROOT", str(tmp_path / "software_only"))
        monkeypatch.setenv("CORAGENT_PLUGIN_CONFIG_ROOT", str(split_cfg))
        assert delivery._configured_path(None) == smtp_toml.resolve()
    finally:
        sys.path.pop(0)


def test_process_tool_can_declare_long_execution_with_timer_range_validation(tmp_path):
    from research_agent.foundation.plugins import validate_plugin_tools
    (tmp_path / 'tool.py').write_text('pass')
    tool = {'name': 'long_task', 'description': 'Long operation', 'parameters': {'type': 'object'},
            'effect': 'external_write', 'command': ['{python}', '{plugin}/tool.py'], 'timeout_seconds': 3600}
    assert validate_plugin_tools([tool], tmp_path) == [tool]
    with pytest.raises(ValueError, match='timeout'):
        validate_plugin_tools([{**tool, 'timeout_seconds': 2_147_484}], tmp_path)
