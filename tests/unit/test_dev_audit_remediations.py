"""Regression tests for PR #9 dev audit findings (R02, R03, R06, R07)."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import threading

import pytest

from research_agent.application.evidence import dispatch as artifact_dispatch
from research_agent.artifacts.store import ArtifactPayloadError, PayloadStore
from research_agent.jobs.models import JobReceipt, JobState, JobStatus
from research_agent.jobs.staged import StagedJobPlatform
from research_agent.jobs.transport import LocalTransport
from research_agent.foundation.transactions import workspace_transaction
from research_agent.research.workspace import admit_research_workspace, initialize_workspace


class _LocalStagedFixturePlatform(StagedJobPlatform):
    def __init__(self, remote_root: Path):
        super().__init__({"transport": "local", "work_root": str(remote_root)}, platform_name="local/main")

    def probe(self):
        return {"available": True}

    def start(self, spec):
        raise NotImplementedError

    def status(self, receipt: JobReceipt) -> JobStatus:
        return JobStatus(job_id=receipt.job_id, state=JobState.SUCCEEDED, platform=self.name, exit_code=0)

    def cancel(self, receipt: JobReceipt) -> JobStatus:
        return self.status(receipt)


def _setup_staged_job(tmp_path: Path, outputs_spec: list[dict]) -> tuple[_LocalStagedFixturePlatform, JobReceipt, Path, Path]:
    controller = tmp_path / "controller"
    remote_root = tmp_path / "remote_root"
    remote_dir = remote_root / "job_1"
    controller.mkdir(parents=True)
    remote_dir.mkdir(parents=True)
    (controller / "spec.json").write_text(json.dumps({"outputs": outputs_spec}), encoding="utf-8")
    receipt = JobReceipt(
        job_id="job_1",
        platform="local/main",
        submitted_at="2026-12-15T00:00:00Z",
        command=("/bin/true",),
        cwd=str(controller),
        metadata={"remote_dir": str(remote_dir)},
    )
    return _LocalStagedFixturePlatform(remote_root), receipt, controller, remote_dir


def test_r02_staged_collect_rejects_stale_controller_files_and_deleted_members(tmp_path: Path) -> None:
    platform, receipt, controller, remote_dir = _setup_staged_job(
        tmp_path,
        [
            {"path": "result.txt", "required": True},
            {"path": "results", "recursive": True, "required": False},
        ],
    )
    # 1. Controller still holds an in-place input/stale result.txt and stale recursive member,
    #    while execution side deleted result.txt and kept only results/fresh.txt.
    (controller / "result.txt").write_text("stale controller input", encoding="utf-8")
    (controller / "results").mkdir()
    (controller / "results/old.txt").write_text("stale member", encoding="utf-8")
    (remote_dir / "results").mkdir()
    (remote_dir / "results/fresh.txt").write_text("fresh remote output", encoding="utf-8")

    collected = platform.collect(receipt)
    assert collected["output_validation"]["complete"] is False
    by_path = {row["path"]: row for row in collected["outputs"]}
    assert by_path["result.txt"]["exists"] is False
    assert "results/fresh.txt" in by_path and by_path["results/fresh.txt"]["exists"] is True
    assert "results/old.txt" not in by_path
    assert not (controller / "result.txt").exists()
    assert not (controller / "results/old.txt").exists()
    assert (controller / "results/fresh.txt").read_text(encoding="utf-8") == "fresh remote output"

    # 2. Repeated collect after remote creates result.txt and deletes results/fresh.txt -> truthful sync.
    (remote_dir / "result.txt").write_text("new remote result", encoding="utf-8")
    (remote_dir / "results/fresh.txt").unlink()
    collected2 = platform.collect(receipt)
    assert collected2["output_validation"]["complete"] is True
    by_path2 = {row["path"]: row for row in collected2["outputs"]}
    assert by_path2["result.txt"]["exists"] is True
    assert (controller / "result.txt").read_text(encoding="utf-8") == "new remote result"
    assert not (controller / "results/fresh.txt").exists()

    # 3. Mid-transfer failure leaves existing controller files completely untouched.
    original_pull = platform.transport.pull
    calls = {"n": 0}

    def fail_on_output(source, destination, *, recursive=False, root_dir=None):
        if source.endswith("/results"):
            raise RuntimeError("simulated mid-transfer network drop")
        calls["n"] += 1
        return original_pull(source, destination, recursive=recursive, root_dir=root_dir)

    (remote_dir / "result.txt").write_text("partial update that must not commit", encoding="utf-8")
    platform.transport.pull = fail_on_output
    with pytest.raises(RuntimeError, match="simulated mid-transfer network drop"):
        platform.collect(receipt)
    assert (controller / "result.txt").read_text(encoding="utf-8") == "new remote result"
    assert not list(controller.glob(".collect-staging-*"))


def test_r03_register_fifo_without_writer_fails_immediately_and_releases_workspace_lock(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    initialize_workspace(workspace, "ws_audit", "research")
    admit_research_workspace(workspace)
    fifo = workspace / "no_writer.fifo"
    os.mkfifo(fifo)

    errors: list[BaseException] = []

    def run_register() -> None:
        try:
            artifact_dispatch("register", {"workspace_root": str(workspace), "path": "no_writer.fifo"})
        except BaseException as exc:
            errors.append(exc)

    worker = threading.Thread(target=run_register, daemon=True)
    worker.start()
    worker.join(timeout=5.0)
    assert not worker.is_alive(), "FIFO registration blocked instead of failing immediately"
    assert len(errors) == 1 and isinstance(errors[0], ValueError)
    assert "regular file" in str(errors[0])

    # PayloadStore.put_file must also reject FIFO without blocking.
    store = PayloadStore(workspace / "artifacts")
    with pytest.raises(ArtifactPayloadError, match="regular file"):
        store.put_file("art_99", fifo)

    # Workspace transaction lock must be released after failure.
    @workspace_transaction("test.lock_probe")
    def lock_probe(_root: Path, _req: dict) -> str:
        return "unlocked"

    assert lock_probe(workspace, {}) == "unlocked"


def test_r06_artifact_parent_dir_symlink_rejected_with_zero_outside_side_effects(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    initialize_workspace(workspace, "ws_audit", "research")
    admit_research_workspace(workspace)
    outside = tmp_path / "outside"
    outside.mkdir()
    (workspace / "artifacts").mkdir(exist_ok=True)
    (workspace / "artifacts/art_1").symlink_to(outside)

    # Direct PayloadStore.put_bytes and put_file must reject before writing anything outside.
    store = PayloadStore(workspace / "artifacts")
    with pytest.raises(ArtifactPayloadError, match="symbolic link"):
        store.put_bytes("art_1", b"secret")
    assert list(outside.iterdir()) == []

    sample = workspace / "sample.txt"
    sample.write_text("hello", encoding="utf-8")
    with pytest.raises(ArtifactPayloadError, match="symbolic link"):
        store.put_file("art_1", sample)
    assert list(outside.iterdir()) == []

    # Real artifact_create entrypoint must also leave zero files in outside target.
    with pytest.raises(ArtifactPayloadError, match="symbolic link"):
        artifact_dispatch("create", {"workspace_root": str(workspace), "name": "note.txt", "content": "hello"})
    assert list(outside.iterdir()) == []


def test_r07_artifact_register_and_paginated_read_stream_without_full_read_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "ws"
    initialize_workspace(workspace, "ws_audit", "research")
    admit_research_workspace(workspace)
    big = workspace / "large.bin"
    payload = (b"0123456789abcdef" * (2 * 1024 * 1024 // 16))
    big.write_bytes(payload)
    expected_sha = "sha256:" + hashlib.sha256(payload).hexdigest()

    # Forbid calling PayloadStore.read_bytes or PayloadStore.put_bytes during register & read.
    monkeypatch.setattr(PayloadStore, "read_bytes", lambda *_a, **_kw: pytest.fail("must stream via read_slice, not read_bytes"))
    monkeypatch.setattr(PayloadStore, "put_bytes", lambda *_a, **_kw: pytest.fail("register must stream via put_stream, not put_bytes"))

    created = artifact_dispatch("register", {"workspace_root": str(workspace), "path": "large.bin"})
    assert created["sha256"] == expected_sha
    assert created["size_bytes"] == len(payload)

    page1 = artifact_dispatch("read", {"workspace_root": str(workspace), "artifact_id": created["artifact_id"], "offset": 0, "limit": 8})
    assert page1["content"] == "01234567"
    assert page1["size_bytes"] == len(payload)
    assert page1["next_offset"] == 8

    page2 = artifact_dispatch("read", {"workspace_root": str(workspace), "artifact_id": created["artifact_id"], "offset": len(payload) - 4, "limit": 8})
    assert page2["content"] == "cdef"
    assert page2["next_offset"] is None

    # Integrity mismatch detection still works when payload is modified on disk.
    Path(created["location"]).write_bytes(b"corrupted")
    with pytest.raises(ValueError, match="artifact_integrity_mismatch"):
        artifact_dispatch("read", {"workspace_root": str(workspace), "artifact_id": created["artifact_id"], "offset": 0, "limit": 4})


def _write_synthetic_plugin(base: Path, plugin_id: str, execution_doc: dict) -> Path:
    root = base / plugin_id
    root.mkdir(parents=True)
    manifest = {
        "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
        "name": plugin_id,
        "version": "1.0.0",
        "description": f"Synthetic test plugin {plugin_id}",
        "extensions": {
            "org.coragent": {
                "api": 1,
                "display_name": plugin_id,
                "execution": ["execution.json"],
                "resources": "resources.json",
            }
        },
    }
    (root / "plugin.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    (root / "execution.json").write_text(json.dumps(execution_doc, indent=2) + "\n", encoding="utf-8")
    files = {}
    for item in sorted(root.rglob("*")):
        if item.is_file() and item.name != "resources.json":
            rel = item.relative_to(root).as_posix()
            files[rel] = "sha256:" + hashlib.sha256(item.read_bytes()).hexdigest()
    (root / "resources.json").write_text(
        json.dumps({"schema_version": "coragent-resources/1", "files": files}, indent=2) + "\n",
        encoding="utf-8",
    )
    return root


def test_l04_optional_plugin_schema_validation_error_is_isolated_when_non_strict(tmp_path: Path) -> None:
    from jsonschema import ValidationError
    from research_agent.application.execution_catalog import installed_catalogs

    plugins_dir = tmp_path / "plugins"
    _write_synthetic_plugin(
        plugins_dir,
        "goodpack",
        {
            "schema_version": "coragent-execution/1",
            "name": "goodpack",
            "version": "1.0.0",
            "executors": [],
            "validators": [],
            "acceptance_profiles": [],
        },
    )
    _write_synthetic_plugin(
        plugins_dir,
        "badpack",
        {
            "schema_version": "coragent-execution/1",
            "name": "badpack",
            "version": "1.0.0",
            "executors": "not-a-list",
            "validators": [],
            "acceptance_profiles": [],
        },
    )

    diagnostics: list[dict] = []
    catalogs = installed_catalogs(plugin_dirs=[plugins_dir], strict=False, diagnostics=diagnostics)
    names = {c["name"] for c in catalogs}
    assert "goodpack" in names
    assert "badpack" not in names
    bad_diag = [d for d in diagnostics if d.get("id") == "badpack"]
    assert len(bad_diag) == 1 and bad_diag[0]["state"] == "unavailable"

    with pytest.raises(ValidationError):
        installed_catalogs(plugin_dirs=[plugins_dir], strict=True)


def test_l01_external_platform_cancel_reports_explicit_cancellation_acknowledged(tmp_path: Path) -> None:
    from research_agent.jobs.external import ExternalJobPlatform

    work_root = tmp_path / "work"
    work_root.mkdir()
    cwd = tmp_path / "job_cwd"
    cwd.mkdir()
    platform = ExternalJobPlatform(
        {"transport": "local", "executor": "qrun", "handler": ["/bin/true"], "work_root": str(work_root)},
        platform_name="local/main",
    )
    receipt = JobReceipt(
        job_id="job_1",
        platform="local/main",
        submitted_at="2026-12-16T00:00:00Z",
        command=("/bin/true",),
        cwd=str(cwd),
        metadata={
            "scheduler_id": "42",
            "remote_dir": str(work_root / "job_1"),
            "external_request": {"schema_version": "coragent-external-job/1", "request_id": "req-1", "job_id": "job_1"},
        },
    )

    calls: list[str] = []

    def fake_invoke(req):
        action = req["action"]
        calls.append(action)
        if action == "status":
            return {"scheduler_id": "42", "state": "running", "execution_finished": False}
        if len([c for c in calls if c == "cancel"]) == 1:
            raise RuntimeError("transient ssh disconnect")
        return {"scheduler_id": "42", "accepted": True}

    platform._invoke = fake_invoke

    # First cancel fails -> unknown with explicit cancellation_acknowledged=False and no cancel.request.
    first = platform.cancel(receipt)
    assert first.state == JobState.UNKNOWN
    assert first.diagnostics.get("cancellation_acknowledged") is False
    assert not (cwd / "cancel.request").exists()

    # Second cancel succeeds -> writes cancel.request and reports cancellation_acknowledged=True.
    second = platform.cancel(receipt)
    assert second.state == JobState.RUNNING
    assert second.diagnostics.get("cancellation_acknowledged") is True
    assert (cwd / "cancel.request").is_file()

    # Subsequent status() also exposes cancellation_acknowledged=True, and cancel() does not re-send cancel.
    st = platform.status(receipt)
    assert st.diagnostics.get("cancellation_acknowledged") is True
    before_cancels = len([c for c in calls if c == "cancel"])
    platform.cancel(receipt)
    assert len([c for c in calls if c == "cancel"]) == before_cancels
