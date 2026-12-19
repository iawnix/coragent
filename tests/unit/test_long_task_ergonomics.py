"""Tests for long-task ergonomics: bounded job_status wait, executor artifact inputs, and concurrent bridge."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from unittest import mock

import pytest

from research_agent.application import api as app_api
from research_agent.application import bridge_worker, execution, executors
from research_agent.jobs import JobReceipt, JobState, JobStatus
from research_agent.jobs.config_contract import load_job_config, target_route_digest
from research_agent.research.workspace import admit_research_workspace, initialize_workspace


def _make_workspace(tmp_path: Path, name: str = "ws-ergo") -> Path:
    ws = tmp_path / name
    ws.mkdir(parents=True, exist_ok=True)
    initialize_workspace(ws, name, "research")
    admit_research_workspace(ws)
    return ws


def test_job_status_wait_seconds_polls_until_terminal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws = _make_workspace(tmp_path)
    intent_dir = ws / "operations" / "jobs"
    intent_dir.mkdir(parents=True, exist_ok=True)
    (intent_dir / "job_1.json").write_text(json.dumps({"job_id": "job_1", "platform": "local/main"}))

    calls = 0

    class FakeRuntime:
        def job_status(self, receipt: JobReceipt) -> JobStatus:
            nonlocal calls
            calls += 1
            if calls < 2:
                return JobStatus(job_id=receipt.job_id, platform=receipt.platform, state=JobState.RUNNING)
            return JobStatus(job_id=receipt.job_id, platform=receipt.platform, state=JobState.SUCCEEDED, exit_code=0)

    receipt = JobReceipt(job_id="job_1", platform="local/main", command=("true",), cwd=ws, submitted_at="2026-12-06T00:00:00Z")
    monkeypatch.setattr(execution, "_recorded_job_manager", lambda root, jid: FakeRuntime())
    monkeypatch.setattr(execution, "_receipt", lambda root, params, runtime=None: receipt)
    monkeypatch.setattr(execution, "_commit_result", lambda root, req: req["value"])
    monkeypatch.setattr(execution.time, "sleep", lambda _s: None)

    result = app_api.execute("job_status", ws, {"job_id": "job_1", "wait_seconds": 5})
    assert calls == 2
    assert result["state"] == "succeeded"
    assert result["exit_code"] == 0


def test_executors_missing_runs_jobs_input_includes_artifact_hint(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws = _make_workspace(tmp_path)
    missing = ws / "runs" / "jobs" / "job_5" / "xtbopt.xyz"
    cfg = tmp_path / "job.toml"
    cfg.write_text(
        "[execution]\nschema_version = 2\ndefault_platform = 'local'\n"
        "[execution.platforms.local]\ndefault_scheduler = 'main'\ntransport = 'local'\n"
        f"storage.work_root = {json.dumps(str(tmp_path))}\n"
        "schedulers.main.executor = 'qrun'\nschedulers.main.handler = ['qrun', 'handler']\n"
        "submission = {resources = {cpus = 1, memory_mb = 512}}\n"
        "[execution.platforms.local.bindings.xtb]\ncommand = '/bin/true'\n",
        encoding="utf-8",
    )
    descriptor = {"id": "test.xtb", "version": "1", "backend": "xtb", "runtime": "native", "argv": ["{command}"], "inputs": {"structure": "in.xyz"}, "outputs": []}
    monkeypatch.delenv("CORAGENT_TASK_EXECUTION", raising=False)
    with pytest.raises(ValueError, match=r"executor_input_missing:.*job_collect.*artifact_id"):
        executors._prepare(
            cfg, {"platform": "local", "scheduler_entry": "main"}, tmp_path, descriptor, {}, {"structure": str(missing)}, (),
            dependencies=(), collect=(), work_id=None, input_artifact_ids=(), submission=None,
        )


def test_executors_resolves_artifact_id_input_and_records_provenance(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws = _make_workspace(tmp_path)
    src = ws / "inputs" / "mol.xyz"
    src.parent.mkdir(parents=True, exist_ok=True)
    src.write_text("1\nH\nH 0 0 0\n", encoding="utf-8")
    art = app_api.execute("artifact_register", ws, {"path": str(src), "media_type": "chemical/x-xyz"})
    art_id = art["artifact_id"]

    cfg = tmp_path / "job.toml"
    cfg.write_text(
        "[execution]\nschema_version = 2\ndefault_platform = 'local'\n"
        "[execution.platforms.local]\ndefault_scheduler = 'main'\ntransport = 'local'\n"
        f"storage.work_root = {json.dumps(str(tmp_path))}\n"
        "schedulers.main.executor = 'qrun'\nschedulers.main.handler = ['qrun', 'handler']\n"
        "submission = {resources = {cpus = 1, memory_mb = 512}}\n"
        "[execution.platforms.local.bindings.xtb]\ncommand = '/bin/true'\n",
        encoding="utf-8",
    )
    descriptor = {"id": "test.xtb", "version": "1", "backend": "xtb", "runtime": "native", "argv": ["{command}"], "inputs": {"structure": "in.xyz"}, "outputs": []}
    route_digest = target_route_digest(load_job_config(cfg), "local/main")
    monkeypatch.setenv("CORAGENT_TASK_EXECUTION", json.dumps({
        "workspace_root": str(ws),
        "selection": {"target": {"platform": "local", "scheduler_entry": "main"}, "route_digest": route_digest},
    }))

    prepared = executors._prepare(
        cfg, {"platform": "local", "scheduler_entry": "main"}, tmp_path, descriptor, {}, {"structure": art_id}, (),
        dependencies=(), collect=(), work_id=None, input_artifact_ids=(), submission=None,
    )
    assert art_id in prepared["input_artifact_ids"]
    assert any(item["destination"] == "in.xyz" and item["source"].endswith(f"artifacts/{art_id}/payload") for item in prepared["inputs"])


def test_bridge_worker_executes_concurrent_requests_in_parallel() -> None:
    started = threading.Event()
    both_entered = threading.Event()
    entered = 0
    lock = threading.Lock()
    responses: list[dict] = []

    def fake_dispatch(method: str, payload: dict) -> dict:
        nonlocal entered
        with lock:
            entered += 1
            if entered == 1:
                started.set()
            elif entered >= 2:
                both_entered.set()
        assert both_entered.wait(timeout=3.0), "bridge_worker did not run concurrent requests in parallel"
        return {"echo": payload["n"]}

    lines = [
        json.dumps({"protocol_version": "kernel_bridge_port_2", "id": "r1", "method": "execute_command", "payload": {"workspace_root": "/tmp", "n": 1}}) + "\n",
        json.dumps({"protocol_version": "kernel_bridge_port_2", "id": "r2", "method": "execute_command", "payload": {"workspace_root": "/tmp", "n": 2}}) + "\n",
    ]
    with (
        mock.patch.object(bridge_worker, "dispatch", side_effect=fake_dispatch),
        mock.patch.object(bridge_worker, "_write_response", side_effect=lambda item: responses.append(item)),
        mock.patch.object(sys, "stdin", iter(lines)),
    ):
        bridge_worker.main()

    by_id = {item["id"]: item for item in responses}
    assert set(by_id) == {"r1", "r2"}
    assert by_id["r1"]["ok"] is True and by_id["r1"]["result"] == {"echo": 1}
    assert by_id["r2"]["ok"] is True and by_id["r2"]["result"] == {"echo": 2}


def test_prepare_script_allows_hybrid_binding_and_exposes_backend_command(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mock_environment_probe) -> None:
    script = tmp_path / "custom_ts.py"
    script.write_text("import os\nprint(os.environ['CORAGENT_BACKEND_COMMAND'])\n", encoding="utf-8")
    cfg = tmp_path / "job.toml"
    cfg.write_text(
        "[execution]\nschema_version = 2\ndefault_platform = 'local'\n"
        "[execution.platforms.local]\ndefault_scheduler = 'main'\ntransport = 'local'\n"
        f"storage.work_root = {json.dumps(str(tmp_path))}\n"
        "schedulers.main.executor = 'qrun'\nschedulers.main.handler = ['qrun', 'handler']\n"
        "submission = {resources = {cpus = 1, memory_mb = 512}}\n"
        "[execution.platforms.local.bindings.path_xtb]\ncommand = ['/opt/xtb/bin/xtb']\n"
        "[execution.platforms.local.bindings.path_xtb.python]\n"
        "manager = 'conda'\nconda_executable = '/opt/conda/bin/conda'\nprefix = '/opt/path'\nlock_ref = '/opt/locks/path.lock'\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("CORAGENT_TASK_EXECUTION", raising=False)
    monkeypatch.setenv("CORAGENT_JOB_CONFIG", str(cfg))
    prepared = executors.prepare_script(cfg, {"platform": "local", "scheduler_entry": "main"}, "path_xtb", script)
    assert prepared["environment"] == {}
    guard_script = prepared["command"][2]
    assert "export CORAGENT_BACKEND_COMMAND=/opt/xtb/bin/xtb" in guard_script
    assert "export CORAGENT_BACKEND_COMMAND_ARGV=" in guard_script
    from research_agent.application.execution_environment import check_binding, check_configuration
    check_configuration(prepared)
    check_binding(prepared, probe=False)


def test_collect_outputs_requires_explicit_recursive_flag_for_declared_directory(tmp_path: Path) -> None:
    from research_agent.jobs.outputs import collect_outputs

    res_dir = tmp_path / "results"
    (res_dir / "nested").mkdir(parents=True)
    (res_dir / "summary.json").write_text('{"ok": true}\n', encoding="utf-8")
    (res_dir / "nested" / "data.txt").write_text("hello\n", encoding="utf-8")

    bad_rows, bad_validation = collect_outputs(tmp_path, [{"path": "results", "required": True}])
    assert bad_validation["complete"] is False
    assert [e["error"] for e in bad_validation["errors"]] == ["output_is_directory"]
    assert bad_rows == [{"path": "results", "required": True, "exists": False}]

    rows, validation = collect_outputs(tmp_path, [{"path": "results", "required": True, "recursive": True}])
    assert validation["complete"] is True
    paths = sorted(r["path"] for r in rows)
    assert paths == ["results/nested/data.txt", "results/summary.json"]
    assert all(r["exists"] is True for r in rows)


def test_xtb_ohess_refine_and_ts_verify_workflows(tmp_path: Path) -> None:
    import importlib.util

    xtb_dir = Path(__file__).resolve().parents[2] / "packs/chemical/scripts/xtb"
    sys.path.insert(0, str(xtb_dir))
    spec = importlib.util.spec_from_file_location("xtb_run_mod", xtb_dir / "run.py")
    xtb_run = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(xtb_run)

    # Create a deterministic fake xtb binary simulating:
    # - ohess-refine: pass 0 returns 1 imaginary mode (-120.0 cm-1) + g98.out; pass 1 (after displacement) returns 0 imaginary modes!
    # - ts-verify: --hess returns 1 imaginary mode (-450.0 cm-1) + g98.out; +disp and -disp --ohess relax to two distinct 0-imag minima!
    fake_xtb = tmp_path / "fake_xtb.py"
    fake_xtb.write_text(
        """#!/usr/bin/env python3
