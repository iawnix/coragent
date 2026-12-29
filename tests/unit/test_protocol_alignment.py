"""Regression tests for cross-layer protocol alignment fixes."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from jsonschema import Draft202012Validator

from coragent_packaging.installer import _job_install, _plugin_resources, _plugins
from research_agent.application import job_state
from research_agent.bootstrap import launcher
from research_agent.bootstrap.layout import paths as app_paths
from research_agent.jobs.config_contract import job_config_schema, validate_job_config
from research_agent.jobs.models import JobSpec
from research_agent.research import brief_selection, views, web
from research_agent.research.workspace import admit_research_workspace, initialize_workspace

ROOT = Path(__file__).resolve().parents[2]


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


def _make_simple_plugin(directory: Path, plugin_id: str, marker: str = "v1") -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    manifest = {
        "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
        "name": plugin_id,
        "version": "1.0.0",
        "extensions": {"org.coragent": {"api": 1, "skills": ["skills"]}},
    }
    (directory / "plugin.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    (directory / "skills" / "demo").mkdir(parents=True, exist_ok=True)
    (directory / "skills" / "demo" / "SKILL.md").write_text(
        f"---\nname: demo\ndescription: Demo {marker}\n---\nBody {marker}\n",
        encoding="utf-8",
    )
    files = {}
    for item in sorted(p for p in directory.rglob("*") if p.is_file()):
        rel = item.relative_to(directory).as_posix()
        files[rel] = "sha256:" + hashlib.sha256(item.read_bytes()).hexdigest()
    (directory / "resources.json").write_text(
        json.dumps({"schema_version": "coragent-resources/1", "files": files}, indent=2) + "\n",
        encoding="utf-8",
    )
    return directory


def test_h1_plugin_gc_scans_operations_jobs_and_fails_closed(tmp_path: Path) -> None:
    install_root = tmp_path / "inst"
    ws_root = tmp_path / "workspaces"
    ws_root.mkdir()
    config_file = install_root / "config" / "config.toml"
    config_file.parent.mkdir(parents=True)
    config_file.write_text(f'schema_version = 1\n[paths]\nworkspace_root = "{ws_root}"\n', encoding="utf-8")

    v1 = _plugins.install_plugin(install_root, str(_make_simple_plugin(tmp_path / "p1", "pinplug", "v1")))
    v2 = _plugins.install_plugin(install_root, str(_make_simple_plugin(tmp_path / "p2", "pinplug", "v2")))
    v3 = _plugins.install_plugin(install_root, str(_make_simple_plugin(tmp_path / "p3", "pinplug", "v3")))

    # Persist adapter_pin in <workspace>/operations/jobs/job_1.json (where execution.py writes it).
    job_file = ws_root / "ws1" / "operations" / "jobs" / "job_1.json"
    job_file.parent.mkdir(parents=True)
    job_file.write_text(
        json.dumps(
            {
                "job_id": "job_1",
                "route": {
                    "adapter": "pinplug.queue",
                    "adapter_pin": {"root": v1["path"], "digest": v1["digest"]},
                },
            }
        ),
        encoding="utf-8",
    )

    result = _plugins.gc_plugins(install_root, dry_run=False)
    assert f"pinplug/{v1['digest'][7:]}" in result["kept"]
    assert f"pinplug/{v3['digest'][7:]}" in result["kept"]
    assert result["removed"] == [f"pinplug/{v2['digest'][7:]}"]
    assert Path(v1["path"]).is_dir()
    assert not Path(v2["path"]).exists()

    # Corrupt workspace job JSON must cause GC to fail closed.
    job_file.write_text("{corrupt", encoding="utf-8")
    with pytest.raises(ValueError, match="workspace job record"):
        _plugins.gc_plugins(install_root, dry_run=True)


def test_h2_job_state_canonical_submitted_and_created_collected(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    initialize_workspace(ws, "ws_state", "research")
    admit_research_workspace(ws)
    spec = JobSpec(command=("echo", "hi"), cwd=ws, job_id="job_1", metadata={})
    job_state.register_execution(ws, spec, "local")
    recorded = job_state.execution(ws, "job_1")
    assert recorded["state"] == "submitted"

    receipt = SimpleNamespace(job_id="job_1", workspace_id="ws_state")
    # Observing created/running/succeeded/collected transitions cleanly without false terminal conflict.
    assert job_state.observe_execution(ws, receipt, {"status": {"state": "created"}}) is None
    assert job_state.execution(ws, "job_1")["state"] == "created"
    assert job_state.observe_execution(ws, receipt, {"status": {"state": "succeeded", "exit_code": 0}}) is None
    assert job_state.execution(ws, "job_1")["state"] == "succeeded"
    assert job_state.observe_execution(ws, receipt, {"status": {"state": "collected"}}) is None
    after_collected = job_state.execution(ws, "job_1")
    assert after_collected["state"] == "succeeded"
    assert not after_collected.get("execution_conflict")

    # views and brief_selection treat 'created' as running/active.
    from research_agent.research import nodes
    node = nodes.create(ws, {"title": "Study", "goal": "Verify created state"})["node"]
    created_job = {"job_id": "job_2", "node_id": node["id"], "state": "created", "collection_state": "not_collected"}
    snap = views.build_snapshot(ws, jobs=[created_job])
    assert any(j["job_id"] == "job_2" for j in snap["running_jobs"])
    brief = brief_selection.build(ws, focus_node_ids=[node["id"]], jobs=[created_job])
    assert any(j["job_id"] == "job_2" for j in brief["jobs"])


def test_h3_tri_and_qrun_reject_top_level_gres(tmp_path: Path) -> None:
    tri = _load_module("test_tri_mod", ROOT / "packs/batch-schedulers/scripts/tri.py")
    with pytest.raises(tri.QueueError) as tri_err:
        tri.handle(
            {
                "schema_version": "coragent-external-job/1",
                "action": "submit",
                "job_id": "job_1",
                "request_id": "req_1",
                "cwd": str(tmp_path),
                "script": str(tmp_path / "run.sh"),
                "gres": "gpu:1",
                "resources": {"cpus": 1, "memory_mb": 512},
            }
        )
    assert tri_err.value.details["action_outcome"] == "not_submitted"

    qrun = _load_module("test_qrun_mod", ROOT / "packs/qrun/scripts/qrun.py")
    pool_dir = tmp_path / "qrun-pool"
    pool_dir.mkdir(mode=0o700)
    pool_dir.chmod(0o700)
    work_root = tmp_path / "work"
    work_root.mkdir()
    (pool_dir / "config.json").write_text(
        json.dumps(
            {
                "schema_version": "qrun-pool/1",
                "cpus": 4,
                "memory_mb": 4096,
                "gpus": 1,
                "work_roots": [str(work_root)],
            }
        ),
        encoding="utf-8",
    )
    pool = qrun.Queue(pool_dir)
    script = work_root / "run.sh"
    script.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    req = {
        "request_id": "req_1",
        "job_id": "job_1",
        "cwd": str(work_root),
        "script": str(script),
        "resources": {"cpus": 1, "memory_mb": 512},
        "gres": "gpu:1",
    }
    with pytest.raises(qrun.RequestError) as qrun_err:
        pool.validate_request(req)
    assert qrun_err.value.outcome == "not_submitted"
    assert qrun.Queue.fingerprint(req) != qrun.Queue.fingerprint({k: v for k, v in req.items() if k != "gres"})


def test_h4_and_m3_command_contracts_and_generated_catalog() -> None:
    shared = json.loads((ROOT / "contracts/commands/shared.json").read_text(encoding="utf-8"))
    plan_res = shared["tools"]["task_update"]["properties"]["execution_plan"]["properties"]["items"]["items"]["properties"]["resources"]
    ctx_res = shared["definitions"]["execution_context"]["properties"]["item"]["properties"]["resources"]
    for res_schema in (plan_res, ctx_res):
        validator = Draft202012Validator(res_schema)
        assert validator.is_valid({"cpus": 2, "memory_mb": 2048, "gpus": 1})
        assert not validator.is_valid({"cpus": 2, "memory_mb": 2048, "gpus": 0})

    catalog = json.loads((ROOT / "backend/src/research_agent/application/command_catalog.json").read_text(encoding="utf-8"))
    by_id = {cmd["id"]: cmd for cmd in catalog["commands"]}

    # artifact_register requires path
    art_val = Draft202012Validator(by_id["artifact_register"]["schema"])
    assert not art_val.is_valid({})
    assert art_val.is_valid({"path": "outputs/result.txt"})

    # Non-null required string fields
    assert not Draft202012Validator(by_id["research_source"]["schema"]).is_valid(
        {"session_id": None, "message_id": "m1", "text": "hello"}
    )
    assert not Draft202012Validator(by_id["research_observe"]["schema"]).is_valid({"read_basis": None})
    assert not Draft202012Validator(by_id["job_manager_assess"]["schema"]).is_valid(
        {"event_id": "event_1", "session_id": None}
    )

    # PreparedRequest allows submission
    results = json.loads((ROOT / "contracts/commands/results.json").read_text(encoding="utf-8"))
    assert "submission" in results["definitions"]["PreparedRequest"]["properties"]


def test_h8_short_name_release_fallback_when_source_root_is_none(tmp_path: Path, monkeypatch) -> None:
    fake_root = tmp_path / "installed-core"
    fake_root.mkdir()
    called = {}

    def fake_fetch(name, **kwargs):
        called["name"] = name
        called["kwargs"] = kwargs
        return _make_simple_plugin(tmp_path / "fetched", name), None

    monkeypatch.setattr(_plugins, "ROOT", fake_root)
    monkeypatch.setattr(_plugins, "_fetch_release_plugin", fake_fetch)
    source, temp = _plugins.resolve_plugin_source("chemical", source_root=None)
    assert called["name"] == "chemical"
    assert source.is_dir()
    assert temp is None

    # _job_install.plan must not force ROOT as source_root when args.source_root is omitted.
    captured = {}

    class _DummyCtx:
        def __enter__(self):
            return []

        def __exit__(self, *exc):
            return False

    def fake_preview(specs, *, install_root, source_root):
        captured["source_root"] = source_root
        return _DummyCtx()

    monkeypatch.setattr(_plugins, "resolve_preview_plugin_dirs", fake_preview)
    monkeypatch.setattr(_job_install, "_plan", lambda args, package, plugin_dirs: {"profiles": {}})
    args = SimpleNamespace(install_root=str(tmp_path / "inst"), plugin=["chemical"], source_root=None)
    _job_install.plan(args, package=fake_root)
    assert captured["source_root"] is None


def test_m2_web_strips_private_paths_and_maps_client_errors_non_retryable(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    initialize_workspace(ws, "web_study", "research")
    admit_research_workspace(ws)
    from research_agent.application import evidence
    from research_agent.research import nodes

    node = nodes.create(ws, {"title": "Study", "goal": "Check paths"})
    art = evidence.dispatch("create", {"workspace_root": str(ws), "name": "output.txt", "content": "hello world\n"})

    state_dir = tmp_path / "web-state"
    ws_roots = [tmp_path]
    web.register_sources(state_dir, [ws], ["Study"], workspace_roots=ws_roots)

    rec_payload = web.handle_request(
        state_dir,
        {
            "schema_version": web.PROVIDER_PROTOCOL,
            "request_id": "req-record",
            "operation": "route",
            "workspace_id": "web_study",
            "route": f"record/{node['node']['id']}",
            "query": {},
        },
        workspace_roots=ws_roots,
    )
    assert "work_dir" not in rec_payload

    art_payload = web.handle_request(
        state_dir,
        {
            "schema_version": web.PROVIDER_PROTOCOL,
            "request_id": "req-art",
            "operation": "route",
            "workspace_id": "web_study",
            "route": f"artifact/{art['artifact_id']}",
            "query": {},
        },
        workspace_roots=ws_roots,
    )
    assert "location" not in art_payload["manifest"]
    assert art_payload["content"] == "hello world\n"

    # Non-integer offset must raise non-retryable ResearchWebError (HTTP 400, not 502).
    with pytest.raises(web.ResearchWebError) as err:
        web.handle_request(
            state_dir,
            {
                "schema_version": web.PROVIDER_PROTOCOL,
                "request_id": "req-bad-int",
                "operation": "route",
                "workspace_id": "web_study",
                "route": "nodes",
                "query": {"offset": "not-an-int"},
            },
            workspace_roots=ws_roots,
        )
    assert err.value.retryable is False

    # Bridge maps invalid JSON and bad query ValueError to retryable=False.
    bridge = ROOT / "apps/cli/research_web_bridge.py"
    bad_req = json.dumps(
        {
            "schema_version": web.PROVIDER_PROTOCOL,
            "request_id": "req-bridge-400",
            "operation": "route",
            "workspace_id": "web_study",
            "route": "nodes",
            "query": {"offset": "bad"},
        }
    )
    proc = subprocess.run(
        [sys.executable, str(bridge), "--state-dir", str(state_dir), "--workspace-root", str(tmp_path)],
        input="{invalid-json\n" + bad_req + "\n",
        capture_output=True,
        text=True,
        check=True,
    )
    lines = [json.loads(line) for line in proc.stdout.strip().splitlines()]
    assert lines[0]["ok"] is False and lines[0]["error"]["retryable"] is False
    assert lines[1]["ok"] is False and lines[1]["error"]["retryable"] is False


def test_m4_job_config_schema_and_runtime_alignment() -> None:
    schema = job_config_schema()
    validator = Draft202012Validator(schema)

    base = {
        "execution": {
            "schema_version": 2,
            "default_platform": "hpc",
            "platforms": {
                "hpc": {
                    "transport": "local",
                    "default_scheduler": "main",
                    "storage": {"work_root": "/tmp/work"},
                    "schedulers": {
                        "main": {
                            "executor": "pbs",
                            "handler": ["/usr/bin/python3", "/opt/pbs.py"],
                        }
                    },
                }
            },
        }
    }
    assert validator.is_valid(base)
    validate_job_config(base)

    # 1. select + gpus rejected by both schema and runtime
    bad_select_gpu = json.loads(json.dumps(base))
    bad_select_gpu["execution"]["platforms"]["hpc"]["schedulers"]["main"]["submission"] = {
        "resources": {"select": "1:ncpus=4", "gpus": 1}
    }
    assert not validator.is_valid(bad_select_gpu)
    with pytest.raises(ValueError):
        validate_job_config(bad_select_gpu)

    # 2. SSH + adapter without explicit handler rejected by both schema and runtime
    bad_ssh_adapter = {
        "execution": {
            "schema_version": 2,
            "default_platform": "remote",
            "platforms": {
                "remote": {
                    "transport": "ssh",
                    "ssh_host": "cluster.example",
                    "default_scheduler": "main",
                    "storage": {"work_root": "/remote/work"},
                    "schedulers": {
                        "main": {
                            "executor": "tri",
                            "adapter": "batch-schedulers.tri",
                        }
                    },
                }
            },
        }
    }
    assert not validator.is_valid(bad_ssh_adapter)
    with pytest.raises(ValueError, match="explicit handler"):
        validate_job_config(bad_ssh_adapter)

    # 3. Missing work_root on both platform and scheduler rejected by schema
    no_work_root = json.loads(json.dumps(base))
    del no_work_root["execution"]["platforms"]["hpc"]["storage"]
    assert not validator.is_valid(no_work_root)

    # Work_root defined on scheduler instead of platform is valid in both schema and runtime
    sched_work_root = json.loads(json.dumps(no_work_root))
    sched_work_root["execution"]["platforms"]["hpc"]["schedulers"]["main"]["storage"] = {"work_root": "/tmp/work"}
    assert validator.is_valid(sched_work_root)
    validate_job_config(sched_work_root)


def test_m6_email_password_env_restrictions_and_optional_config_dir(tmp_path: Path) -> None:
    cfg = _load_module(
        "test_email_cfg_mod",
        ROOT / "packs/email/scripts/notify_lib/configuration.py",
    )
    valid_base = {
        "provider": "smtp",
        "preset": "qq",
        "username": "alice@example.com",
        "recipient": "bob@example.com",
    }
    assert cfg.parse_email_config({**valid_base, "password_env": "MY_SMTP_PASS"})["password_env"] == "MY_SMTP_PASS"
    with pytest.raises(ValueError):
        cfg.parse_email_config({**valid_base, "password_env": "A" * 65})
    for restricted in ("PATH", "LD_PRELOAD", "PYTHONPATH", "CORAGENT_CONFIG"):
        with pytest.raises(ValueError, match="restricted"):
            cfg.parse_email_config({**valid_base, "password_env": restricted})

    # Running email tool without config_dir in context returns structured JSON error (not KeyError crash)
    proc = subprocess.run(
        [sys.executable, str(ROOT / "packs/email/scripts/tool.py")],
        input=json.dumps(
            {
                "schema_version": "coragent-plugin-tool-request/1",
                "tool": "check",
                "arguments": {},
                "context": {"workspace_root": str(tmp_path)},
            }
        ),
        capture_output=True,
        text=True,
        check=True,
    )
    payload = json.loads(proc.stdout)
    assert payload["schema_version"] == "coragent-plugin-tool-response/1"


def test_m9_m10_l2_l4_launcher_examples_and_config_flag(tmp_path: Path) -> None:
    # M9: launcher SESSION_ID accepts ':' and trailing '-' like session-catalog.mjs
    assert launcher.SESSION_ID.fullmatch("session:abc-1-")
    assert not launcher.SESSION_ID.fullmatch("-leading")

    # M10: example resource provider supports update and emits structured error JSON
    marker = tmp_path / "marker.json"
    install_root = tmp_path / "inst"
    _plugins.install_plugin(install_root, str(ROOT / "examples/plugins/resource"))
    opts = {"provider_id": "example.resource.marker", "spec": {"path": str(marker)}}
    assert _plugin_resources.operate(install_root, "apply", "demo", **opts)["ready"]
    marker2 = tmp_path / "marker2.json"
    assert _plugin_resources.operate(
        install_root, "update", "demo", spec={"path": str(marker2)}
    )["ready"]
    assert marker2.is_file()
    bad_proc = subprocess.run(
        [sys.executable, "-I", str(ROOT / "examples/plugins/resource/provider.py")],
        input=json.dumps({"schema_version": "wrong/1"}),
        capture_output=True,
        text=True,
        check=True,
    )
    bad_resp = json.loads(bad_proc.stdout)
    assert bad_resp["schema_version"] == "coragent-resource-response/1"
    assert bad_resp["ok"] is False and bad_resp["error"]

    # L2: example adapter probe reports top-level error (not queue.reason)
    adapter_proc = subprocess.run(
        [sys.executable, "-I", str(ROOT / "examples/plugins/adapter/adapter.py")],
        input=json.dumps({"schema_version": "coragent-external-job/1", "action": "probe"}),
        capture_output=True,
        text=True,
        check=True,
    )
    probe_resp = json.loads(adapter_proc.stdout)
    assert probe_resp["available"] is False
    assert isinstance(probe_resp.get("error"), str) and probe_resp["error"]
    assert "queue" not in probe_resp

    # L4: --config propagates in _plugins.main and _plugin_resources.main
    inst2 = tmp_path / "inst-custom-cfg"
    cfg_dir = tmp_path / "custom-cfg"
    cfg_dir.mkdir()
    cfg_path = cfg_dir / "custom.toml"
    cfg_path.write_text("schema_version = 1\n", encoding="utf-8")
    assert _plugins.main(["list", "--install-root", str(inst2), "--config", str(cfg_path)]) == 0
    assert _plugin_resources.main(["list", "--install-root", str(inst2), "--config", str(cfg_path)]) == 0


def test_dev_audit_protocol_alignment_regressions(tmp_path: Path) -> None:
    # 1. ExternalJobPlatform status_many validates malformed item error dicts instead of crashing with KeyError
    from research_agent.jobs.external import ExternalJobPlatform
    from research_agent.jobs.models import JobReceipt, JobState

    platform = ExternalJobPlatform.__new__(ExternalJobPlatform)
    platform.name = "ext"
    receipt = JobReceipt(job_id="job_1", platform="ext", workspace_id="ws", submitted_at="", command=("true",), cwd=tmp_path, metadata={"scheduler_id": "42"})
    status = platform._status_response(receipt, lambda: {"schema_version": "coragent-external-job/1", "error": {"oops": 1}})
    assert status.state == JobState.UNKNOWN
    assert "invalid external handler error" in (status.error or "")

    # 2. batch.py _extra_args blocks all reserved flags & PBS -W attributes aligned with config_contract.py
    batch = _load_module("test_batch_mod", ROOT / "packs/batch-schedulers/scripts/batch.py")
    for bad in (["--prolog=/tmp/x"], ["--epilog=/tmp/x"], ["--prol=/tmp/x"], ["-S", "/bin/sh"], ["-W", "stagein=foo"]):
        with pytest.raises(ValueError, match="reserved"):
            batch._extra_args({"extra_args": bad})

    # 3. expand_plugin_command expands {node}, {python}, {plugin}/; adapters reject pass_environment/timeout_seconds
    from research_agent.foundation.plugins import expand_plugin_command, verify_plugin

    expanded = expand_plugin_command(["{node}", "{plugin}/run.mjs"], tmp_path, node_executable="/usr/bin/node")
    assert expanded == ["/usr/bin/node", str(tmp_path / "run.mjs")]

    bad_adapter_dir = tmp_path / "bad-adapter"
    bad_adapter_dir.mkdir()
    (bad_adapter_dir / "adapter.py").write_text("print('{}')\n", encoding="utf-8")
    (bad_adapter_dir / "plugin.json").write_text(json.dumps({
        "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
        "name": "bad-adapter",
        "version": "1.0.0",
        "extensions": {"org.coragent": {
            "api": 1,
            "adapters": {"q": {"command": ["{python}", "{plugin}/adapter.py"], "pass_environment": ["FOO"]}},
        }},
    }), encoding="utf-8")
    files = {
        rel: "sha256:" + hashlib.sha256((bad_adapter_dir / rel).read_bytes()).hexdigest()
        for rel in ("adapter.py", "plugin.json")
    }
    (bad_adapter_dir / "resources.json").write_text(json.dumps({"schema_version": "coragent-resources/1", "files": files}), encoding="utf-8")
    with pytest.raises(ValueError, match="invalid plugin adapters entry"):
        verify_plugin(bad_adapter_dir)

    # 4. merge_execution_config requires explicit schema_version = 2 in config.toml [execution]
    from research_agent.bootstrap.layout import merge_execution_config

    with pytest.raises(ValueError, match="schema_version"):
        merge_execution_config({"platforms": {}}, [])

    # 5. Bundled plugin subprocesses reject invalid schema_version
    email_proc = subprocess.run(
        [sys.executable, str(ROOT / "packs/email/scripts/tool.py")],
        input=json.dumps({"schema_version": "wrong/1", "tool": "check", "arguments": {}, "context": {"workspace_root": str(tmp_path)}}),
        capture_output=True, text=True, check=True,
    )
    assert json.loads(email_proc.stdout)["ok"] is False

    qrun_prov_proc = subprocess.run(
        [sys.executable, str(ROOT / "packs/qrun/scripts/provider.py")],
        input=json.dumps({"schema_version": "wrong/1", "action": "plan", "spec": {}}),
        capture_output=True, text=True,
    )
    assert qrun_prov_proc.returncode == 2
    assert json.loads(qrun_prov_proc.stdout)["ok"] is False

    # 6. bridge_worker enforces protocol_version on the wire
    bridge_proc = subprocess.run(
        [sys.executable, "-m", "research_agent.application.bridge_worker"],
        input=json.dumps({"id": "b1", "method": "transaction_get", "payload": {"workspace_root": str(tmp_path)}}) + "\n",
        capture_output=True, text=True, check=True,
    )
    bridge_resp = json.loads(bridge_proc.stdout.strip())
    assert bridge_resp["protocol_version"] == "kernel_bridge_port_2"
    assert bridge_resp["ok"] is False
    assert "protocol_version" in bridge_resp["error"]["message"]


def test_dev_audit_p0_p1_contract_and_loader_alignment(tmp_path, monkeypatch):
    """Regression coverage for settled-orphan/conflict schemas, plugin env override, numeric job sorting, and resource validation."""
    import hashlib
    from jsonschema import Draft202012Validator
    from coragent_packaging.manifests._resources import ResourceValidationError, validate_resources
    from research_agent.application import execution, job_state
    from research_agent.foundation import plugin_snapshot

    catalog = json.loads((ROOT / "backend/src/research_agent/application/command_catalog.json").read_text(encoding="utf-8"))
    by_id = {entry["id"]: entry for entry in catalog["commands"]}

    # 1. Settled-orphan and conflict return shapes validate against command_catalog result schemas
    assert Draft202012Validator(by_id["job_start"]["result"]).is_valid({
        "job_id": "job_1",
        "state": "failed",
        "error": "dispatch abandoned by operator",
        "error_code": "dispatch_abandoned_by_operator",
    })
    assert Draft202012Validator(by_id["job_status"]["result"]).is_valid({
        "job_id": "job_1",
        "state": "failed",
        "platform": "local/main",
        "error": "dispatch abandoned by operator",
        "error_code": "dispatch_abandoned_by_operator",
        "operator_reason": "lost owner",
        "operator_request_id": "op_1",
        "settled_at": "2026-12-29T00:00:00Z",
    })
    assert Draft202012Validator(by_id["job_status"]["result"]).is_valid({
        "job_id": "job_1",
        "state": "failed",
        "platform": "local/main",
        "error": "dispatch conflict requires reconciliation",
        "error_code": "dispatch_conflict",
        "execution_conflict": "late_receipt_after_operator_settlement",
        "late_receipt": {"job_id": "job_1"},
    })
    assert Draft202012Validator(by_id["job_logs"]["result"]).is_valid({
        "job_id": "job_1",
        "platform": "local/main",
        "stream": "stdout",
        "source": "local",
        "available": False,
        "text": "",
        "offset": 0,
        "size_bytes": 0,
        "identity": None,
        "reset": False,
        "truncated": False,
        "eof": True,
        "state": "unknown",
        "finished": False,
        "execution_conflict": "late_receipt_after_operator_settlement",
    })

    # 2. list_execution_summaries sorts numerically (job_2 before job_10) and rejects symlinks
    jobs_dir = tmp_path / "ws" / "operations" / "jobs"
    exec_dir = tmp_path / "ws" / "operations" / "executions"
    jobs_dir.mkdir(parents=True)
    exec_dir.mkdir(parents=True)
    for jid in ("job_10", "job_2", "job_1"):
        (jobs_dir / f"{jid}.json").write_text(json.dumps({"job_id": jid, "node_id": None, "node_revision": None}), encoding="utf-8")
        (exec_dir / f"{jid}.json").write_text(json.dumps({"job_id": jid, "state": "running", "collection_state": "not_collected"}), encoding="utf-8")
    summaries = job_state.list_execution_summaries(tmp_path / "ws")
    assert [row["job_id"] for row in summaries] == ["job_1", "job_2", "job_10"]

    # 3. settle_orphan enforces canonical IDENTIFIER regex on request_id
    with pytest.raises(ValueError, match="operator_request_id_required"):
        execution.settle_orphan(tmp_path / "ws", {"job_id": "job_1", "reason": "abandoned", "request_id": "bad id with spaces"})

    # 4. plugin_snapshot action=environment respects CORAGENT_PLUGIN_<ID>_CONFIG even without config_dir
    #    and propagates the override path so credentials and config cannot diverge.
    cfg_file = tmp_path / "custom-smtp.toml"
    cfg_file.write_text('password_env = "TEST_EMAIL_SECRET"\n', encoding="utf-8")
    cfg_file.chmod(0o600)
    monkeypatch.setenv("CORAGENT_PLUGIN_EMAIL_CONFIG", str(cfg_file))
    monkeypatch.setenv("TEST_EMAIL_SECRET", "s3cr3t-value")
    email_plugin = plugin_snapshot.verify_plugin(ROOT / "packs/email")
    env_result = plugin_snapshot.resolve_request({
        "action": "environment",
        "root": str(ROOT / "packs/email"),
        "expected_digest": email_plugin["digest"],
        "tool": "check",
    })
    assert env_result == {
        "CORAGENT_PLUGIN_EMAIL_CONFIG": str(cfg_file),
        "TEST_EMAIL_SECRET": "s3cr3t-value",
    }

    # 4b. apps/cli/job_manager.py tick_batch accepts --endpoint and --items and runs cleanly
    batch_ws = tmp_path / "batch_ws"
    batch_ws.mkdir()
    tick_proc = subprocess.run(
        [
            sys.executable, str(ROOT / "apps/cli/job_manager.py"),
            "tick_batch",
            "--root", str(batch_ws),
            "--endpoint", "sha256:" + "a" * 64,
            "--items", json.dumps([{"workspace": str(batch_ws), "monitor_id": "monitor_1"}]),
        ],
        capture_output=True, text=True, check=True,
    )
    tick_payload = json.loads(tick_proc.stdout)
    assert len(tick_payload["items"]) == 1
    assert tick_payload["items"][0]["monitor_id"] == "monitor_1"
    assert tick_payload["items"][0]["registration_errors"] == []

    # 5. validate_resources rejects unlisted extra files injected under skills/core or prompts
    pkg = tmp_path / "pkg"
    (pkg / "packaging/coragent_packaging/manifests").mkdir(parents=True)
    (pkg / "skills/core/demo").mkdir(parents=True)
    (pkg / "apps/agent/prompts").mkdir(parents=True)
    skill_bytes = b"# demo\n"
    prompt_bytes = b"# prompt\n"
    (pkg / "skills/core/demo/SKILL.md").write_bytes(skill_bytes)
    (pkg / "apps/agent/prompts/coragent.md").write_bytes(prompt_bytes)
    (pkg / "package.json").write_text(json.dumps({"pi": {"skills": ["./skills/core"]}}), encoding="utf-8")
    (pkg / "packaging/coragent_packaging/manifests/resources.json").write_text(json.dumps({
        "schema_version": "coragent-resources/1",
        "files": {
            "skills/core/demo/SKILL.md": "sha256:" + hashlib.sha256(skill_bytes).hexdigest(),
            "apps/agent/prompts/coragent.md": "sha256:" + hashlib.sha256(prompt_bytes).hexdigest(),
        },
    }), encoding="utf-8")
    validate_resources(pkg)
    (pkg / "skills/core/demo/INJECTED.md").write_text("rogue", encoding="utf-8")
    with pytest.raises(ResourceValidationError, match="unlisted package resource"):
        validate_resources(pkg)


def test_gc_retains_legacy_handler_routes_and_config(tmp_path):
    root, workspaces = tmp_path / "install", tmp_path / "workspaces"
    config = root / "config/config.toml"
    config.parent.mkdir(parents=True)
    config.write_text(f'schema_version = 1\n[paths]\nworkspace_root = "{workspaces}"\n')
    old, configured, unused, current = [
        _plugins.install_plugin(root, str(_make_simple_plugin(tmp_path / marker, "batch", marker)))
        for marker in ("old", "configured", "unused", "current")
    ]
    job = workspaces / "ws/operations/jobs/job_1.json"
    job.parent.mkdir(parents=True)
    alias = tmp_path / "alias"
    alias.symlink_to(root, target_is_directory=True)
    handler = alias / Path(old["path"]).relative_to(root) / "scripts/tri.py"
    job.write_text(json.dumps({"route": {"handler": ["python3", str(handler)]}}))
    with config.open("a") as stream:
        stream.write(f'\n[execution]\nschema_version = 2\n[execution.platforms.site.schedulers.main]\nhandler = ["python3", "{configured["path"]}/scripts/tri.py"]\n')
    result = _plugins.gc_plugins(root, dry_run=True)
    assert result["removed"] == ["batch/" + unused["digest"][7:]]
    assert sorted(result["kept"]) == sorted("batch/" + row["digest"][7:] for row in (old, configured, current))


@pytest.mark.parametrize("source", ["platform", "generated", "job"])
def test_gc_skips_ssh_handler_paths_but_retains_explicit_pins(tmp_path, source, monkeypatch):
    root, workspaces = tmp_path / "install", tmp_path / "workspaces"
    config = root / "config/config.toml"
    config.parent.mkdir(parents=True)
    config.write_text(f'schema_version = 1\n[paths]\nworkspace_root = "{workspaces}"\n')
    layout = app_paths(root)
    versions = layout.plugins / ".versions/batch"
    pinned, remote, local = [versions / (letter * 64) for letter in "abc"]
    for path in (pinned, remote, local):
        path.mkdir(parents=True)
    # A remote argv may coincide with a real local revision or an
    # inaccessible local path. Neither is evidence of a local handler.
    remote_only = tmp_path / "remote-only"
    resolve = Path.resolve

    def reject_remote_path(path, *args, **kwargs):
        if path == remote_only:
            pytest.fail("SSH path was resolved on the local machine")
        return resolve(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", reject_remote_path)
    argv = [str(remote_only), str(remote / "handler")]
    if source != "job":
        path = config if source == "platform" else layout.job_config
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as stream:
            stream.write(f'[execution]\nschema_version = 2\n[execution.platforms.cluster]\n'
                         f'transport = "ssh"\nssh_host = "example"\n'
                         f'schedulers.main.handler = {json.dumps(argv)}\n')
    job = workspaces / "ws/operations/jobs/job_1.json"
    job.parent.mkdir(parents=True)
    job.write_text(json.dumps({"route": {"transport": "ssh", "adapter": "batch.queue",
        "handler": argv if source == "job" else ["remote"],
        "adapter_pin": {"digest": "sha256:" + pinned.name}}}))
    (job.parent / "job_2.json").write_text(json.dumps({
        "route": {"transport": "local", "handler": [str(local / "handler")]}}))
    result = _plugins.gc_plugins(root, dry_run=True)
    assert result["removed"] == ["batch/" + remote.name]
    assert sorted(result["kept"]) == ["batch/" + pinned.name, "batch/" + local.name]


@pytest.mark.parametrize("kind", ["symlink", "dangling", "directory", "corrupt"])
def test_gc_rejects_unsafe_generated_job_config_before_removing_revisions(tmp_path, kind):
    root = tmp_path / "install"
    layout = app_paths(root)
    unused = layout.plugins / ".versions/batch" / ("a" * 64)
    unused.mkdir(parents=True)
    config = layout.job_config
    config.parent.mkdir(parents=True, exist_ok=True)
    if kind == "directory":
        config.mkdir()
    elif kind == "corrupt":
        config.write_text("[execution")
    else:
        target = tmp_path / "other.toml"
        if kind == "symlink":
            target.write_text("[execution]")
        config.symlink_to(target)
    with pytest.raises(ValueError, match="cannot gc plugins while generated job config"):
        _plugins.gc_plugins(root)
    assert unused.is_dir()


def test_gc_retains_generated_handler_while_source_config_changes(tmp_path):
    root = tmp_path / "install"
    layout = app_paths(root)
    old = layout.plugins / ".versions/batch" / ("a" * 64)
    old.mkdir(parents=True)
    layout.job_config.parent.mkdir(parents=True, exist_ok=True)
    layout.job_config.write_text(f'[execution.platforms.site.schedulers.main]\nhandler = ["{old}/handler"]\n')
    assert _plugins.gc_plugins(root, dry_run=True)["kept"] == ["batch/" + old.name]


def test_web_and_core_verify_the_whole_artifact_before_returning_a_page(tmp_path, monkeypatch):
    from research_agent.application.api import execute
    from research_agent.artifacts import PayloadStore
    root = tmp_path / "study"
    initialize_workspace(root, "study", "research")
    admit_research_workspace(root)
    artifact = execute("artifact_create", root, {"name": "example", "content": "original"})
    ref = artifact["artifact_id"]
    monkeypatch.setattr(PayloadStore, "read_bytes", lambda *a, **k: pytest.fail("unbounded read"))
    def preview():
        return web._route({"source_root": str(root)}, "artifact/" + ref, {"limit": "2"})
    page = preview()
    assert (page["content"], page["next_offset"]) == ("or", 2)
    assert "location" not in page["manifest"]
    (root / "artifacts" / ref / "payload").write_bytes(b"originaL")
    with pytest.raises(web.ResearchWebError, match="artifact_integrity_mismatch"):
        preview()
    with pytest.raises(ValueError, match="artifact_integrity_mismatch"):
        execute("artifact_read", root, {"artifact_id": ref, "limit": 2})


def test_job_start_modes_match_public_and_backend_schemas():
    tools = json.loads((ROOT / "apps/agent/tools/tool-schemas.json").read_text())["tools"]
    commands = json.loads((ROOT / "backend/src/research_agent/application/command_catalog.json").read_text())["commands"]
    file = {"request_file": "request.json", "request_sha256": "a" * 64}
    direct = {"command": ["true"]}
    prepared = {"prepared_ref": "prepared_1"}
    validator = {"validator_id": "site.test", "validator_version": "1", "input_artifact_ids": ["art_1"]}
    for schema in [tools["job_start"], next(c["schema"] for c in commands if c["id"] == "job_start")]:
        check = Draft202012Validator(schema)
        for mode in [direct, prepared, file, validator]:
            check.validate({"node_id": "node_1", **mode})
        for mixed in [direct | prepared, direct | validator, prepared | file, file | {"submission": {}},
                      file | {"request_sha256": None}, file | {"request_sha256": "bad"},
                      prepared | {"work_id": "work"}, direct | {"request_sha256": "a" * 64},
                      direct | {"metadata": {"execution_binding": {"environment": "x"}}},
                      direct | {"metadata": {"resources": {"gpus": 1}}}]:
            assert not check.is_valid({"node_id": "node_1", **mixed})


@pytest.mark.parametrize("args, expected", [
    ({"prepared_ref": "prepared_1", "request_file": "job.json"}, "prepared_override_forbidden: remove top-level request_file"),
    ({"command": ["true"], "request_file": "job.json"}, "prepared_override_forbidden: remove top-level command"),
    ({"prepared_ref": "prepared_1", "command": []}, "prepared_override_forbidden: remove top-level command"),
    ({"request_file": "job.json"}, "prepared_request_digest_required"),
    ({"request_file": "job.json", "request_sha256": "bad"}, "schema_field_invalid: job_start request_sha256"),
])
def test_prepared_request_errors_prioritize_forbidden_fields(args, expected):
    from research_agent.application.api import CommandError, validate_command_params
    with pytest.raises(CommandError, match=expected):
        validate_command_params("job_start", args)
