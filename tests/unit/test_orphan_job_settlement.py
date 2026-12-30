import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from research_agent.application.execution import dispatch
from research_agent.application.job_manager import command
from tests.unit.test_job_recovery import workspace


def _orphan(root: Path, *, job_id="job_1", platform="local/main"):
    workspace(root)
    cwd = root / "runs" / "jobs" / job_id
    cwd.mkdir(parents=True)
    (root / "operations" / "jobs").mkdir(parents=True, exist_ok=True)
    (cwd / "spec.json").write_text(json.dumps({"job_id": job_id}))
    intent = {
        "schema_version": "job_intent/4",
        "job_id": job_id,
        "platform": platform,
        "cwd": str(cwd),
        "command": ["true"],
    }
    (root / "operations" / "jobs" / f"{job_id}.json").write_text(json.dumps(intent))
    return intent


def _monitor(root: Path, job_id="job_1"):
    folder = root / "operations" / "monitors" / "monitor_1"
    (folder / "deliveries").mkdir(parents=True)
    binding = {
        "schema_version": "coragent-job-monitor/2", "monitor_id": "monitor_1",
        "workspace_id": "ws_jobs", "job_id": job_id, "job_digest": "sha256:" + "a" * 64,
        "session_id": "session_1", "user_task_id": None, "node_id": None,
        "node_revision": None, "wake_policy": "next_run", "notify_policy": "none",
        "created_at": "2026-12-19T00:00:00Z", "sequence": 0, "last_state": None,
    }
    (folder / "binding.json").write_text(json.dumps(binding))
    (folder / "deliveries" / "event_1.json").write_text(json.dumps({
        "schema_version": "coragent-job-monitor-delivery/2", "event_id": "event_1",
        "session_id": "session_1", "request_id": "job-wake:event_1", "delivered": False,
    }))


@pytest.mark.parametrize("with_gap", [False, True])
def test_settle_orphan_records_audited_failure_and_keeps_outbox(tmp_path, monkeypatch, with_gap):
    _orphan(tmp_path)
    _monitor(tmp_path)
    execution_path = tmp_path / "operations/executions/job_1.json"
    if with_gap:
        execution_path.parent.mkdir(exist_ok=True)
        execution_path.write_text(json.dumps({
            "schema_version": "job-execution/1", "job_id": "job_1", "platform": "local/main",
            "state": "unknown", "collection_state": "not_collected",
            "observation_gap": {"since": "2026-12-19T00:00:00Z", "receipt_missing": True},
        }))
    monkeypatch.setattr("research_agent.application.execution._recorded_job_manager",
                        lambda *_: SimpleNamespace(platforms={"local/main": SimpleNamespace(recover_receipt=lambda *_: None)}))

    result = dispatch("settle_orphan", {"workspace_root": str(tmp_path), "job_id": "job_1",
                                         "reason": "dispatch owner was retired", "request_id": "op_1"})

    assert result["state"] == "failed" and result["settled"] is True
    execution = json.loads(execution_path.read_text())
    assert "observation_gap" not in execution
    assert execution["error_code"] == "dispatch_abandoned_by_operator"
    assert execution["operator_reason"] == "dispatch owner was retired"
    binding = json.loads((tmp_path / "operations/monitors/monitor_1/binding.json").read_text())
    delivery = json.loads((tmp_path / "operations/monitors/monitor_1/deliveries/event_1.json").read_text())
    assert binding["last_state"] == "failed"
    assert binding["sequence"] >= 1
    assert delivery["delivered"] is True
    assert delivery["error"] == "dispatch_abandoned_by_operator"
    assert (tmp_path / "operations/jobs/job_1.json").is_file()
    assert list((tmp_path / "operations/events").glob("*.json"))

    # Monitor must be retired from observations and tick must not overwrite with unknown/conflict.
    assert command(tmp_path, "observations", {})["observations"] == []
    monkeypatch.setattr("research_agent.application.job_manager._recorded_job_manager",
                        lambda *_: SimpleNamespace(platforms={"local/main": SimpleNamespace()}))
    ticked = command(tmp_path, "tick", {})
    assert ticked["registration_errors"] == []
    assert ticked["monitors"] == [{"monitor_id": "monitor_1", "state": "failed"}]

    # Subsequent job_status and job_reconcile return settled failed state without job_terminal_conflict.
    for op in ("status", "reconcile"):
        res = dispatch(op, {"workspace_root": str(tmp_path), "job_id": "job_1"})
        assert res["state"] == "failed"
        assert res["error_code"] == "dispatch_abandoned_by_operator"
    after = json.loads(execution_path.read_text())
    assert "observation_gap" not in after
    assert after["state"] == "failed"
    assert after["execution_conflict"] is None


