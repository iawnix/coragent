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

    monkeypatch.setattr(ssh, "run", lambda *args, **kwargs: subprocess.CompletedProcess([], 6, "", ""))
    with pytest.raises(PermissionError):
        ssh.pull("/remote/job/results", tmp_path / "copy", root_dir="/remote/job")

    monkeypatch.setattr(ssh, "run", lambda *args, **kwargs: subprocess.CompletedProcess([], 255, "", "connection lost"))
    with pytest.raises(subprocess.CalledProcessError):
        ssh.pull("/remote/job/results", tmp_path / "copy", root_dir="/remote/job")


def test_ssh_symlink_violation_is_not_swallowed_as_output_is_directory(tmp_path, monkeypatch):
    platform, receipt, _controller, remote = _fixture(tmp_path, {"path": "result.txt", "required": True})
    (remote / "result.txt").write_text("ok")

    def symlink_violation(source, destination, *, recursive=False, root_dir=None):
        if source.endswith("/result.txt"):
            raise ValueError("remote output transfer escapes execution storage, contains a symlink, or is not a regular file")
        return False

    monkeypatch.setattr(platform.transport, "pull", symlink_violation)
    with pytest.raises(ValueError, match="symlink"):
        platform.collect(receipt)


def test_shared_collect_reports_output_is_directory_without_silent_recursion(tmp_path):
    (tmp_path / "results").mkdir()
    (tmp_path / "results" / "a.txt").write_text("hello")
    rows, validation = collect_outputs(tmp_path, [{"path": "results", "required": True}])
    assert validation["complete"] is False
    assert [e["error"] for e in validation["errors"]] == ["output_is_directory"]
    assert rows == [{"path": "results", "required": True, "exists": False}]


def test_trailing_slash_recursive_error_is_not_duplicated(tmp_path, monkeypatch):
    platform, receipt, _controller, remote = _fixture(tmp_path, {"path": "results/", "required": True, "recursive": True})
    (remote / "results").mkdir()

    def perm_error(source, destination, *, recursive=False, root_dir=None):
        if source.endswith("/results"):
            raise PermissionError("denied")
        return False

    monkeypatch.setattr(platform.transport, "pull", perm_error)
    result = platform.collect(receipt)
    assert result["output_validation"]["complete"] is False
    assert len(result["output_validation"]["errors"]) == 1
    assert result["output_validation"]["errors"][0]["path"] == "results/"
    assert result["output_validation"]["errors"][0]["error"] == "permission"


def test_spec_and_collect_reject_input_output_overlap_and_tampered_spec(tmp_path):
    from research_agent.foundation.io import file_sha256

    (tmp_path / "data.txt").write_text("original input")
    (tmp_path / "inputs_dir").mkdir()
    (tmp_path / "inputs_dir" / "a.xyz").write_text("H 0 0 0\n")

    with pytest.raises(ValueError, match="job_output_overlaps_input"):
        _spec(tmp_path, {
            "job_id": "job_1",
            "command": ["true"],
            "inputs": [{"source": "data.txt", "destination": "data.txt"}],
            "outputs": [{"path": "data.txt", "required": True}],
        })

    with pytest.raises(ValueError, match="job_output_overlaps_input"):
        _spec(tmp_path, {
            "job_id": "job_2",
            "command": ["true"],
            "inputs": [{"source": "inputs_dir", "destination": "inputs_dir"}],
            "outputs": [{"path": "inputs_dir", "required": True, "recursive": True}],
        })

    with pytest.raises(ValueError, match="reserved Job control paths"):
        _spec(tmp_path, {
            "job_id": "job_3",
            "command": ["true"],
            "outputs": [{"path": "logs/stdout.log", "required": True}],
        })

    # Defensive check inside staged collect: overlapping input_manifest.json must fail before sync/delete.
    platform, receipt, controller, remote = _fixture(tmp_path, {"path": "data.txt", "required": True})
    (controller / "data.txt").write_text("precious input")
    (controller / "input_manifest.json").write_text(json.dumps({"data.txt": file_sha256(controller / "data.txt")}))
    (remote / "data.txt").write_text("overwritten output")
    with pytest.raises(ValueError, match="job_output_overlaps_input"):
        platform.collect(receipt)
    assert (controller / "data.txt").read_text() == "precious input"

    # Defensive check inside staged collect: tampered spec.json (logs control path, invalid output, sha mismatch).
    platform2, receipt2, controller2, _remote2 = _fixture(tmp_path / "tamper", {"path": "out.txt", "required": True})
    receipt2.metadata["spec_sha256"] = file_sha256(controller2 / "spec.json")
    (controller2 / "spec.json").write_text(json.dumps({"outputs": [{"path": "logs/stdout.log", "required": True}]}))
    with pytest.raises(ValueError, match="spec_integrity_mismatch"):
        platform2.collect(receipt2)

    del receipt2.metadata["spec_sha256"]
    with pytest.raises(ValueError, match="control files"):
        platform2.collect(receipt2)

    (controller2 / "spec.json").write_text(json.dumps({"outputs": ["not-an-object"]}))
    with pytest.raises(ValueError, match="must be an object"):
        platform2.collect(receipt2)