import pathlib, sys

args = sys.argv[1:]
xyz = pathlib.Path(args[0]).read_text().splitlines()
comment = xyz[1] if len(xyz) > 1 else ""
coords = [line.split() for line in xyz[2:4]]
x0 = float(coords[0][1])
is_hess_only = "--hess" in args
is_ohess = "--ohess" in args

if is_hess_only:
    # TS candidate at x0 ~ 0.0 -> 1 imaginary mode
    energy, free_e, freq = -10.000000, -9.980000, -450.00
    vib = "$vibrational spectrum\\n 1 a -450.00 10.0\\n 2 a 820.00 5.0\\n$end\\n"
elif "TS +disp" in comment or x0 > 0.05:
    energy, free_e, freq = -10.020000, -10.000000, 310.00
    pathlib.Path("xtbopt.xyz").write_text("2\\nenergy: -10.020000\\nH 0.500000 0.000000 0.000000\\nH -0.500000 0.000000 0.000000\\n")
    vib = "$vibrational spectrum\\n 1 a 310.00 5.0\\n 2 a 900.00 5.0\\n$end\\n"
elif "TS -disp" in comment or x0 < -0.05:
    energy, free_e, freq = -10.035000, -10.015000, 350.00
    pathlib.Path("xtbopt.xyz").write_text("2\\nenergy: -10.035000\\nH -0.800000 0.000000 0.000000\\nH 0.800000 0.000000 0.000000\\n")
    vib = "$vibrational spectrum\\n 1 a 350.00 5.0\\n 2 a 950.00 5.0\\n$end\\n"