def test_settle_orphan_is_idempotent_and_rejects_receipt_or_recovery(tmp_path, monkeypatch):
    _orphan(tmp_path)
    monkeypatch.setattr("research_agent.application.execution._recorded_job_manager",
                        lambda *_: SimpleNamespace(platforms={"local/main": SimpleNamespace(recover_receipt=lambda *_: None)}))
    first = dispatch("settle_orphan", {"workspace_root": str(tmp_path), "job_id": "job_1",
                                        "reason": "lost owner", "request_id": "op_1"})
    # Idempotent replay succeeds even if remote recovery is no longer reachable.
    monkeypatch.setattr("research_agent.application.execution._recorded_job_manager",
                        lambda *_: (_ for _ in ()).throw(RuntimeError("remote unreachable")))
    second = dispatch("settle_orphan", {"workspace_root": str(tmp_path), "job_id": "job_1",
                                         "reason": "lost owner", "request_id": "op_1"})
    assert first["settled"] is True and second["settled"] is True and second["idempotent"] is True
    assert second["settled_at"] == first["settled_at"] and second["request_id"] == first["request_id"]

    # A different operator request_id must be rejected instead of pretending idempotent success.
    with pytest.raises(ValueError, match="orphan_already_settled"):
        dispatch("settle_orphan", {"workspace_root": str(tmp_path), "job_id": "job_1",
                                    "reason": "lost owner", "request_id": "op_other"})
    # Reusing the same request_id with a different reason must also fail.
    with pytest.raises(ValueError, match="orphan_request_id_reused"):
        dispatch("settle_orphan", {"workspace_root": str(tmp_path), "job_id": "job_1",
                                    "reason": "different explanation", "request_id": "op_1"})

    _orphan(tmp_path, job_id="job_2")
    (tmp_path / "runs/jobs/job_2/receipt.json").write_text("{}")
    with pytest.raises(ValueError, match="orphan_receipt_present"):
        dispatch("settle_orphan", {"workspace_root": str(tmp_path), "job_id": "job_2",
                                    "reason": "receipt exists", "request_id": "op_2"})

    _orphan(tmp_path, job_id="job_3")
    monkeypatch.setattr("research_agent.application.execution._recorded_job_manager",
                        lambda *_: SimpleNamespace(platforms={"local/main": SimpleNamespace(
                            recover_receipt=lambda *_: object())}))
    with pytest.raises(ValueError, match="orphan_remote_recovered"):
        dispatch("settle_orphan", {"workspace_root": str(tmp_path), "job_id": "job_3",
                                    "reason": "remote still owns it", "request_id": "op_3"})


def test_settle_orphan_validates_operator_basis_and_exact_id(tmp_path):
    _orphan(tmp_path)
    for params, message in [
        ({"job_id": "job_1", "reason": " ", "request_id": "op_1"}, "operator_reason_required"),
        ({"job_id": "job_1", "reason": "why", "request_id": ""}, "operator_request_id_required"),
        ({"job_id": "job_999", "reason": "why", "request_id": "op_1"}, "job_not_found"),
    ]:
        with pytest.raises(ValueError, match=message):
            dispatch("settle_orphan", {"workspace_root": str(tmp_path), **params})


