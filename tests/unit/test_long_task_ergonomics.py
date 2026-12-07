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
        json.dumps({"id": "r1", "method": "execute_command", "payload": {"workspace_root": "/tmp", "n": 1}}) + "\n",
        json.dumps({"id": "r2", "method": "execute_command", "payload": {"workspace_root": "/tmp", "n": 2}}) + "\n",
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
