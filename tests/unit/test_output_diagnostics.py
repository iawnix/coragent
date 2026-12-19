import json
import subprocess
from pathlib import Path
import pytest

from research_agent.jobs.models import JobReceipt, JobState, JobStatus
from research_agent.jobs.outputs import collect_outputs, output_identity
from research_agent.jobs.staged import StagedJobPlatform
from research_agent.jobs.transport import SSHTransport, LocalTransport
from research_agent.application.execution_staging import _spec


class _DiagnosticPlatform(StagedJobPlatform):
    def __init__(self, root):
        super().__init__({"transport": "local", "work_root": str(root)}, platform_name="local/main")

    def probe(self):
        return {"available": True}

    def start(self, spec):
        raise NotImplementedError

    def status(self, receipt):
        return JobStatus(receipt.job_id, JobState.SUCCEEDED, self.name, exit_code=0)

    def cancel(self, receipt):
        return self.status(receipt)


def _fixture(tmp_path, output):
    controller = tmp_path / "controller"
    remote = tmp_path / "remote" / "job_1"
    controller.mkdir(parents=True)
    remote.mkdir(parents=True)
    (controller / "spec.json").write_text(json.dumps({"outputs": [output]}))
    receipt = JobReceipt("job_1", "local/main", "2026-12-19T00:00:00Z", ("true",), str(controller),
                         metadata={"remote_dir": str(remote)})
    return _DiagnosticPlatform(tmp_path), receipt, controller, remote


def test_output_identity_is_stable_and_changes_with_file_digest(tmp_path):
    result = tmp_path / "result.txt"
    result.write_text("first")
    rows, validation = collect_outputs(tmp_path, [{"path": "result.txt", "required": True}])
    first = output_identity(rows)
    assert validation["complete"] is True
    result.write_text("second")
    rows, _ = collect_outputs(tmp_path, [{"path": "result.txt", "required": True}])
    second = output_identity(rows)
    assert first["output_digest"].startswith("sha256:")
    assert first["output_digest"] != second["output_digest"]


def test_directory_in_file_slot_is_reported_without_overwriting_existing_output(tmp_path):
    platform, receipt, controller, remote = _fixture(tmp_path, {"path": "result.txt", "required": True})
    (controller / "result.txt").write_text("previous")
    (remote / "result.txt").mkdir()
    result = platform.collect(receipt)
    assert result["output_validation"]["complete"] is False
    assert result["output_validation"]["errors"][0]["error"] == "output_is_directory"
    assert (controller / "result.txt").read_text() == "previous"


def test_transport_disconnect_is_diagnostic_and_keeps_existing_output(tmp_path, monkeypatch):
    platform, receipt, controller, remote = _fixture(tmp_path, {"path": "result.txt", "required": True})
    (controller / "result.txt").write_text("previous")
    (remote / "result.txt").write_text("new")

    original = platform.transport.pull
    def disconnect(source, destination, *, recursive=False, root_dir=None):
        if source.endswith("/result.txt"):
            raise subprocess.CalledProcessError(255, ["rsync"], stderr="connection reset")
        return original(source, destination, recursive=recursive, root_dir=root_dir)
    monkeypatch.setattr(platform.transport, "pull", disconnect)
    result = platform.collect(receipt)
    assert result["output_validation"]["errors"][0]["error"] == "transport"
    assert (controller / "result.txt").read_text() == "previous"


def test_directory_hint_requires_explicit_recursive_declaration(tmp_path):
    with pytest.raises(ValueError, match="recursive=true"):
        _spec(tmp_path, {"job_id": "job_1", "command": ["true"], "outputs": [{"path": "results/", "required": True}]})


def test_local_and_ssh_transports_share_directory_diagnostic(tmp_path, monkeypatch):
    local = LocalTransport({"work_root": str(tmp_path)})
    (tmp_path / "results").mkdir()
    with pytest.raises(ValueError, match="output_is_directory"):
        local.pull(str(tmp_path / "results"), tmp_path / "copy", root_dir=str(tmp_path))

    ssh = SSHTransport({"ssh_host": "fixture", "work_root": str(tmp_path)})
    monkeypatch.setattr(ssh, "run", lambda *args, **kwargs: subprocess.CompletedProcess([], 5, "", ""))
    with pytest.raises(ValueError, match="output_is_directory"):
        ssh.pull("/remote/job/results", tmp_path / "copy", root_dir="/remote/job")