def test_job_manager_bridge_exposes_settle_orphan(tmp_path, monkeypatch):
    from research_agent.application import bridge_worker

    _orphan(tmp_path)
    monkeypatch.setattr("research_agent.application.execution._recorded_job_manager",
                        lambda *_: SimpleNamespace(platforms={"local/main": SimpleNamespace(recover_receipt=lambda *_: None)}))
    result = bridge_worker.dispatch("job_manager", {
        "workspace_root": str(tmp_path), "action": "settle_orphan",
        "args": {"job_id": "job_1", "reason": "bridge cleanup", "request_id": "op_bridge"},
    })
    assert result["settled"] is True


def test_settle_orphan_accepts_initial_submitted_execution_state(tmp_path, monkeypatch):
    _orphan(tmp_path, job_id="job_4")
    (tmp_path / "operations" / "executions").mkdir(parents=True, exist_ok=True)
    (tmp_path / "operations" / "executions" / "job_4.json").write_text(json.dumps({
        "schema_version": "job-execution/1",
        "job_id": "job_4",
        "platform": "local/main",
        "state": "submitted",
        "collection_state": "not_collected",
    }))
    monkeypatch.setattr("research_agent.application.execution._recorded_job_manager",
                        lambda *_: SimpleNamespace(platforms={"local/main": SimpleNamespace(recover_receipt=lambda *_: None)}))
    result = dispatch("settle_orphan", {"workspace_root": str(tmp_path), "job_id": "job_4",
                                         "reason": "interrupted during ssh staging", "request_id": "op_4"})
    assert result["settled"] is True
    assert result["state"] == "failed"


def test_launcher_job_subcommand_rewrites_argv_before_reexec(tmp_path, monkeypatch):
    import os
    import runpy
    import sys

    repo_root = Path(__file__).resolve().parents[2]
    monkeypatch.syspath_prepend(str(repo_root / "apps/cli"))
    launcher_mod = runpy.run_path(str(repo_root / "apps/cli/launcher.py"))
    captured = {}

    def fake_run_path(path):
        captured["path"] = path
        captured["argv"] = list(sys.argv)
        captured["install_root"] = os.environ.get("CORAGENT_INSTALL_ROOT")
        return {"main": lambda argv: (captured.setdefault("main_argv", list(argv)), 0)[1]}

    monkeypatch.setattr(runpy, "run_path", fake_run_path)
    original_argv = list(sys.argv)
    rc = launcher_mod["main"]([
        "--install-root", str(tmp_path), "--", "job", "settle-orphan",
        "--workspace", str(tmp_path / "ws"), "--job-id", "job_1",
        "--reason", "operator audit", "--request-id", "req_1",
    ])
    assert rc == 0
    assert captured["path"] == str(repo_root / "apps/cli/job.py")
    assert captured["argv"] == [
        str(repo_root / "apps/cli/job.py"), "settle-orphan",
        "--workspace", str(tmp_path / "ws"), "--job-id", "job_1",
        "--reason", "operator audit", "--request-id", "req_1",
    ]
    assert captured["main_argv"] == captured["argv"][1:]
    assert captured["install_root"] == str(tmp_path.resolve())
    assert sys.argv == original_argv


