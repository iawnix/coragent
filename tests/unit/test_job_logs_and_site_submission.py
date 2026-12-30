"""Unit tests for unified job_logs (staged/shared/SSH) and configurable site submission parameters."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shlex
import stat
import subprocess
import sys

import pytest
from jsonschema import Draft202012Validator

from research_agent.application.api import execute
from research_agent.jobs import ExternalJobPlatform, JobSpec, JobState
from research_agent.jobs.config_contract import (
    job_config_schema,
    resolve_submission,
    validate_job_config,
)
from research_agent.research.workspace import admit_research_workspace, initialize_workspace
from tests.support.platforms import execution_config
from tests.unit.test_batch_schedulers import module as batch_module
from tests.unit.test_external_jobs import application_queue, queue, spec


def _write_staged_logs(platform: ExternalJobPlatform, receipt, *, stdout: str = "", stderr: str = "", sched_out: str = ""):
    remote_dir = Path(receipt.metadata["remote_dir"])
    logs_dir = remote_dir / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    if stdout:
        (logs_dir / "stdout.log").write_text(stdout, encoding="utf-8")
    if stderr:
        (logs_dir / "stderr.log").write_text(stderr, encoding="utf-8")
    if sched_out:
        (logs_dir / "scheduler.stdout").write_text(sched_out, encoding="utf-8")


def test_job_logs_reads_live_staged_streams_incrementally_and_detects_truncation(queue, tmp_path):
    config, state = queue
    platform = ExternalJobPlatform(config)
    receipt = platform.start(spec(tmp_path, command=("/bin/true",)))
    assert platform.status(receipt).state == JobState.QUEUED

    # Before logs exist, report available=False without failing.
    missing = platform.logs(receipt, stream="stdout")
    assert missing["available"] is False
    assert missing["finished"] is False
    assert missing["source"] == "staged"
    assert missing["text"] == ""

    # Write live stdout and scheduler_stdout while job is still queued/running.
    _write_staged_logs(platform, receipt, stdout="step 1: E=-10.5\nstep 2: E=-11.2\n", sched_out="assigned node fed1\n")

    # Omit offset -> tail limited bytes.
    tail = platform.logs(receipt, stream="stdout", limit=16)
    assert tail["available"] is True
    assert tail["source"] == "staged"
    assert tail["truncated"] is True
    assert tail["eof"] is True
    assert tail["text"] == "step 2: E=-11.2\n"
    ident = tail["identity"]
    off = tail["offset"]

    # Append more output and read incrementally from prior offset + identity.
    stdout_path = Path(receipt.metadata["remote_dir"]) / "logs" / "stdout.log"
    with stdout_path.open("a", encoding="utf-8") as handle:
        handle.write("step 3: converged\n")
    inc = platform.logs(receipt, stream="stdout", offset=off, identity=ident)
    assert inc["available"] is True
    assert inc["reset"] is False
    assert inc["text"] == "step 3: converged\n"
    assert inc["eof"] is True

    # Scheduler log stream is also readable.
    sched = platform.logs(receipt, stream="scheduler_stdout", offset=0)
    assert sched["available"] is True
    assert sched["text"] == "assigned node fed1\n"

    # Truncating file resets offset and sets reset=True.
    stdout_path.write_text("restarted\n", encoding="utf-8")
    after_trunc = platform.logs(receipt, stream="stdout", offset=inc["offset"], identity=ident)
    assert after_trunc["reset"] is True
    assert after_trunc["text"] == "restarted\n"


def test_job_logs_rejects_symlinks_inside_logs_directory(queue, tmp_path):
    config, _state = queue
    platform = ExternalJobPlatform(config)
    receipt = platform.start(spec(tmp_path, command=("/bin/true",)))
    secret = tmp_path / "secret.txt"
    secret.write_text("do-not-leak\n", encoding="utf-8")
    logs_dir = Path(receipt.metadata["remote_dir"]) / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    (logs_dir / "stdout.log").symlink_to(secret)
    with pytest.raises(ValueError, match="unsafe job log"):
        platform.logs(receipt, stream="stdout")


def test_job_logs_works_over_ssh_transport(queue, tmp_path):
    config, _state = queue
    ssh_config = {**config, "transport": "ssh", "ssh_host": "fixture-cluster"}
    platform = ExternalJobPlatform(ssh_config)
    # Run the remote command locally to test _read_remote_log end-to-end without real SSH daemon.
    platform.run_command = lambda script, check=True: subprocess.run(
        ["/bin/sh", "-c", script], text=True, capture_output=True, check=check
    )
    remote_dir = tmp_path / "remote_job_dir"
    (remote_dir / "logs").mkdir(parents=True)
    (remote_dir / "logs" / "stderr.log").write_text("SCF iteration 1\nSCF iteration 2\n", encoding="utf-8")

    # Test _read_remote_log directly with offset=0, incremental read, and tail.
    first = platform._read_remote_log(str(remote_dir), ("logs", "stderr.log"), offset=0, limit=16, identity=None)
    assert first["available"] is True
    assert first["text"] == "SCF iteration 1\n"
    assert first["eof"] is False
    second = platform._read_remote_log(
        str(remote_dir), ("logs", "stderr.log"), offset=first["offset"], limit=64, identity=first["identity"]
    )
    assert second["reset"] is False
    assert second["text"] == "SCF iteration 2\n"
    assert second["eof"] is True

    # Symlink inside remote logs directory must fail.
    secret = tmp_path / "remote_secret.txt"
    secret.write_text("secret", encoding="utf-8")
    (remote_dir / "logs" / "stdout.log").symlink_to(secret)
    with pytest.raises(RuntimeError, match="remote job log read failed"):
        platform._read_remote_log(str(remote_dir), ("logs", "stdout.log"), offset=0, limit=64, identity=None)


def test_job_logs_application_api_handles_shared_and_not_submitted(queue, tmp_path, monkeypatch):
    root, request, state = application_queue(queue, tmp_path, monkeypatch, file_mode="shared")
    (state / "auto-run").touch()
    started = execute("job_start", root, {
        "request_id": "logs-shared-1",
        "command": ["/bin/sh", "-c", "printf 'hello-shared-log\\n'"],
    })
    res = execute("job_logs", root, {"job_id": started["job_id"], "stream": "stdout", "offset": 0})
    assert res["source"] == "shared"
    assert res["available"] is True
    assert "hello-shared-log" in res["text"]
    assert res["finished"] is True

    # Not-submitted rejected job returns available=False, finished=True without crashing.
    (state / "submit-error.json").write_text(json.dumps({
        "code": "permission_denied", "message": "denied", "retryable": False
    }))
    rejected = execute("job_start", root, {"request_id": "logs-rejected-1", "command": ["/bin/true"]})
    assert rejected["state"] == "failed"
    rej_logs = execute("job_logs", root, {"job_id": rejected["job_id"]})
    assert rej_logs["available"] is False
    assert rej_logs["finished"] is True
    assert rej_logs["state"] == "failed"


def test_job_logs_default_tail_limit_is_4096_bytes_and_explicit_limit_still_works(queue, tmp_path, monkeypatch):
    from research_agent.jobs.log_reader import DEFAULT_JOB_LOGS_LIMIT

    assert DEFAULT_JOB_LOGS_LIMIT == 4096
    root, _request, state = application_queue(queue, tmp_path, monkeypatch, file_mode="shared")
    (state / "auto-run").touch()
    started = execute("job_start", root, {
        "request_id": "logs-default-4k",
        "command": ["/bin/sh", "-c", "python3 -c \"print('A' * 6000 + '\\nTAIL_MARKER')\""],
    })
    tail = execute("job_logs", root, {"job_id": started["job_id"], "stream": "stdout"})
    assert tail["available"] is True
    assert tail["truncated"] is True
    assert tail["eof"] is True
    assert len(tail["text"].encode("utf-8")) == 4096
    assert tail["text"].endswith("TAIL_MARKER\n")

    wider = execute("job_logs", root, {"job_id": started["job_id"], "stream": "stdout", "limit": 8192})
    assert wider["truncated"] is False
    assert len(wider["text"].encode("utf-8")) > 6000


def test_acceptance_zero_backend_target_executes_real_staged_probe_and_cleans_up(queue, tmp_path, monkeypatch):
    from coragent_packaging.installer import _job_acceptance as acceptance
    from research_agent.jobs.config_contract import configured_targets, load_job_config

    _root, _request, state = application_queue(queue, tmp_path, monkeypatch, file_mode="staged")
    (state / "auto-run").touch()
    config_path = Path(os.environ["CORAGENT_JOB_CONFIG"])
    target_name = next(iter(configured_targets(load_job_config(config_path))))
    package_root = Path(__file__).resolve().parents[2]
    report = acceptance.accept(
        config_path,
        package_root,
        tmp_path / "acceptance-real-probe",
        [target_name],
        30,
        profile_data={},
    )
    row = report["targets"][target_name]
    assert row["status"] == "execution_verified", row
    assert row["tested_backends"] == []
    assert row["untested_backends"] == []
    assert len(row["jobs"]) == 1
    assert row["jobs"][0]["probe"] == "scheduler_execution"
    assert row["jobs"][0]["status"] == "execution_verified"


def _batch_config(executor, submission):
    return {"execution": execution_config("hpc", {"hpc": {
        "executor": executor,
        "transport": "local",
        "work_root": "/tmp/hpc-work",
        "handler": ["/usr/bin/python3", "/opt/coragent/batch.py", executor] if executor != "qrun" else ["qrun", "handler"],
        "submission": submission,
    }})}


def test_site_submission_config_schema_and_flags_for_slurm_pbs_torque():
    schema = Draft202012Validator(job_config_schema())
    handler = batch_module()

    # Slurm: account, qos, constraint, gres, extra_args
    slurm_cfg = _batch_config("slurm", {
        "queue": "gpu",
        "account": "chem_proj-01",
        "qos": "high",
        "constraint": "a100&nvlink",
        "gres": "gpu:a100:2",
        "extra_args": ["--exclusive", "--mail-type=NONE"],
        "resources": {"cpus": 8, "memory_mb": 16384, "walltime": "04:00:00"},
    })
    assert not list(schema.iter_errors(slurm_cfg))
    validated = validate_job_config(slurm_cfg)
    resolved = resolve_submission(validated, "hpc/main")
    assert resolved["account"] == "chem_proj-01"
    assert resolved["extra_args"] == ["--exclusive", "--mail-type=NONE"]
    prog, args = handler.submit_arguments("slurm", {
        "request_id": "coragent-" + "a" * 64, "job_id": "job_1",
        "cwd": "/shared/jobs/job_1", "script": "/shared/jobs/job_1/run.sh",
        **resolved,
    })
    assert prog == "sbatch"
    for expected in ("--partition=gpu", "--account=chem_proj-01", "--qos=high",
                     "--constraint=a100&nvlink", "--gres=gpu:a100:2", "--exclusive", "--mail-type=NONE"):
        assert expected in args

    # Slurm rejects gres + resources.gpus together.
    with pytest.raises(ValueError, match="gres or resources.gpus"):
        handler.submit_arguments("slurm", {"cwd": "/fixture",
            "gres": "gpu:1", "resources": {"cpus": 4, "gpus": 1}})

    # PBS: account + extra_args supported; qos/constraint/gres rejected.
    pbs_cfg = _batch_config("pbs", {
        "queue": "workq", "account": "P12345", "extra_args": ["-W", "group_list=chem"],
        "resources": {"cpus": 4, "memory_mb": 8192},
    })
    assert not list(schema.iter_errors(pbs_cfg))
    pbs_res = resolve_submission(validate_job_config(pbs_cfg), "hpc/main")
    prog, args = handler.submit_arguments("pbs", {
        "request_id": "coragent-" + "b" * 64, "job_id": "job_2",
        "cwd": "/shared/jobs/job_2", "script": "/shared/jobs/job_2/run.sh",
        **pbs_res,
    })
    assert prog == "qsub" and "-A" in args and "P12345" in args and "-W" in args and "group_list=chem" in args
    with pytest.raises(ValueError, match="does not support"):
        handler.submit_arguments("pbs", {"cwd": "/fixture",
            "qos": "normal", "resources": {"cpus": 2}})

    # Torque: native GPUs (nodes=1:ppn=4:gpus=2), account, gres, extra_args.
    torque_gpu_cfg = _batch_config("torque", {
        "account": "acct1", "resources": {"cpus": 4, "memory_mb": 4096, "gpus": 2},
    })
    assert not list(schema.iter_errors(torque_gpu_cfg))
    t_res = resolve_submission(validate_job_config(torque_gpu_cfg), "hpc/main")
    _, args = handler.submit_arguments("torque", {
        "request_id": "coragent-" + "c" * 64, "job_id": "job_3",
        "cwd": "/shared/jobs/job_3", "script": "/shared/jobs/job_3/run.sh",
        **t_res,
    })
    assert "nodes=1:ppn=4:gpus=2" in args and "-A" in args and "acct1" in args

    torque_gres_cfg = _batch_config("torque", {
        "gres": "gpu:2", "resources": {"cpus": 4, "memory_mb": 4096},
    })
    _, args = handler.submit_arguments("torque", {
        "request_id": "coragent-" + "d" * 64, "job_id": "job_4",
        "cwd": "/shared/jobs/job_4", "script": "/shared/jobs/job_4/run.sh",
        **resolve_submission(validate_job_config(torque_gres_cfg), "hpc/main"),
    })
    assert "nodes=1:ppn=4" in args and "gres=gpu:2" in args


def test_site_submission_extra_args_security_and_scheduler_guards():
    # Per-job requested extra_args must be rejected (admin-config-only).
    validated = validate_job_config(_batch_config("slurm", {"resources": {"cpus": 2}}))
    with pytest.raises(ValueError, match="installation-configured only"):
        resolve_submission(validated, "hpc/main", requested={"extra_args": ["--exclusive"]})

    # Reserved flags (including attached short flags and --export/-m) cannot be overridden via extra_args.
    for flag in (
        "--comment=spoof", "--output=/tmp/x", "--wrap=id", "--export=NONE",
        "-v", "-vCORAGENT_REQUEST_ID=spoof", "-N", "-Nspoof", "-o/tmp/x",
        "-e/tmp/y", "-Jspoof", "-D/tmp", "-ry", "-mbe", "--",
    ):
        with pytest.raises(ValueError, match="reserved scheduler flag"):
            validate_job_config(_batch_config("slurm", {"extra_args": [flag], "resources": {"cpus": 1}}))

    # The core accepts opaque adapter configuration; native adapters enforce
    # their own batch-site semantics at submission time.
    batch = batch_module()
    for args in (["-W", "stagein=file"], ["-Wgroup_list=chem,depend=after:123"]):
        with pytest.raises(ValueError, match="reserved PBS -W attribute"):
            batch.submit_arguments("pbs", {"cwd": "/fixture", "script": "/fixture/run.sh",
                "job_id": "job_1", "request_id": "request_1", "extra_args": args})
    with pytest.raises(ValueError, match='use select'):
        validate_job_config(_batch_config('pbs', {
            'resources': {'select': '1:ncpus=2', 'gpus': 1}}))
    for scheduler, fields in (
        ('torque', {'gres': 'gpu:1', 'resources': {'cpus': 2, 'gpus': 1}}),
        ('torque', {'resources': {'select': '1:ncpus=2'}}),
    ):
        validate_job_config(_batch_config(scheduler, fields))
        with pytest.raises(ValueError):
            batch.submit_arguments(scheduler, {'cwd': '/fixture', 'script': '/fixture/run.sh',
                'job_id': 'job_1', 'request_id': 'request_1', **fields})


def test_audit_p0_regressions_resolver_path_and_catalog_rebind(tmp_path):
    import hashlib
    from coragent_packaging.installer import _job_target
    from research_agent.bootstrap.migration import rebind_installation
    from research_agent.bootstrap.layout import paths as layout_paths

    # 1) _job_target validates <store>/<section>/<sha256>/<filename>.toml (including name_resolver).
    import base64
    import platform as _platform
    store = tmp_path / "store"
    content = "[backends.pubchem]\ncache_dir = '/tmp/c'\n"
    digest = hashlib.sha256(content.encode()).hexdigest()
    good_path = store / "plugins" / "chemical" / "name_resolver" / digest / "name-resolver.toml"
    rel = good_path.relative_to(store)
    assert len(rel.parts) == 5 and rel.parts[3] == digest
    # Directly verify private_file + validation path via mocked install().
    orig_install = _job_target.install
    target_platform = {"system": _platform.system(), "machines": [_platform.machine()], "glibc": "2.17"}
    lock_raw = b"# lock\n"
    lock_b64 = base64.b64encode(lock_raw).decode()
    lock_checksum = hashlib.sha256(lock_raw + b"\0").hexdigest()
    try:
        _job_target.install = lambda *a, **k: {"lock_sha256": lock_checksum, "inventory_sha256": "b" * 64}
        lock_path = store / "locks" / lock_checksum / "lock.txt"
        prefix_path = store / f"env-{lock_checksum[:16]}"
        res = _job_target.provision({
            "store": str(store),
            "binding": {"manager": "conda", "conda_executable": "/bin/true", "prefix": str(prefix_path), "lock_ref": str(lock_path)},
            "files": {"lock.txt": lock_b64},
            "profile": {"lock": "lock.txt", "platform": target_platform},
            "owner": "owner1",
            "plugin_configs": [{"path": str(good_path), "content": content, "plugin_id": "chemical", "section": "name_resolver"}],
        })
        assert res["status"] == "environment_verified"
        assert good_path.read_text() == content
        with pytest.raises(ValueError, match="target_plugin_config_path_mismatch"):
            _job_target.provision({
                "store": str(store),
                "binding": {"manager": "conda", "conda_executable": "/bin/true", "prefix": str(prefix_path), "lock_ref": str(lock_path)},
                "files": {"lock.txt": lock_b64},
                "profile": {"lock": "lock.txt", "platform": target_platform},
                "owner": "owner1",
                "plugin_configs": [{"path": str(tmp_path / "escape.toml"), "content": content, "plugin_id": "chemical", "section": "name_resolver"}],
            })
    finally:
        _job_target.install = orig_install

    # 2) rebind_installation updates dict-shaped catalog["workspaces"].
    install_root = tmp_path / "install"
    old_ws_root = tmp_path / "old-ws"
    new_ws_root = tmp_path / "new-ws"
    ws_dir = new_ws_root / "proj1"
    (ws_dir / ".coragent").mkdir(parents=True)
    (ws_dir / ".coragent/workspace.json").write_text(json.dumps({
        "schema_version": "research-workspace/1",
        "workspace_id": "ws_1",
        "workspace_root": str(old_ws_root / "proj1"),
    }))
    catalog_dir = new_ws_root / ".coragent-catalog"
    catalog_dir.mkdir(parents=True)
    catalog_file = catalog_dir / "workspaces.json"
    catalog_file.write_text(json.dumps({
        "schema_version": "coragent-workspace-catalog/1",
        "workspaces": {
            "ws_1": {
                "workspace_id": "ws_1",
                "source_root": str(old_ws_root / "proj1"),
                "label": "proj1",
            }
        },
    }))
    layout = layout_paths(install_root)
    layout.initialize()
    layout.update_config(workspace_root=str(new_ws_root))
    report = rebind_installation(install_root, old_workspace_root=old_ws_root, new_workspace_root=new_ws_root, dry_run=False)
    assert report["changes"]["catalog"]
    updated_catalog = json.loads(catalog_file.read_text())
    assert updated_catalog["workspaces"]["ws_1"]["source_root"] == str(ws_dir.resolve())


def test_job_ssh_multiplexing_is_opt_in_and_scoped_by_alias_and_config(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from research_agent.jobs import environment, transport

    calls = []

    def capture(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0)

    target = transport.SSHTransport({"ssh_host": "alpha", "ssh_config": "/config"}, capture=capture)
    monkeypatch.delenv("CORAGENT_JOB_SSH_CONTROL_DIR", raising=False)
    assert not any("Control" in arg for arg in target.argv())
    # Model a short private runtime path without creating a socket or starting ssh.
    root = Path("/run/user/1000/coragent")
    monkeypatch.setenv("CORAGENT_JOB_SSH_CONTROL_DIR", str(root))
    info = SimpleNamespace(st_mode=stat.S_IFDIR | 0o700, st_uid=os.getuid())
    original = Path.lstat
    monkeypatch.setattr(Path, "lstat", lambda p: info if p == root else original(p))
    access = os.access
    writable = True

    def check_access(path, mode, **kwargs):
        if path == root:
            assert mode == os.W_OK | os.X_OK
            return writable
        return access(path, mode, **kwargs)

    monkeypatch.setattr(os, "access", check_access)
    argv = target.argv()
    assert "ControlMaster=auto" in argv and "ControlPersist=180" in argv
    path, = [arg for arg in argv if arg.startswith("ControlPath=")]
    assert path.endswith("-%C") and path.startswith(f"ControlPath={root}/")
    assert path not in environment.job_ssh_command("beta", "/config", 15)
    assert path not in environment.job_ssh_command("alpha", "/other", 15)
    target.copy(tmp_path / "input", "/work/input")
    assert shlex.split(calls[0][calls[0].index("-e") + 1]) == argv[:-1]
    writable = False
    with pytest.raises(ValueError, match="CORAGENT_JOB_SSH_CONTROL_DIR must be writable"):
        target.argv()
    info.st_mode = stat.S_IFDIR | 0o755
    with pytest.raises(ValueError, match="private owned"):
        target.argv()
    info.st_mode = stat.S_IFDIR | 0o700
    info.st_uid += 1
    with pytest.raises(ValueError, match="private owned"):
        target.argv()
    monkeypatch.setenv("CORAGENT_JOB_SSH_CONTROL_DIR", "/run/%C")
    with pytest.raises(ValueError, match="physical path"):
        target.argv()
    monkeypatch.setenv("CORAGENT_JOB_SSH_CONTROL_DIR", str(tmp_path / "missing"))
    with pytest.raises(ValueError, match="CORAGENT_JOB_SSH_CONTROL_DIR.*existing directory"):
        target.argv()


def test_ssh_config_args_bypasses_unmapped_system_ssh_config_in_user_namespace(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from research_agent.jobs import environment, transport

    orig_stat = environment.os.stat
    assert environment.ssh_config_args("/custom/ssh_config") == ["-F", "/custom/ssh_config"]

    monkeypatch.setattr(environment.os, "stat", lambda p, *a, **kw: SimpleNamespace(st_uid=0) if str(p) == "/etc/ssh/ssh_config" else orig_stat(p, *a, **kw))
    assert environment.ssh_config_args() == []

    monkeypatch.setattr(environment.os, "stat", lambda p, *a, **kw: SimpleNamespace(st_uid=65534) if str(p) == "/etc/ssh/ssh_config" else orig_stat(p, *a, **kw))
    monkeypatch.setattr(environment.os, "getuid", lambda: 1000)
    monkeypatch.setenv("HOME", str(tmp_path))
    assert environment.ssh_config_args() == ["-F", "/dev/null"]

    ssh_dir = tmp_path / ".ssh"
    ssh_dir.mkdir(mode=0o700)
    user_cfg = ssh_dir / "config"
    user_cfg.write_text("Host iaw.hpc\n  HostName 127.0.0.1\n", encoding="utf-8")
    assert environment.ssh_config_args() == ["-F", str(user_cfg)]
    argv = transport.SSHTransport({"ssh_host": "iaw.hpc"}).argv()
    assert argv == ["ssh", "-o", "ConnectTimeout=15", "-o", "BatchMode=yes", "-F", str(user_cfg), "iaw.hpc"]


@pytest.mark.parametrize("executor", ["slurm", "torque"])
def test_gpu_limits_apply_to_all_submission_forms(executor):
    raw = _batch_config(executor, {})
    entry = raw["execution"]["platforms"]["hpc"]["schedulers"]["main"]
    entry["limits"] = {"gpus": 1}
    config = validate_job_config(raw)
    for request in [{"resources": {"gpus": 4}}, {"gres": "gpu:4"}, {"gres": "gpu:a100:4"}]:
        with pytest.raises(ValueError, match="submission_resource_limit"):
            resolve_submission(config, "hpc/main", requested=request)
    assert resolve_submission(config, "hpc/main", requested={"resources": {"gpus": 1}})["resources"]["gpus"] == 1
    entry["submission"] = {"gres": "gpu:4"}
    with pytest.raises(ValueError, match="submission_resource_limit_unverifiable"):
        validate_job_config(raw)


@pytest.mark.parametrize("scope", ["platform", "scheduler", "binding", "platform_binding"])
@pytest.mark.parametrize("limit, submission", [
    ("gpus", {"gres": "gpu:4"}),
    *[(key, {"resources": {"select": "1:ncpus=2"}}) for key in ("cpus", "memory_mb", "gpus")],
])
def test_editor_and_runtime_reject_unverifiable_limited_defaults(scope, limit, submission):
    raw = _batch_config("slurm" if "gres" in submission else "pbs", {})
    platform = raw["execution"]["platforms"]["hpc"]
    entry = platform["schedulers"]["main"]
    if scope in ("binding", "platform_binding"):
        owner = platform if scope == "platform_binding" else entry
        owner["bindings"] = {"test": {"command": "true", "submission": submission}}
    else:
        (platform if scope == "platform" else entry)["submission"] = submission
    validator = Draft202012Validator(job_config_schema())
    entry["limits"] = {"max_in_flight": 1}
    validator.validate(raw)
    validate_job_config(raw)
    entry["limits"][limit] = 1
    assert not validator.is_valid(raw)
    with pytest.raises(ValueError, match="submission_resource_limit_unverifiable"):
        validate_job_config(raw)


@pytest.mark.parametrize("submission", [{"gres": "gpu:4"}, {"resources": {"select": "1:ngpus=4"}}])
def test_platform_binding_limits_require_the_matching_override_on_each_capped_entry(submission):
    raw = _batch_config("slurm" if "gres" in submission else "pbs", {})
    platform = raw["execution"]["platforms"]["hpc"]
    platform["bindings"] = {"site.tool": {"command": "true", "submission": submission}}
    entries = platform["schedulers"]
    entries["limited"] = {**entries["main"], "limits": {"gpus": 1}, "bindings": {}}
    overrides = entries["limited"]["bindings"]
    generic = Draft202012Validator(job_config_schema())
    named = Draft202012Validator(job_config_schema(binding_names=platform["bindings"]))
    assert not generic.is_valid(raw)
    assert not named.is_valid(raw)
    overrides["other"] = {"command": "true"}
    with pytest.raises(ValueError, match="submission_resource_limit_unverifiable"):
        validate_job_config(raw)
    assert not named.is_valid(raw)
    overrides["site.tool"] = {"command": "true", "submission": {"resources": {"gpus": 1}}}
    validate_job_config(raw)
    generic.validate(raw)
    named.validate(raw)
    entries["main"]["limits"] = {"gpus": 1}
    assert not generic.is_valid(raw)
    assert not named.is_valid(raw)
    with pytest.raises(ValueError, match="submission_resource_limit_unverifiable"):
        validate_job_config(raw)


def test_editor_schema_for_config_only_uses_platform_binding_names(tmp_path):
    source = tmp_path / "job.toml"
    source.write_text('[execution.platforms.hpc.bindings."site.tool"]\ncommand = "/private/runner"\n')
    script = Path(__file__).resolve().parents[2] / "tools/update_job_schema.py"
    output = subprocess.check_output([sys.executable, str(script), "--for-config", str(source)], text=True)
    assert "/private/runner" not in output
    schema = json.loads(output)
    assert schema == job_config_schema(binding_names=["site.tool"])
    Draft202012Validator.check_schema(schema)
