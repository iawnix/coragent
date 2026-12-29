"""Regression tests for Batch 3 defensive-programming cleanup and engine fixes."""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest

from research_agent.bootstrap import layout as layout_module
from research_agent.bootstrap import migration
from tests.support.qrun_module import qrun
from research_agent.jobs.external import ExternalJobPlatform
from research_agent.jobs.models import JobOutput, JobReceipt, JobSpec, JobState
from research_agent.jobs.staged import StagedJobPlatform


REPO_ROOT = Path(__file__).resolve().parents[2]


def test_qrun_systemd_probe_requires_cpuset_when_pin_cpus(tmp_path, monkeypatch):
    fake_controllers = tmp_path / "cgroup.controllers"
    fake_controllers.write_text("cpu memory\n", encoding="utf-8")
    original_path = qrun.Path

    class PatchedPath(type(Path())):
        def __new__(cls, *args, **kwargs):
            if args == ("/sys/fs/cgroup/cgroup.controllers",):
                return fake_controllers
            return original_path(*args, **kwargs)

    monkeypatch.setattr(qrun, "Path", PatchedPath)
    rt = qrun.Systemd(tmp_path)
    rt.pin_cpus = True
    with pytest.raises(RuntimeError, match="cpuset"):
        rt.probe()


def test_qrun_portable_start_honors_assigned_cpu_ids(tmp_path, monkeypatch):
    root = tmp_path / "pool"
    job_id = "qr-" + "a" * 64
    (root / "jobs" / job_id).mkdir(parents=True)
    monkeypatch.setattr(os, "sched_getaffinity", lambda _pid: {0, 1, 2, 3})
    monkeypatch.setattr(qrun, "boot_id", lambda: "boot-1")

    class FakeProc:
        def poll(self):
            return None

    monkeypatch.setattr(qrun.subprocess, "Popen", lambda *a, **kw: FakeProc())
    portable = qrun.Portable(root)
    monkeypatch.setattr(portable, "inspect", lambda _job: {"state": "running"})
    job = {"id": job_id, "cpus": 2, "cpu_ids": json.dumps([2, 3])}
    portable.start(job, active_ids={job_id})
    alloc = json.loads((root / "jobs" / job_id / "allocation.json").read_text())
    assert alloc["affinity"] == [2, 3]


def test_qrun_corrupt_control_and_resolve_and_missing_exit_code(tmp_path, monkeypatch):
    root = tmp_path / "pool"
    work = tmp_path / "work"
    qrun.initialize(root, 2, 1024, [str(work)])
    (root / "control.json").write_text("{corrupt json", encoding="utf-8")
    with pytest.raises(RuntimeError, match="corrupt or unreadable"):
        qrun.read_control(root)
    (root / "control.json").unlink()

    # Missing ExecMainStatus must not default to 0.
    rt = qrun.Systemd(root)
    monkeypatch.setattr(
        rt,
        "command",
        lambda _argv: subprocess.CompletedProcess(
            ["systemctl"], 0,
            stdout="Id=coragent-qrun-1.service\nLoadState=loaded\nActiveState=failed\nSubState=failed\nResult=signal\nDescription=Qrun qr-1\nControlGroup=\n",
            stderr="",
        ),
    )
    inspected = rt.inspect({"id": "qr-1", "unit": "coragent-qrun-1.service"})
    assert inspected["state"] == "finished"
    assert inspected["exit_code"] is None

    # resolve without --force must fail when runtime.inspect raises.
    class FailingRuntime:
        def probe(self):
            return None

        def inspect(self, _job):
            raise RuntimeError("systemctl timed out")

    queue = qrun.Queue(root, runtime=FailingRuntime())
    try:
        script = work / "run.sh"
        script.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
        submitted = queue.handle({
            "schema_version": qrun.PROTOCOL, "action": "submit",
            "request_id": "req-resolve-1", "job_id": "job_1",
            "cwd": str(work), "script": str(script),
            "resources": {"cpus": 1, "memory_mb": 128},
        })
        job = queue.rows()[0]
        queue.update(job, state="unknown", boot=qrun.boot_id())
        with pytest.raises(qrun.RequestError, match="cannot verify job exited"):
            queue.handle({
                "schema_version": qrun.PROTOCOL, "action": "resolve_job",
                "identifier": submitted["scheduler_id"], "state": "failed", "force": False,
            })
    finally:
        queue.close()