def test_job_cli_selects_explicit_host_or_local_workspace(tmp_path, monkeypatch, capsys):
    import runpy
    from research_agent.bootstrap import installation_maintenance, launcher, session_guard

    repo = Path(__file__).resolve().parents[2]
    monkeypatch.syspath_prepend(str(repo / "apps/cli"))
    import _bootstrap
    monkeypatch.setattr(_bootstrap, "bootstrap_python_package", lambda *args, **kwargs: None)
    job = runpy.run_path(str(repo / "apps/cli/job.py"))["main"]
    args = ["settle-orphan", "--job-id", "job_1", "--request-id", "op", "--reason", "operator decision"]
    root = tmp_path / "workspace"
    root.mkdir()
    _orphan(root)
    adapter = SimpleNamespace(recover_receipt=lambda *_: None)
    monkeypatch.setattr("research_agent.application.execution._recorded_job_manager",
                        lambda *_: SimpleNamespace(platforms={"local/main": adapter}))
    for flag in ("--workspace-root", "--workspace"):
        assert job([*args, flag, str(root)]) == 0
        assert json.loads(capsys.readouterr().out)["settled"] is True

    for package, expected_release in [
        (tmp_path / "releases/test-suite/agent", "test-suite"),
        (tmp_path / "releases/test-suite", "test-suite"),
        (tmp_path / "source-checkout", ""),
    ]:
        installation = SimpleNamespace(root=tmp_path, package_root=package)
        monkeypatch.setenv("CORAGENT_INSTALL_ROOT", str(tmp_path))
        monkeypatch.setattr(installation_maintenance, "assert_installation_available", lambda root: None)
        monkeypatch.setattr(launcher, "resolve_installation", lambda *args, inst=installation: inst)
        monkeypatch.setattr(session_guard, "require_guarded_installation", lambda root: None)
        monkeypatch.setattr(launcher, "ensure_host_running", lambda installation: tmp_path / "host.sock")
        monkeypatch.setattr(launcher, "_node_binary", lambda: "/node")
        calls = []
        monkeypatch.setattr(launcher, "exec_pi", lambda cmd, cwd: calls.append((cmd, cwd)))
        job([*args, "--workspace-id", "project-a"])
        assert calls == [(["/node", str(repo / "apps/agent/host/jobs/settle-orphan.mjs"),
                           str(tmp_path / "host.sock"), expected_release, "project-a", "job_1", "operator decision", "op"], tmp_path)]


def test_settle_orphan_rejects_active_dispatch_lease(tmp_path):
    from research_agent.application.execution_staging import acquire_dispatch_lease

    _orphan(tmp_path, job_id="job_1")
    with acquire_dispatch_lease(tmp_path, "job_1"):
        with pytest.raises(ValueError, match="orphan_dispatch_in_progress"):
            dispatch("settle_orphan", {
                "workspace_root": str(tmp_path), "job_id": "job_1",
                "reason": "premature operator settle", "request_id": "op_race_1",
            })