else:
    # Initial unrefined seed -> 1 imaginary mode
    energy, free_e, freq = -10.005000, -9.985000, -120.00
    pathlib.Path("xtbopt.xyz").write_text("2\\nenergy: -10.005000\\nH 0.000000 0.000000 0.000000\\nH 1.000000 0.000000 0.000000\\n")
    vib = "$vibrational spectrum\\n 1 a -120.00 5.0\\n 2 a 800.00 5.0\\n$end\\n"

pathlib.Path("vibspectrum").write_text(vib)
pathlib.Path("g98.out").write_text(f''' Harmonic frequencies:
                      1                      2
                        a                      a
 Frequencies --   {freq:8.2f}               850.00
 Atom AN      X      Y      Z        X      Y      Z
   1   1     1.00   0.00   0.00     0.00   1.00   0.00
   2   1    -1.00   0.00   0.00     0.00  -1.00   0.00
''')
conv = "GEOMETRY OPTIMIZATION CONVERGED AFTER 3 ITERATIONS\\n" if is_ohess else ""
pathlib.Path("xtb.out").write_text(f''' * xtb version 6.7.1
   program call : xtb {" ".join(args)}
   Hamiltonian GFN2-xTB
   net charge 0
   unpaired electrons 0
   convergence criteria satisfied after 5 iterations
{conv}   | TOTAL ENERGY {energy:.6f} Eh |
   | GRADIENT NORM 0.000010 Eh/a0 |
   | TOTAL ENTHALPY {energy + 0.01:.6f} Eh |
   | TOTAL FREE ENERGY {free_e:.6f} Eh |
   zero point energy 0.010000 Eh
 * finished run on 2026
''')
""",
        encoding="utf-8",
    )
    fake_xtb.chmod(0o755)
    seed_xyz = tmp_path / "seed.xyz"
    seed_xyz.write_text("2\nseed\nH 0.000000 0.000000 0.000000\nH 1.000000 0.000000 0.000000\n", encoding="utf-8")

    # 1. Test ohess-refine closed-loop imaginary-mode elimination
    out_ref = tmp_path / "out_refine"
    r1 = subprocess.run(
        [sys.executable, str(xtb_dir / "run.py"), "--xyz", str(seed_xyz), "--task", "ohess-refine",
         "--executable", str(fake_xtb), "--output-dir", str(out_ref)],
        capture_output=True, text=True, check=False,
    )
    assert r1.returncode == 0, r1.stderr
    res_ref = json.loads((out_ref / "result.json").read_text())
    assert res_ref["refinement"]["attempts"] == 1
    assert res_ref["refinement"]["eliminated"] is True
    assert res_ref["refinement"]["initial_imaginary_cm-1"] == [-120.0]
    assert res_ref["refinement"]["final_imaginary_cm-1"] == []

    # 2. Test ts-verify closed-loop ±mode endpoint relaxation and barrier calculation
    out_ts = tmp_path / "out_ts"
    r2 = subprocess.run(
        [sys.executable, str(xtb_dir / "run.py"), "--xyz", str(seed_xyz), "--task", "ts-verify",
         "--executable", str(fake_xtb), "--output-dir", str(out_ts)],
        env={**os.environ, "CORAGENT_JOB_CPUS": "2"},
        capture_output=True, text=True, check=False,
    )
    assert r2.returncode == 0, r2.stderr
    res_ts = json.loads((out_ts / "result.json").read_text())
    ver = res_ts["ts_diagnostics"]
    assert ver["has_one_imaginary_mode"] is True
    assert ver["imaginary_frequencies_cm-1"] == [-450.0]
    assert ver["endpoint_plus"]["imaginary_frequency_count"] == 0
    assert ver["endpoint_minus"]["imaginary_frequency_count"] == 0
    assert ver["geometrically_distinct_endpoints"] is True
    assert abs(ver["endpoint_plus"]["delta_e_barrier_kcal"] - 0.02 * 627.5094740631) < 1e-4
    assert abs(ver["endpoint_minus"]["delta_e_barrier_kcal"] - 0.035 * 627.5094740631) < 1e-4


def test_executors_request_summary_excludes_guard_files_and_secrets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mock_environment_probe) -> None:
    script = tmp_path / "post.py"
    script.write_text("print('ok')\n", encoding="utf-8")
    cfg = tmp_path / "job.toml"
    cfg.write_text(
        "[execution]\nschema_version = 2\ndefault_platform = 'local'\n"
        "[execution.platforms.local]\ndefault_scheduler = 'main'\ntransport = 'local'\n"
        f"storage.work_root = {json.dumps(str(tmp_path))}\n"
        "schedulers.main.executor = 'qrun'\nschedulers.main.handler = ['qrun', 'handler']\n"
        "submission = {resources = {cpus = 2, memory_mb = 1024}}\n"
        "[execution.platforms.local.bindings.path_xtb]\ncommand = ['/opt/xtb/bin/xtb']\n"
        "[execution.platforms.local.bindings.path_xtb.python]\n"
        "manager = 'conda'\nconda_executable = '/opt/conda/bin/conda'\nprefix = '/opt/path'\nlock_ref = '/opt/locks/path.lock'\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("CORAGENT_TASK_EXECUTION", raising=False)
    prepared = executors.prepare_script(
        cfg, {"platform": "local", "scheduler_entry": "main"}, "path_xtb", script, collect=["out_dir"],
    )
    summary = executors._request_summary(prepared)
    assert summary["execution_target"] == {"platform": "local", "scheduler_entry": "main"}
    assert summary["backend"] == "path_xtb"
    assert summary["runtime"] == "python"
    assert summary["script"] == "post.py"
    assert summary["outputs"] == ["out_dir"]
    assert summary["resources"] == {"cpus": 2, "memory_mb": 1024}
    assert all(not p.startswith(".coragent/") for p in summary["inputs"])