def test_qrun_detect_gpus_warns_and_oom_kills_none(tmp_path, monkeypatch):
    monkeypatch.setattr(qrun.shutil, "which", lambda cmd: "/usr/bin/nvidia-smi" if cmd == "nvidia-smi" else None)

    def boom(*_args, **_kwargs):
        raise subprocess.TimeoutExpired(["nvidia-smi"], 3)

    monkeypatch.setattr(qrun.subprocess, "run", boom)
    info = qrun.detect_gpus()
    assert any("nvidia-smi probe failed" in w for w in info["warnings"])
    assert qrun.read_cgroup_oom_kills(None) is None
    assert qrun.read_cgroup_oom_kills(tmp_path / "missing-cgroup") is None


def test_external_status_propagates_internal_bugs(tmp_path, monkeypatch):
    work = tmp_path / "work"
    work.mkdir()
    platform = ExternalJobPlatform({
        "transport": "local",
        "work_root": str(work),
        "handler": [sys.executable, "-c", "pass"],
    })
    receipt = JobReceipt(
        job_id="job_1", platform="external", submitted_at="2026-01-01T00:00:00Z",
        command=("true",), cwd=str(tmp_path / "job"), pid=None,
        metadata={
            "file_mode": "staged",
            "target_config_digest": None,
            "external_request": {"schema_version": "coragent-external-job/1", "action": "submit", "job_id": "job_1"},
            "scheduler_id": "1",
        },
        workspace_id="ws",
    )
    monkeypatch.setattr(platform, "_invoke", lambda _req: (_ for _ in ()).throw(KeyError("internal_bug")))
    with pytest.raises(KeyError, match="internal_bug"):
        platform.status(receipt)