def test_late_receipt_after_operator_settlement_cancels_and_records_conflict(tmp_path, monkeypatch):
    from research_agent.application import execution_start
    from research_agent.jobs.models import JobReceipt

    workspace(tmp_path)
    cwd = tmp_path / "runs" / "jobs" / "job_1"
    cwd.mkdir(parents=True, exist_ok=True)
    intent = {
        "schema_version": "job_intent/4", "job_id": "job_1",
        "platform": "local/main", "cwd": str(cwd), "command": ["true"],
    }
    spec = SimpleNamespace(job_id="job_1", command=("true",), cwd=cwd, outputs=(), metadata={})
    cancelled = []

    class RacingRuntime:
        def job_start(self, _spec, platform=None):
            # Simulate an out-of-band operator settlement committing before receipt returns.
            (tmp_path / "operations/executions").mkdir(parents=True, exist_ok=True)
            (tmp_path / "operations/executions/job_1.json").write_text(json.dumps({
                "schema_version": "job-execution/1", "job_id": "job_1",
                "platform": "local/main", "state": "failed",
                "error_code": "dispatch_abandoned_by_operator",
                "operator_request_id": "op_before_receipt",
                "operator_reason": "settled while remote was slow",
                "execution_conflict": None,
            }))
            return JobReceipt(
                job_id="job_1", platform="local/main", submitted_at="2026-12-20T00:00:00Z",
                command=("true",), cwd=str(cwd), metadata={},
            )

        def job_cancel(self, receipt):
            cancelled.append(receipt.job_id)

    monkeypatch.setattr("research_agent.application.execution_environment.check_binding", lambda *a, **kw: None)
    monkeypatch.setattr(execution_start, "_admit_start", lambda *a, **kw: None)
    monkeypatch.setattr(execution_start, "_prepare_start", lambda *a, **kw: (spec, intent, "req_race"))
    monkeypatch.setattr(execution_start, "_start_result", lambda receipt, _intent: {"job_id": receipt.job_id, "state": "submitted"})

    with pytest.raises(execution_start.JobSubmissionError, match="dispatch_conflict"):
        execution_start._start(tmp_path, RacingRuntime(), {"request_id": "req_race"})

    assert cancelled == ["job_1"]
    ex = json.loads((tmp_path / "operations/executions/job_1.json").read_text())
    assert ex["execution_conflict"] == "late_receipt_after_operator_settlement"
    assert ex["late_receipt"]["job_id"] == "job_1"
    (tmp_path / "operations/jobs").mkdir(parents=True, exist_ok=True)
    (tmp_path / "operations/jobs/job_1.json").write_text(json.dumps(intent))
    monkeypatch.setattr(
        "research_agent.application.execution._recorded_job_manager",
        lambda *_: SimpleNamespace(platforms={}),
    )
    status = dispatch("status", {"workspace_root": str(tmp_path), "job_id": "job_1"})
    assert status["error_code"] == "dispatch_conflict"
    assert status["execution_conflict"] == "late_receipt_after_operator_settlement"
    assert json.loads(
        (tmp_path / "operations/executions/job_1.json").read_text()
    )["execution_conflict"] == "late_receipt_after_operator_settlement"

    # Even when receipt.json was written to disk by the late dispatcher, status and reconcile
    # must still preserve and surface the late_receipt_after_operator_settlement conflict.
    (cwd / "receipt.json").write_text(json.dumps({
        "job_id": "job_1", "platform": "local/main", "submitted_at": "2026-12-20T00:00:00Z",
        "command": ["true"], "cwd": str(cwd), "metadata": {},
    }))
    for op in ("status", "reconcile"):
        res = dispatch(op, {"workspace_root": str(tmp_path), "job_id": "job_1"})
        assert res["error_code"] == "dispatch_conflict"
        assert res["execution_conflict"] == "late_receipt_after_operator_settlement"
    assert json.loads(
        (tmp_path / "operations/executions/job_1.json").read_text()
    )["execution_conflict"] == "late_receipt_after_operator_settlement"


def test_settle_orphan_concurrent_second_check_returns_idempotent_receipt(tmp_path, monkeypatch):
    from contextlib import contextmanager
    from research_agent.application import execution

    _orphan(tmp_path, job_id="job_1")
    _monitor(tmp_path, job_id="job_1")
    monkeypatch.setattr(
        "research_agent.application.execution._recorded_job_manager",
        lambda *_: SimpleNamespace(platforms={"local/main": SimpleNamespace(recover_receipt=lambda *_: None)}),
    )

    real_lease = __import__(
        "research_agent.application.execution_staging", fromlist=["acquire_dispatch_lease"]
    ).acquire_dispatch_lease

    @contextmanager
    def racing_lease(root, job_id, *, message):
        # Simulate a concurrent settlement committing between the first check and lease acquisition.
        execution._commit_orphan_settlement(root, {
            "intent": json.loads((root / "operations/jobs/job_1.json").read_text()),
            "reason": "lost owner",
            "operator_request_id": "op_race",
            "request_id": "job.orphan_settlement:job_1:op_race",
        })
        with real_lease(root, job_id, message=message):
            yield

    monkeypatch.setattr("research_agent.application.execution_staging.acquire_dispatch_lease", racing_lease)
    result = dispatch("settle_orphan", {
        "workspace_root": str(tmp_path), "job_id": "job_1",
        "reason": "lost owner", "request_id": "op_race",
    })
    assert result["settled"] is True
    assert result["idempotent"] is True
    assert result["request_id"] == "op_race"
    assert result["session_id"] == "session_1"


