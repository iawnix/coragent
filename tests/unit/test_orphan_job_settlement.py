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


def test_settle_orphan_records_audited_failure_and_keeps_outbox(tmp_path, monkeypatch):
    _orphan(tmp_path)
    _monitor(tmp_path)
    monkeypatch.setattr("research_agent.application.execution._recorded_job_manager",
                        lambda *_: SimpleNamespace(platforms={"local/main": SimpleNamespace(recover_receipt=lambda *_: None)}))

    result = dispatch("settle_orphan", {"workspace_root": str(tmp_path), "job_id": "job_1",
                                         "reason": "dispatch owner was retired", "request_id": "op_1"})

    assert result["state"] == "failed" and result["settled"] is True
    execution = json.loads((tmp_path / "operations" / "executions" / "job_1.json").read_text())
    assert execution["error_code"] == "dispatch_abandoned_by_operator"
    assert execution["operator_reason"] == "dispatch owner was retired"
    binding = json.loads((tmp_path / "operations/monitors/monitor_1/binding.json").read_text())
    delivery = json.loads((tmp_path / "operations/monitors/monitor_1/deliveries/event_1.json").read_text())
    assert binding["last_state"] == "failed"
    assert delivery["delivered"] is True
    assert delivery["error"] == "dispatch_abandoned_by_operator"
    assert (tmp_path / "operations/jobs/job_1.json").is_file()
    assert (tmp_path / "operations/events").glob("*.json")


def test_settle_orphan_is_idempotent_and_rejects_receipt_or_recovery(tmp_path, monkeypatch):
    _orphan(tmp_path)
    monkeypatch.setattr("research_agent.application.execution._recorded_job_manager",
                        lambda *_: SimpleNamespace(platforms={"local/main": SimpleNamespace(recover_receipt=lambda *_: None)}))
    first = dispatch("settle_orphan", {"workspace_root": str(tmp_path), "job_id": "job_1",
                                        "reason": "lost owner", "request_id": "op_1"})
    second = dispatch("settle_orphan", {"workspace_root": str(tmp_path), "job_id": "job_1",
                                         "reason": "lost owner", "request_id": "op_1"})
    # The transaction receipt replays the original result for the same
    # request identity, which is the idempotent guarantee exposed to callers.
    assert first["settled"] is True and second == first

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