def test_staged_rejects_basename_collision_and_missing_spec(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    platform = ExternalJobPlatform({
        "transport": "local",
        "work_root": str(work),
        "handler": [sys.executable, "-c", "pass"],
    })
    cwd = tmp_path / "job"
    cwd.mkdir()
    d1, d2 = tmp_path / "a", tmp_path / "b"
    d1.mkdir(); d2.mkdir()
    f1 = d1 / "dup.txt"; f1.write_text("one")
    f2 = d2 / "dup.txt"; f2.write_text("two")
    spec = JobSpec(command=("true",), cwd=cwd, job_id="job_1", inputs=(f1, f2))
    with pytest.raises(ValueError, match="basename collision"):
        platform.stage_inputs(spec, str(work / "job_1-staged"))

    # Missing spec.json must fail collect rather than passing empty outputs.
    receipt = JobReceipt(
        job_id="job_1", platform="external", submitted_at="2026-01-01T00:00:00Z",
        command=("true",), cwd=str(cwd), pid=None,
        metadata={"file_mode": "staged", "target_config_digest": None, "remote_dir": str(work / "job_1-staged")},
        workspace_id="ws",
    )
    platform.status = lambda _r: type("S", (), {"state": JobState.SUCCEEDED, "__dict__": {"state": JobState.SUCCEEDED}})()
    with pytest.raises(ValueError, match="missing spec.json"):
        platform.collect(receipt)


def test_migration_rebind_path_boundaries_and_gc_fail_closed(tmp_path):
    # Rebind must not rewrite /x/ws2 or conversation message text.
    db = tmp_path / "session.sqlite"
    conn = sqlite3.connect(str(db))
    conn.execute("CREATE TABLE docs (id TEXT, doc TEXT, content TEXT)")
    conn.execute(
        "INSERT INTO docs VALUES (?, ?, ?)",
        (
            "pi.agent",
            json.dumps({
                "cwd": "/x/ws",
                "other": "/x/ws2/file",
                "sub": "/x/ws/sub",
                "content": "User said look at /x/ws please",
            }),
            "Raw message mentioning /x/ws",
        ),
    )
    conn.commit()
    conn.close()
    changed = migration._rebind_sqlite_cwd(db, "/x/ws", "/y/ws", dry_run=False)
    assert changed == 1
    conn = sqlite3.connect(str(db))
    doc_raw, content_raw = conn.execute("SELECT doc, content FROM docs WHERE id='pi.agent'").fetchone()
    conn.close()
    doc = json.loads(doc_raw)
    assert doc["cwd"] == "/y/ws"
    assert doc["sub"] == "/y/ws/sub"
    assert doc["other"] == "/x/ws2/file"
    assert doc["content"] == "User said look at /x/ws please"
    assert content_raw == "Raw message mentioning /x/ws"

    # GC must not delete pi_runtime if a kept release lacks source.json.
    install_root = tmp_path / "install"
    layout = layout_module.paths(install_root)
    layout.initialize()
    rel = layout.releases / "rel-active"
    rel.mkdir(parents=True)
    layout.current.symlink_to(rel)
    pi_dir = layout.pi_runtime / "abc123"
    pi_dir.mkdir(parents=True)
    result = migration.gc_installation(install_root, keep_releases=1, dry_run=False)
    assert result["removed_pi_runtimes"] == []
    assert pi_dir.is_dir()


def test_layout_materialize_rejects_corrupt_pi_settings(tmp_path):
    install_root = tmp_path / "install"
    layout = layout_module.paths(install_root)
    layout.initialize()
    doc = layout.configuration.read()
    doc["models"] = {"default_provider": "openai", "default_model": "gpt-4o"}
    layout.configuration.write(doc)
    settings_path = layout.pi_config / "settings.json"
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    settings_path.write_text("{corrupt", encoding="utf-8")
    with pytest.raises(ValueError, match="corrupt or unreadable"):
        layout.materialize(strict=True)


def test_chemical_helpers_reject_silent_defaults(tmp_path):
    # 1. ts_geometry_primitives: collinear ref / apex and out-of-range indices raise.
    sys.path.insert(0, str(REPO_ROOT / "packs/chemical/_shared"))
    import ts_geometry_primitives as geom
    coords = [[0.0, 0.0, 0.0], [1.0, 0.0, 0.0], [1.0, 1.0, 0.0], [2.0, 1.0, 0.0]]
    with pytest.raises(ValueError, match="collinear"):
        geom.mount_fragment(
            coords, 0, [1.0, 0.0, 0.0], [0.0, 0.0, 0.0], [1.0, 0.0, 0.0],
            ref_vector_local=[1.0, 0.0, 0.0], target_ref=[0.0, 1.0, 0.0],
        )
    with pytest.raises(ValueError, match="collinear"):
        geom.pyramidalize_center(
            [[0.0, 0.0, 0.0], [0.0, 0.0, 1.0], [1.0, 0.0, 0.0]],
            0, [1, 2], apex_direction=[0.0, 0.0, 1.0], out_of_plane_deg=15.0,
        )
    with pytest.raises(ValueError, match="out of range"):
        geom.set_distance(coords, -1, 1, 1.5, [1])
    with pytest.raises(ValueError, match="out of range"):
        geom.set_angle(coords, 0, 1, 99, 100.0, [2])
    with pytest.raises(ValueError, match="out of range"):
        geom.set_dihedral(coords, 0, 1, 2, -1, 60.0, [3])

    # 2. attempt_diagnostics: unknown element raises instead of 1.50 default.
    sys.path.insert(0, str(REPO_ROOT / "packs/chemical/scripts/candidate-generation/search"))
    import attempt_diagnostics as diag
    with pytest.raises(ValueError, match="unknown element symbol"):
        diag._radius("Xx")

    # 3. email_delivery requires package_manifest.json (and build.py produces it).
    spec = importlib.util.spec_from_file_location(
        "batch3_email_delivery",
        REPO_ROOT / "packs/chemical/scripts/chemical-report/email_delivery.py",
    )
    email_mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(email_mod)
    report_dir = tmp_path / "reports" / "no-manifest"
    report_dir.mkdir(parents=True)
    report_file = report_dir / "report.md"
    report_file.write_text("# Report\n", encoding="utf-8")
    with pytest.raises(ValueError, match="package manifest is missing"):
        email_mod._validate_report_manifest(tmp_path, "reports/no-manifest/report.md", report_file)