def test_settle_orphan_idempotent_replay_survives_corrupt_or_missing_binding(tmp_path, monkeypatch):
    _orphan(tmp_path, job_id="job_1")
    _monitor(tmp_path, job_id="job_1")
    monkeypatch.setattr(
        "research_agent.application.execution._recorded_job_manager",
        lambda *_: SimpleNamespace(platforms={"local/main": SimpleNamespace(recover_receipt=lambda *_: None)}),
    )

    first = dispatch("settle_orphan", {
        "workspace_root": str(tmp_path), "job_id": "job_1",
        "reason": "lost owner", "request_id": "op_corrupt_1",
    })
    assert first["session_id"] == "session_1"

    # Corrupt binding.json after settlement; idempotent replay must still succeed using persisted record.
    binding_path = tmp_path / "operations/monitors/monitor_1/binding.json"
    binding_path.write_text('{"schema_version": "broken/999"}\n', encoding="utf-8")
    replayed_corrupt = dispatch("settle_orphan", {
        "workspace_root": str(tmp_path), "job_id": "job_1",
        "reason": "lost owner", "request_id": "op_corrupt_1",
    })
    assert replayed_corrupt["settled"] is True
    assert replayed_corrupt["idempotent"] is True
    assert replayed_corrupt["session_id"] == "session_1"

    # Delete binding.json altogether; idempotent replay still succeeds.
    binding_path.unlink()
    replayed_missing = dispatch("settle_orphan", {
        "workspace_root": str(tmp_path), "job_id": "job_1",
        "reason": "lost owner", "request_id": "op_corrupt_1",
    })
    assert replayed_missing["settled"] is True
    assert replayed_missing["idempotent"] is True
    assert replayed_missing["session_id"] == "session_1"

    # Legacy settled record without owner_session_id still replays cleanly without session_id.
    exec_path = tmp_path / "operations/executions/job_1.json"
    stored = json.loads(exec_path.read_text(encoding="utf-8"))
    stored.pop("owner_session_id", None)
    stored.pop("owner_user_task_id", None)
    exec_path.write_text(json.dumps(stored), encoding="utf-8")
    replayed_legacy = dispatch("settle_orphan", {
        "workspace_root": str(tmp_path), "job_id": "job_1",
        "reason": "lost owner", "request_id": "op_corrupt_1",
    })
    assert replayed_legacy["settled"] is True
    assert replayed_legacy["idempotent"] is True
    assert "session_id" not in replayed_legacy


def test_settle_orphan_request_id_matches_host_validation_bounds(tmp_path, monkeypatch):
    _orphan(tmp_path, job_id="job_1")
    monkeypatch.setattr(
        "research_agent.application.execution._recorded_job_manager",
        lambda *_: SimpleNamespace(platforms={"local/main": SimpleNamespace(recover_receipt=lambda *_: None)}),
    )

    for bad_id in (" op_1", "op_1 ", "\top_1\n", "a" * 201, " " + "a" * 200):
        with pytest.raises(ValueError, match="operator_request_id_required"):
            dispatch("settle_orphan", {
                "workspace_root": str(tmp_path), "job_id": "job_1",
                "reason": "lost owner", "request_id": bad_id,
            })

    exact_200 = "a" * 200
    result = dispatch("settle_orphan", {
        "workspace_root": str(tmp_path), "job_id": "job_1",
        "reason": "lost owner", "request_id": exact_200,
    })
    assert result["settled"] is True
    assert result["request_id"] == exact_200


