"""Exact workspace references survive mutation, concurrency and process restart."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from research_agent.application.references import ReferenceError, prepare_job, resolve_prepared_job
from research_agent.application.memory_context import read
from research_agent.research.records import journal
from research_agent.artifacts.registry import read_manifest
from research_agent.application.api import execute
from research_agent.application.evidence import dispatch as evidence
from research_agent.application.execution import JobSubmissionError, dispatch as execute_job
from tests.unit.test_job_recovery import workspace


def prepared(root, *, command=None, work_id="work_one", outputs=None):
    path = root / "request.json"
    body = {"request_id": "request_one", "work_id": work_id,
            "command": command or [sys.executable, "-c", "pass"],
            "inputs": [{"source": "input.xyz", "destination": "input.xyz"}]}
    if outputs is not None:
        body["outputs"] = outputs
    path.write_text(json.dumps(body))
    return path


def test_prepared_ref_is_immutable_and_input_versions_are_checked(tmp_path):
    workspace(tmp_path)
    (tmp_path / "input.xyz").write_text("original geometry")
    path = prepared(tmp_path)
    first = prepare_job(tmp_path, {"request_file": str(path)})
    assert first["prepared_ref"] == "prepared_1"
    assert prepare_job(tmp_path, {"request_file": str(path)}) == first
    original = resolve_prepared_job(tmp_path, {"prepared_ref": "prepared_1"})
    assert original["work_id"] == "work_one"
    assert original["inputs"][0]["sha256"]
    path.write_text(path.read_text().replace('"pass"', '"print(2)"'))
    second = prepare_job(tmp_path, {"request_file": str(path)})
    assert second["prepared_ref"] != first["prepared_ref"]
    assert resolve_prepared_job(tmp_path, {"prepared_ref": "prepared_1"}) == original
    with pytest.raises(ReferenceError, match="prepared_override_forbidden"):
        resolve_prepared_job(tmp_path, {"prepared_ref": "prepared_1", "work_id": "replace"})
    (tmp_path / "input.xyz").write_text("changed geometry")
    with pytest.raises(ReferenceError, match="prepared_input_changed"):
        resolve_prepared_job(tmp_path, {"prepared_ref": "prepared_1"})
    third = prepare_job(tmp_path, {"request_file": str(path)})
    assert third["prepared_ref"] not in {first["prepared_ref"], second["prepared_ref"]}


def test_concurrent_preparation_and_restart_reuse_one_reference(tmp_path):
    workspace(tmp_path)
    (tmp_path / "input.xyz").write_text("geometry")
    path = prepared(tmp_path)
    with ThreadPoolExecutor(max_workers=4) as pool:
        values = list(pool.map(lambda _: prepare_job(tmp_path, {"request_file": str(path)}), range(8)))
    assert {value["prepared_ref"] for value in values} == {"prepared_1"}
    script = "from research_agent.application.references import prepare_job; import json,sys; print(json.dumps(prepare_job(sys.argv[1], {'request_file':sys.argv[2]})))"
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": os.pathsep.join(sys.path)}
    result = subprocess.run([sys.executable, "-c", script, str(tmp_path), str(path)], env=env, capture_output=True, text=True, check=True)
    assert json.loads(result.stdout)["prepared_ref"] == "prepared_1"
    assert len(list((tmp_path / "operations/references/records").glob("*.json"))) == 1


def test_artifact_ids_are_canonical_and_aliases_are_rejected(tmp_path):
    workspace(tmp_path)
    item = evidence("create", {"workspace_root": str(tmp_path), "name": "note", "content": "result"})
    assert item["artifact_id"] == "art_1"
    assert "artifact_ref" not in item
    assert evidence("create", {"workspace_root": str(tmp_path), "name": "note", "content": "result"}) == item
    assert evidence("read", {"workspace_root": str(tmp_path), "artifact_id": "art_1"})["content"] == "result"
    for selector in ({"artifact_ref": "a1"}, {"artifact_id": "a1"}, {"artifact_id": "art_" + "a" * 64}):
        with pytest.raises(ValueError, match="schema_field_invalid"):
            evidence("read", {"workspace_root": str(tmp_path), **selector})
    assert read_manifest(tmp_path, "art_1")["artifact_id"] == "art_1"


def test_artifact_ids_are_scoped_to_the_workspace(tmp_path):
    first, other = tmp_path / "first", tmp_path / "other"
    first.mkdir(); other.mkdir()
    workspace(first); workspace(other)
    evidence("create", {"workspace_root": str(first), "name": "note", "content": "result"})
    with pytest.raises(ValueError, match="artifact_not_found"):
        evidence("read", {"workspace_root": str(other), "artifact_id": "art_1"})


@pytest.mark.usefixtures("execution_target_fixture")
@pytest.mark.skipif(importlib.util.find_spec('numpy') is None, reason='fixture environment lacks NumPy for xTB binding probe')
def test_preparation_cli_emits_only_a_file_and_digest_in_workspace(tmp_path):
    workspace(tmp_path)
    config = tmp_path / "job.toml"
    from research_agent.jobs.config_contract import load_job_config
    python = load_job_config(config)['targets']['local/main']['backends']['validation']['python']
    config.write_text('[execution]\nschema_version = 2\ndefault_platform = "local"\n[execution.platforms.local]\ndefault_scheduler = "main"\nschedulers.main.executor = "qrun"\nschedulers.main.handler = ["qrun", "handler"]\ntransport = "local"\nstorage.work_root = "/fixture/qrun/jobs"\nsubmission = {resources = {cpus = 1, memory_mb = 512}}\n[execution.platforms.local.python]\nmanager = "conda"\nconda_executable = CONDA_PATH\nprefix = PREFIX_PATH\nlock_ref = LOCK_PATH\n[execution.platforms.local.bindings.xtb]\ncommand = ["/bin/true"]\n'.replace('CONDA_PATH', json.dumps(python['conda_executable']))
       .replace('PREFIX_PATH', json.dumps(python['prefix'])).replace('LOCK_PATH', json.dumps(python['lock_ref'])))
    xyz = tmp_path / "water.xyz"
    xyz.write_text("1\nH\nH 0 0 0\n")
    output = tmp_path / "prepared" / "request.json"
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": os.pathsep.join(sys.path)}
    before = read(tmp_path)
    result = subprocess.run([sys.executable, "-m", "research_agent.application.executors", "--config", str(config), "--platform", "local",
                             "--executor", "chemical.xtb", "--version", "1", "--input", "geometry=" + str(xyz), "--output", str(output),
                             "--", "--task", "sp"], env=env, capture_output=True, text=True, check=True)
    value = json.loads(result.stdout)
    assert value["request_file"] == str(output)
    assert value["request_sha256"] == hashlib.sha256(output.read_bytes()).hexdigest()
    assert value["summary"]["execution_target"] == {"platform": "local", "scheduler_entry": "main"}
    assert value["summary"]["executor"] == "chemical.xtb@1"
    assert any(row['source'] == str(xyz) for row in json.loads(output.read_text())["inputs"])
    assert read(tmp_path) == before
    assert not list((tmp_path / "operations/references/records").glob("*.json"))


def test_tampered_prepared_snapshot_is_rejected(tmp_path):
    workspace(tmp_path)
    (tmp_path / "input.xyz").write_text("geometry")
    path = prepared(tmp_path)
    prepare_job(tmp_path, {"request_file": str(path)})
    snapshot = tmp_path / "operations/references/records/prepared_1.json"
    value = json.loads(snapshot.read_text())
    value["payload"]["request"]["command"] = ["false"]
    snapshot.write_text(json.dumps(value))
    with pytest.raises(ReferenceError, match="prepared_snapshot_changed"):
        resolve_prepared_job(tmp_path, {"prepared_ref": "prepared_1"})


@pytest.mark.usefixtures("execution_target_fixture")
def test_repeated_reference_submissions_reuse_the_same_real_job(tmp_path):
    workspace(tmp_path)
    (tmp_path / "input.xyz").write_text("geometry")
    marker = tmp_path / "launches.txt"
    path = prepared(tmp_path, command=[sys.executable, "-c", f"from pathlib import Path; Path({str(marker)!r}).open('a').write('run\\n')"])
    ref = prepare_job(tmp_path, {"request_file": str(path)})["prepared_ref"]
    params = {"prepared_ref": ref}
    def launch(_):
        try:
            return execute("job_start", tmp_path, params)
        except JobSubmissionError:
            # A competing dispatcher may not yet have committed its receipt.
            # The caller must reconcile that identity, never submit new work.
            return None
    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(launch, range(2)))
    first = next(result for result in outcomes if result is not None)
    assert execute("job_start", tmp_path, params)["job_id"] == first["job_id"]
    # Collect waits for this very small fixture Job to finish; no solver or
    # long-lived service is involved.
    import time
    for _ in range(200):
        if execute_job("status", {"workspace_root": str(tmp_path), "job_id": first["job_id"]})["state"] in {"succeeded", "failed"}:
            break
        time.sleep(.01)
    assert marker.read_text() == "run\n"
    assert len(list((tmp_path/"operations/executions").glob("*.json"))) == 1
    assert execute_job("collect", {"workspace_root": str(tmp_path), "job_id": first["job_id"]})["status"]["state"] == "succeeded"


def test_registry_index_and_snapshot_recover_as_one_transaction(tmp_path, monkeypatch):
    from research_agent.foundation import transactions
    workspace(tmp_path)
    (tmp_path / "input.xyz").write_text("geometry")
    path = prepared(tmp_path)
    original = transactions._atomic_json
    def fail_index(target, value):
        if target == tmp_path / "operations/identifiers.json":
            raise OSError("simulated reference index write failure")
        return original(target, value)
    monkeypatch.setattr(transactions, "_atomic_json", fail_index)
    with pytest.raises(OSError, match="index write failure"):
        prepare_job(tmp_path, {"request_file": str(path)})
    monkeypatch.setattr(transactions, "_atomic_json", original)
    value = prepare_job(tmp_path, {"request_file": str(path)})
    assert value["prepared_ref"] == "prepared_1"
    assert resolve_prepared_job(tmp_path, {"prepared_ref": "prepared_1"})["work_id"] == "work_one"
    assert len(list((tmp_path / "operations/references/records").glob("*.json"))) == 1


@pytest.mark.parametrize("change, error", [
    ({"request_sha256": "0" * 64}, "prepared_request_changed"),
    ({"request_sha256": None}, "prepared_request_digest_required"),
    ({"request_sha256": None, "command": []}, "prepared_override_forbidden: remove top-level command"),
    ({"metadata": {"resources": {"cpus": 1}}}, "prepared_override_forbidden: remove top-level metadata"),
    ({"command": ["false"]}, "prepared_override_forbidden"),
    ({"request_id": "replacement"}, "prepared_override_forbidden: remove top-level request_id"),
])
def test_file_submission_rejection_does_not_register_or_stage(tmp_path, change, error):
    workspace(tmp_path)
    (tmp_path / "input.xyz").write_text("geometry")
    path = prepared(tmp_path)
    params = {"request_file": str(path), "request_sha256": hashlib.sha256(path.read_bytes()).hexdigest(), **change}
    before = read(tmp_path)
    with pytest.raises(ValueError, match=error):
        execute("job_start", tmp_path, params)
    assert read(tmp_path) == before
    assert not list((tmp_path / "operations/references/records").glob("*.json"))
    assert not list((tmp_path / "operations/jobs").glob("*.json"))
    assert not list((tmp_path / "runs/jobs").glob("*"))


@pytest.mark.usefixtures("execution_target_fixture")
def test_file_submission_freezes_one_read_and_replays_without_execution(tmp_path, monkeypatch):
    from research_agent.application import references
    import time

    workspace(tmp_path)
    (tmp_path / "input.xyz").write_text("geometry")
    marker = tmp_path / "launches.txt"
    path = prepared(tmp_path, command=[sys.executable, "-c",
        f"from pathlib import Path; Path({str(marker)!r}).open('a').write('run\\n')"])
    encoded = path.read_bytes()
    params = {"request_file": str(path), "request_sha256": hashlib.sha256(encoded).hexdigest()}
    original = references.read_prepared_file
    reads = []

    def read_and_replace(root, request):
        value = original(root, request)
        reads.append(value)
        # Mutation after resolution must neither change the staged command
        # nor be silently incorporated by a second parser in another layer.
        path.write_text(json.dumps({"command": ["false"]}))
        return value

    monkeypatch.setattr(references, "read_prepared_file", read_and_replace)
    first = execute("job_start", tmp_path, params)
    assert len(reads) == 1
    assert first["prepared_ref"] == "prepared_1"
    frozen = resolve_prepared_job(tmp_path, {"prepared_ref": "prepared_1"})
    assert frozen["command"] == json.loads(encoded)["command"]
    path.write_bytes(encoded)
    replay = execute("job_start", tmp_path, params)
    assert replay["prepared_ref"] == "prepared_1"
    assert replay["job_id"] == first["job_id"]
    assert execute("job_start", tmp_path, {"prepared_ref": "prepared_1"})["job_id"] == first["job_id"]
    for _ in range(200):
        status = execute_job("status", {"workspace_root": str(tmp_path), "job_id": first["job_id"]})
        if status["state"] in {"succeeded", "failed"}:
            break
        time.sleep(.01)
    assert status["state"] == "succeeded"
    assert marker.read_text() == "run\n"
    assert len(list((tmp_path/"operations/executions").glob("*.json"))) == 1
    assert len(list((tmp_path / "operations/references/records").glob("p*.json"))) == 1


@pytest.mark.usefixtures("execution_target_fixture")
def test_file_reference_and_attempt_recover_in_the_same_dispatch_transaction(tmp_path, monkeypatch):
    from research_agent.foundation import transactions

    workspace(tmp_path)
    (tmp_path / "input.xyz").write_text("geometry")
    marker = tmp_path / "launches.txt"
    path = prepared(tmp_path, command=[sys.executable, "-c",
        f"from pathlib import Path; Path({str(marker)!r}).touch()"])
    params = {"request_file": str(path), "request_sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
    original = transactions._atomic_json

    def fail_index(target, value):
        if target == tmp_path / "operations/jobs/job_1.json":
            raise OSError("simulated index failure before dispatch")
        return original(target, value)

    monkeypatch.setattr(transactions, "_atomic_json", fail_index)
    with pytest.raises(OSError, match="index failure"):
        execute("job_start", tmp_path, params)
    monkeypatch.setattr(transactions, "_atomic_json", original)
    replay = execute("job_start", tmp_path, params)
    assert replay["state"] == "unknown"
    assert not marker.exists()
    assert resolve_prepared_job(tmp_path, {"prepared_ref": "prepared_1"})["work_id"] == "work_one"
    attempts = list((tmp_path/"operations/executions").glob("*.json"))
    assert len(attempts) == 1
    intent = json.loads((tmp_path / f"operations/jobs/{replay['job_id']}.json").read_text())
    assert intent["prepared_ref"] == "prepared_1"
    assert intent["job_id"] == json.loads(attempts[0].read_text())["job_id"]


def test_prepared_snapshot_cannot_be_rebound_to_another_allocation(tmp_path):
    workspace(tmp_path)
    (tmp_path / 'input.xyz').write_text('geometry')
    path = prepared(tmp_path)
    first = prepare_job(tmp_path, {'request_file': str(path)})['prepared_ref']
    path.write_text(path.read_text().replace('"pass"', '"print(2)"'))
    second = prepare_job(tmp_path, {'request_file': str(path)})['prepared_ref']
    records = tmp_path / 'operations/references/records'
    copied = json.loads((records / f'{second}.json').read_text())
    copied['ref'] = first
    (records / f'{first}.json').write_text(json.dumps(copied))
    with pytest.raises(ReferenceError, match='reference_registry_invalid'):
        resolve_prepared_job(tmp_path, {'prepared_ref': first})


@pytest.mark.parametrize("bad_outputs,expected_code", [
    ("out.txt", "prepared_request_invalid"),
    (["out.txt"], "prepared_request_invalid"),
    ([123], "prepared_request_invalid"),
    ([{"required": True}], "prepared_request_invalid"),
    ([{"path": ""}], "prepared_request_invalid"),
    ([{"path": "   "}], "prepared_request_invalid"),
    ([{"path": 42}], "prepared_request_invalid"),
    ([{"path": "/etc/passwd"}], "prepared_request_invalid"),
    ([{"path": "../escape.txt"}], "prepared_request_invalid"),
    ([{"path": "sub/../escape.txt"}], "prepared_request_invalid"),
    ([{"path": "."}], "prepared_request_invalid"),
    ([{"path": "./", "recursive": True}], "prepared_request_invalid"),
    ([{"path": "out.txt", "min_bytes": -1}], "prepared_request_invalid"),
    ([{"path": "out.txt", "min_bytes": True}], "prepared_request_invalid"),
    ([{"path": "out.txt", "min_bytes": "10"}], "prepared_request_invalid"),
    ([{"path": "out.txt", "required": "yes"}], "prepared_request_invalid"),
    ([{"path": "out.txt", "media_type": ""}], "prepared_request_invalid"),
    ([{"path": "out.txt", "unknown_field": 1}], "prepared_request_invalid"),
    ([{"path": "out.txt", "recursive": "yes"}], "prepared_request_invalid"),
    ([{"path": "results/"}], "prepared_output_directory_hint"),
    ([{"path": "results/", "recursive": False}], "prepared_output_directory_hint"),
])
def test_prepare_job_validates_output_declarations_strictly(tmp_path, bad_outputs, expected_code):
    workspace(tmp_path)
    (tmp_path / "input.xyz").write_text("geometry")
    path = prepared(tmp_path, outputs=bad_outputs)
    with pytest.raises(ReferenceError, match=expected_code):
        prepare_job(tmp_path, {"request_file": str(path)})


def test_prepare_job_accepts_valid_recursive_directory_output(tmp_path):
    workspace(tmp_path)
    (tmp_path / "input.xyz").write_text("geometry")
    path = prepared(tmp_path, outputs=[{"path": "results/", "recursive": True, "required": True}])
    result = prepare_job(tmp_path, {"request_file": str(path)})
    assert result["prepared_ref"] == "prepared_1"


def test_session_selection_applies_to_resolved_job_commands(tmp_path, monkeypatch):
    from research_agent.foundation import plugin_sessions

    workspace(tmp_path)
    (tmp_path / "input.xyz").write_text("geometry")
    store = tmp_path / "plugins/.versions/demo"
    active, stale = store / ("a" * 64), store / ("b" * 64)
    for revision in (active, stale):
        revision.mkdir(parents=True)
        (revision / "run.py").write_text("pass")
    alias = tmp_path / "old-script"
    alias.symlink_to(stale / "run.py")
    command = [sys.executable, str(alias)]
    path = prepared(tmp_path, command=command)
    ref = prepare_job(tmp_path, {"request_file": str(path)})["prepared_ref"]
    monkeypatch.setenv(plugin_sessions.ENVIRONMENT, "fixture")
    linked = tmp_path / "active-link"
    linked.symlink_to(active, target_is_directory=True)
    monkeypatch.setattr(plugin_sessions, "read_binding", lambda _: {"plugins": [{"root": str(linked)}]})
    for params in ({"command": command}, {"prepared_ref": ref},
                   {"request_file": str(path), "request_sha256": hashlib.sha256(path.read_bytes()).hexdigest()}):
        with pytest.raises(ValueError, match="inactive_plugin_resource"):
            execute_job("start", {"workspace_root": str(tmp_path), **params})
    assert not list((tmp_path / "runs/jobs").glob("*"))