def test_monitor_and_status_defer_while_dispatch_lease_is_active(tmp_path, monkeypatch):
    import subprocess
    import sys
    from research_agent.application import job_manager
    from research_agent.application.execution_staging import acquire_dispatch_lease, is_dispatch_active

    _orphan(tmp_path, job_id="job_1")
    intent = json.loads((tmp_path / "operations/jobs/job_1.json").read_text())
    job_manager.bind(tmp_path, intent, "session_1")
    # Reset execution record to initial "submitted" state as written by _commit_dispatch.
    exec_path = tmp_path / "operations/executions/job_1.json"
    exec_path.parent.mkdir(parents=True, exist_ok=True)
    exec_path.write_text(json.dumps({
        "schema_version": "job-execution/1", "job_id": "job_1",
        "platform": "local/main", "state": "submitted", "collection_state": "not_collected",
    }))
    stub_runtime = SimpleNamespace(
        platforms={"local/main": SimpleNamespace(recover_receipt=lambda *_: None)},
        _platform=lambda *_: SimpleNamespace(),
    )
    monkeypatch.setattr("research_agent.application.execution._recorded_job_manager", lambda *_: stub_runtime)
    monkeypatch.setattr("research_agent.application.job_manager._recorded_job_manager", lambda *_: stub_runtime)

    assert is_dispatch_active(tmp_path, "job_1") is False

    # Same-process active dispatch lease (e.g. slow SSH/rsync job_start in flight).
    with acquire_dispatch_lease(tmp_path, "job_1"):
        assert is_dispatch_active(tmp_path, "job_1") is True
        tick = job_manager.command(tmp_path, "tick", {})
        assert tick["registration_errors"] == []
        assert tick["monitors"] == [{"monitor_id": "monitor_1", "state": "submitted"}]
        assert list((tmp_path / "operations/monitors/monitor_1/events").glob("*.json")) == []
        assert list((tmp_path / "operations/monitors/monitor_1/deliveries").glob("*.json")) == []
        assert json.loads(exec_path.read_text())["state"] == "submitted"

        status = dispatch("status", {"workspace_root": str(tmp_path), "job_id": "job_1"})
        assert status["state"] == "submitted"
        assert status["diagnostics"] == {"dispatch_in_progress": True}
        reconcile = dispatch("reconcile", {"workspace_root": str(tmp_path), "job_id": "job_1"})
        assert reconcile["state"] == "submitted"
        assert reconcile["diagnostics"] == {"dispatch_in_progress": True}
        logs = dispatch("logs", {"workspace_root": str(tmp_path), "job_id": "job_1"})
        assert logs["state"] == "submitted"
        assert logs["finished"] is False
        assert json.loads(exec_path.read_text())["state"] == "submitted"

        with pytest.raises(FileNotFoundError):
            dispatch("cancel", {"workspace_root": str(tmp_path), "job_id": "job_1"})

    # Cross-process active dispatch lease (separate Python process holding flock).
    holder_script = "\n".join([
        "import sys",
        "from pathlib import Path",
        "from research_agent.application.execution_staging import acquire_dispatch_lease",
        "with acquire_dispatch_lease(Path(sys.argv[1]), 'job_1'):",
        "    print('LOCKED', flush=True)",
        "    sys.stdin.readline()",
    ])
    holder = subprocess.Popen(
        [sys.executable, "-c", holder_script, str(tmp_path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout.readline().strip() == "LOCKED", holder.stderr.read()
        assert is_dispatch_active(tmp_path, "job_1") is True
        tick_xproc = job_manager.command(tmp_path, "tick", {})
        assert tick_xproc["monitors"] == [{"monitor_id": "monitor_1", "state": "submitted"}]
        assert list((tmp_path / "operations/monitors/monitor_1/events").glob("*.json")) == []
    finally:
        try:
            holder.stdin.write("\n")
            holder.stdin.flush()
        except BrokenPipeError:
            pass
        holder.wait(timeout=10)
        assert holder.returncode == 0, holder.stderr.read()

    # Once the lease is released with no receipt, tick legitimately reports unknown.
    assert is_dispatch_active(tmp_path, "job_1") is False
    tick_after = job_manager.command(tmp_path, "tick", {})
    assert tick_after["monitors"][0]["state"] == "unknown"
    assert tick_after["monitors"][0]["error"] == "dispatch intent has no receipt; reconcile required"
    assert len(list((tmp_path / "operations/monitors/monitor_1/events").glob("*.json"))) == 1
