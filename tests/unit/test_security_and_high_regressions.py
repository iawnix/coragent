"""Regression tests for Critical and High security, scientific, runtime and packaging fixes."""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _load_module(name: str, relative: str):
    import importlib.util

    spec = importlib.util.spec_from_file_location(name, ROOT / relative)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


# ---------------------------------------------------------------------------
# 1. Gaussian input sanitizer & geometry safety preflight
# ---------------------------------------------------------------------------

def _valid_gjf(extra_link0: str = "", route: str = "#p M062X/6-31G** Opt", body: str | None = None) -> str:
    if body is None:
        body = "0 1\nC 0.0 0.0 0.0\nH 1.09 0.0 0.0\n"
    prefix = f"{extra_link0}\n" if extra_link0 else ""
    return f"{prefix}%chk=calc.chk\n%nprocshared=4\n%mem=2048MB\n{route}\n\ntitle\n\n{body}\n"


@pytest.mark.parametrize(
    "extra_link0,route,body",
    [
        ("%Subst L101 /tmp/evil", "#p M062X/6-31G** Opt", None),
        ("%KJob L101 1", "#p M062X/6-31G** Opt", None),
        ("%LindaWorkers=node1", "#p M062X/6-31G** Opt", None),
        ("%UnknownBareDirective", "#p M062X/6-31G** Opt", None),
        ("", '#p M062X/6-31G** External("/bin/sh -c id")', None),
        ("", "#p M062X/6-31G** External", None),
        ("", '#p M062X/6-31G** Include("/etc/passwd")', None),
        ("", "#p M062X/6-31G** Opt", "0 1\nC 0.0 0.0 0.0\nH 1.09 0.0 0.0\n\n@/etc/passwd /N\n"),
        ("", "#p M062X/6-31G** Opt", "0 1\nC 0.0 0.0 0.0\nH 1.09 0.0 0.0\n\n@basis.gbs extra_token\n"),
    ],
)
def test_gaussian_input_sanitizer_blocks_bypasses(tmp_path: Path, extra_link0: str, route: str, body: str | None):
    gaussian_input = _load_module("test_gaussian_input_sec", "packs/chemical/_shared/gaussian_input.py")
    path = tmp_path / "bad.gjf"
    path.write_text(_valid_gjf(extra_link0=extra_link0, route=route, body=body))
    with pytest.raises(ValueError):
        gaussian_input.inspect_input(path, "M062X", "6-31G**", 0, 1, 4, 2048)


def test_gaussian_input_allows_bare_nosave_and_local_silent_include(tmp_path: Path):
    gaussian_input = _load_module("test_gaussian_input_ok", "packs/chemical/_shared/gaussian_input.py")
    path = tmp_path / "ok.gjf"
    path.write_text(
        _valid_gjf(
            extra_link0="%NoSave",
            body="0 1\nC 0.0 0.0 0.0\nH 1.09 0.0 0.0\n\n@basis.gbs /N\n",
        )
    )
    info = gaussian_input.inspect_input(path, "M062X", "6-31G**", 0, 1, 4, 2048)
    assert "basis.gbs" in info["references"]
    assert info["geometry_safety"]["status"] == "passed"


@pytest.mark.parametrize(
    "body",
    [
        "0 1\nc 0.0 0.0 0.0\nc 0.1 0.0 0.0\n",
        "0 1\nCL 0.0 0.0 0.0\nCL 0.1 0.0 0.0\n",
        "0 1\nC 0 0.0 0.0 0.0\nC -1 0.1 0.0 0.0\n",
        "0 1\nC(Iso=13) 0.0 0.0 0.0\nC 0.1 0.0 0.0\n",
    ],
)
def test_geometry_safety_catches_case_insensitive_freeze_and_qualified_overlaps(tmp_path: Path, body: str):
    gaussian_input = _load_module("test_gaussian_input_geom", "packs/chemical/_shared/gaussian_input.py")
    path = tmp_path / "overlap.gjf"
    path.write_text(_valid_gjf(body=body))
    with pytest.raises(ValueError, match="geometry safety failed"):
        gaussian_input.inspect_input(path, "M062X", "6-31G**", 0, 1, 4, 2048)


def test_gaussian_input_fails_closed_when_coordinates_unparseable(tmp_path: Path):
    gaussian_input = _load_module("test_gaussian_input_unparsed", "packs/chemical/_shared/gaussian_input.py")
    path = tmp_path / "zmat.gjf"
    path.write_text(_valid_gjf(body="0 1\nC\nH 1 1.09\n"))
    with pytest.raises(ValueError, match="geometry safety preflight"):
        gaussian_input.inspect_input(path, "M062X", "6-31G**", 0, 1, 4, 2048)


# ---------------------------------------------------------------------------
# 2. Reactive pose twist rotation composition
# ---------------------------------------------------------------------------

def test_reactive_pose_nonzero_twist_preserves_alignment():
    np = pytest.importorskip("numpy")
    from tests.unit.chemical_paths import configure

    configure()
    from ensemble_material import canonical
    from material import build_material
    from reactive_pose import generate

    # Two fragments where mobile outward vector is NOT collinear with -direction.
    # C-H fixed fragment along -x, N-O mobile fragment oriented along -y.
    text = "4\nfixture\nC 0.0 0.0 0.0\nH -1.1 0.0 0.0\nN 5.0 0.0 0.0\nO 5.0 -1.2 0.0\n"
    spec = {
        "schema_version": "chemical-material-input/1",
        "format": "xyz",
        "text": text,
        "graph": {"smiles": "[CH:1].[N:2]=[O:3]", "source": "user", "note": "twist test"},
        "graph_to_input": [0, 2, 3, 1],
        "atom_ids": ["C", "H", "N", "O"],
        "charge": 0,
        "multiplicity": 1,
        "electronic_state": {"kind": "ground"},
    }
    mat = build_material(spec, canonical(spec))[0]
    result = generate({
        "schema_version": "chemical-reactive-pose/1",
        "material": mat,
        "bond_changes": [{"atoms": ["C", "N"], "before": 0, "after": 1}],
        "sampling": {"count": 2, "seed": 7, "direction_count": 1, "distances": [[2.0]], "twists": [0.0, 120.0]},
    })
    # Once aligned, both mobile atoms lie on the twist axis. Check the
    # nonzero rotation as well as the retained pose, even though they coincide.
    original, = result["candidates"]
    duplicate, = result["rejected"]
    assert duplicate["diagnostics"]["duplicate_of"] == original["id"]
    assert duplicate["diagnostics"]["transforms"][0]["twist_degrees"] == 120.
    assert np.allclose(original["coordinates"], duplicate["coordinates"])
    for cand in (original, duplicate):
        moved = np.asarray(cand["coordinates"], dtype=float)
        direction = np.asarray(cand["diagnostics"]["transforms"][0]["direction"], dtype=float)
        # Mobile fragment is N (index 2) bonded to O (index 3), so outward vector at N is (N - O) / |N - O|.
        vec = moved[2] - moved[3]
        outward_after = vec / np.linalg.norm(vec)
        assert np.allclose(outward_after, -direction, atol=1e-6)


# ---------------------------------------------------------------------------
# 3. Gaussian IRC parser large molecule (>250 atoms) & consistency check
# ---------------------------------------------------------------------------

def test_gaussian_irc_parses_over_250_atoms_without_truncation():
    gaussian_io = _load_module("test_gaussian_io_irc", "packs/chemical/scripts/gaussian/gaussian_io.py")
    atom_count = 270
    lines = [
        " #p HF/STO-3G IRC=(Forward,MaxPoints=1)",
        "                         Standard orientation:",
        " ---------------------------------------------------------------------",
        " Center     Atomic      Atomic             Coordinates (Angstroms)",
        " Number     Number       Type             X           Y           Z",
        " ---------------------------------------------------------------------",
    ]
    for i in range(1, atom_count + 1):
        lines.append(f" {i:6d}          6           0     {float(i):10.6f}    0.000000    0.000000")
    lines += [
        " ---------------------------------------------------------------------",
        " Beginning calculation of the FORWARD path.",
        " SCF Done:  E(RHF) =  -100.123456 A.U. after 5 cycles",
        " Point Number:   1          Path Number:   1",
        " CURRENT STRUCTURE",
        " ---------------------------------------------------------------------",
    ]
    for i in range(1, atom_count + 1):
        lines.append(f" {i:6d}          6     {float(i) + 0.1:10.6f}    0.000000    0.000000")
    lines += [
        " NET REACTION COORDINATE UP TO THIS POINT =    0.10000",
        " Calculation of FORWARD path complete.",
    ]
    parsed = gaussian_io.parse_irc_path(lines, route="#p HF/STO-3G IRC=(Forward,MaxPoints=1)")
    assert len(parsed["endpoint_atoms"]) == atom_count
    assert parsed["points"][0]["reaction_coordinate"] == pytest.approx(0.1)


# ---------------------------------------------------------------------------
# 4. Batch scheduler handler (PBS / Torque / Slurm)
# ---------------------------------------------------------------------------

def test_batch_pbs_empty_and_unknown_job_handling(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    batch = _load_module("test_batch_pbs", "packs/batch-schedulers/scripts/batch.py")
    monkeypatch.setattr(batch, "command", lambda *a, **k: SimpleNamespace(returncode=0, stdout="{}", stderr=""))
    assert batch.pbs_records("pbs") == []
    monkeypatch.setattr(batch, "command", lambda *a, **k: SimpleNamespace(returncode=0, stdout="", stderr=""))
    assert batch.pbs_records("torque") == []
    monkeypatch.setattr(
        batch,
        "command",
        lambda *a, **k: SimpleNamespace(returncode=153, stdout="", stderr="qstat: Unknown Job Id 999.host"),
    )
    assert batch.pbs_records("pbs", "999.host") == []


def test_batch_slurm_uses_me_omits_starttime_on_status_and_persists_recovery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    batch = _load_module("test_batch_slurm", "packs/batch-schedulers/scripts/batch.py")
    calls: list[tuple[str, tuple]] = []
    req_id = "coragent-" + "a" * 64

    def fake_cmd(name, *args, cwd=None):
        calls.append((name, args))
        if name == "squeue":
            return SimpleNamespace(returncode=0, stdout=f"\n42|{req_id}|RUNNING|None\n\n", stderr="")
        if name == "sacct":
            return SimpleNamespace(returncode=0, stdout=f"\n42|{req_id}|COMPLETED|0:0\n", stderr="")
        raise AssertionError(name)

    monkeypatch.setattr(batch, "command", fake_cmd)
    job_dir = tmp_path / "job_1"
    (job_dir / ".coragent").mkdir(parents=True)
    journal_path = job_dir / ".coragent/batch-submission.json"
    journal_path.write_text(json.dumps({"request_id": req_id, "scheduler": "slurm", "created_at": "2026-10-01T12:00:00"}))

    resp = batch.handle("slurm", {
        "schema_version": batch.PROTOCOL,
        "action": "recover",
        "request_id": req_id,
        "cwd": str(job_dir),
    })
    assert resp == {"found": True, "scheduler_id": "42"}
    assert json.loads(journal_path.read_text())["scheduler_id"] == "42"
    squeue_calls = [args for name, args in calls if name == "squeue"]
    assert any("--me" in args for args in squeue_calls)
    sacct_calls = [args for name, args in calls if name == "sacct"]
    assert any("--starttime" in args and "2026-10-01T11:00:00" in args for args in sacct_calls)

    calls.clear()
    # Now simulate squeue empty and sacct lookup by identity: --starttime must be omitted.
    def fake_status_cmd(name, *args, cwd=None):
        calls.append((name, args))
        if name == "squeue":
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return SimpleNamespace(returncode=0, stdout=f"42|{req_id}|COMPLETED|0:0\n", stderr="")

    monkeypatch.setattr(batch, "command", fake_status_cmd)
    status_resp = batch.handle("slurm", {
        "schema_version": batch.PROTOCOL,
        "action": "status",
        "request_id": req_id,
        "scheduler_id": "42",
        "cwd": str(job_dir),
    })
    assert status_resp["state"] == "succeeded"
    sacct_status_calls = [args for name, args in calls if name == "sacct"]
    assert sacct_status_calls and all("--starttime" not in args for args in sacct_status_calls)


# ---------------------------------------------------------------------------
# 5. Backend security & runtime fixes
# ---------------------------------------------------------------------------

def test_local_transport_pull_blocks_cross_job_symlink_and_dir_for_file(tmp_path: Path):
    from research_agent.jobs.transport import LocalTransport

    work_root = tmp_path / "work"
    job_a = work_root / "job_1-aaa"
    job_b = work_root / "job_2-bbb"
    (job_a / "logs").mkdir(parents=True)
    (job_a / "logs/stdout.log").write_text("secret-from-job-a")
    job_b.mkdir(parents=True)
    (job_b / "logs").symlink_to(job_a / "logs")
    (job_b / "dir_as_file").mkdir()
    transport = LocalTransport({"work_root": str(work_root)})
    dest = tmp_path / "dest"

    with pytest.raises(ValueError, match="symlink|escapes"):
        transport.pull(str(job_b / "logs/stdout.log"), dest / "stdout.log", root_dir=str(job_b))
    with pytest.raises(ValueError, match="regular file"):
        transport.pull(str(job_b / "dir_as_file"), dest / "dir_as_file", recursive=False, root_dir=str(job_b))


def test_ssh_transport_pull_drops_archive_flag_and_checks_remote_symlinks(tmp_path: Path):
    from research_agent.jobs.transport import SSHTransport

    captured: list[list[str]] = []

    def fake_capture(argv, *, timeout=60):
        captured.append(list(argv))
        if argv[0] == "ssh":
            return SimpleNamespace(returncode=0, stdout="", stderr="", check_returncode=lambda: None)
        return SimpleNamespace(returncode=0, stdout="", stderr="", check_returncode=lambda: None)

    transport = SSHTransport({"ssh_host": "compute"}, capture=fake_capture)
    assert transport.pull("/remote/job_1/out.dat", tmp_path / "out.dat", recursive=False, root_dir="/remote/job_1") is True
    rsync_cmd = next(cmd for cmd in captured if cmd[0] == "rsync")
    assert "-a" not in rsync_cmd
    assert "-r" not in rsync_cmd
    assert "-t" in rsync_cmd


def test_staged_wrapper_leaves_cuda_visible_devices_unset_when_absent(tmp_path: Path):
    from research_agent.jobs.models import JobSpec
    from research_agent.jobs.staged import StagedJobPlatform

    class _ConcreteStaged(StagedJobPlatform):
        def probe(self, spec): return {}
        def start(self, spec): raise NotImplementedError
        def status(self, receipt): raise NotImplementedError
        def cancel(self, receipt): raise NotImplementedError

    platform = _ConcreteStaged({"transport": "local", "work_root": str(tmp_path / "work")})
    cwd = tmp_path / "job_1"
    cwd.mkdir()
    spec = JobSpec(job_id="job_1", command=[sys.executable, "-c", "import os; print('CUDA_VISIBLE_DEVICES' in os.environ)"], cwd=cwd)
    wrapper, _, _ = platform._wrapper(spec, str(cwd), inherit_environment=("CUDA_VISIBLE_DEVICES",))
    script_path = tmp_path / "run.sh"
    script_path.write_text(wrapper)
    script_path.chmod(0o700)
    (cwd / "logs").mkdir()
    (cwd / ".coragent").mkdir()
    clean_env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(tmp_path)}
    subprocess.run([str(script_path)], env=clean_env, check=True)
    assert (cwd / "logs/stdout.log").read_text().strip() == "False"

    # When CUDA_VISIBLE_DEVICES IS set, it must still be forwarded.
    spec2 = JobSpec(job_id="job_1", command=[sys.executable, "-c", "import os; print(os.environ.get('CUDA_VISIBLE_DEVICES'))"], cwd=cwd)
    wrapper2, _, _ = platform._wrapper(spec2, str(cwd), inherit_environment=("CUDA_VISIBLE_DEVICES",))
    script_path.write_text(wrapper2)
    subprocess.run([str(script_path)], env={**clean_env, "CUDA_VISIBLE_DEVICES": "0,2"}, check=True)
    assert (cwd / "logs/stdout.log").read_text().strip() == "0,2"


def test_execution_spec_rejects_reserved_control_input_destinations(tmp_path: Path):
    from research_agent.application.execution import _spec

    root = tmp_path / "ws"
    root.mkdir()
    fake = root / "fake.json"
    fake.write_text('{"state": "succeeded"}')
    for reserved in ("status.json", "receipt.json", "spec.json", ".coragent/run.sh", "logs/stdout.log"):
        with pytest.raises(ValueError, match="reserved Job control"):
            _spec(root, {
                "job_id": "job_1",
                "command": ["true"],
                "inputs": [{"source": str(fake), "destination": reserved}],
            })


def test_symlinked_workspace_root_rejected_in_bridge_execution_and_evidence(tmp_path: Path):
    from research_agent.application import evidence, execution

    real_ws = tmp_path / "real_ws"
    real_ws.mkdir()
    link_ws = tmp_path / "link_ws"
    link_ws.symlink_to(real_ws)

    completed = subprocess.run(
        [sys.executable, "-m", "research_agent.application.bridge_worker"],
        input=json.dumps({"protocol_version": "kernel_bridge_port_2", "id": "1", "method": "transaction_recover", "payload": {"workspace_root": str(link_ws)}}) + "\n",
        text=True,
        capture_output=True,
        check=True,
    )
    bridge_reply = json.loads(completed.stdout.strip())
    assert bridge_reply["ok"] is False
    assert "workspace_root_symlink" in bridge_reply["error"]["message"]
    with pytest.raises(ValueError, match="workspace_root_symlink"):
        execution._root({"workspace_root": str(link_ws)})
    with pytest.raises(ValueError, match="workspace_root_symlink"):
        evidence._root({"workspace_root": str(link_ws)})


def test_not_submitted_job_transitions_execution_record_to_failed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from research_agent.application import execution
    from research_agent.application.job_state import execution as read_execution
    from research_agent.jobs.models import JobReceipt
    from research_agent.research.workspace import admit_research_workspace, initialize_workspace

    root = tmp_path / "ws"
    initialize_workspace(root, "ws-not-submitted", "research")
    admit_research_workspace(root)
    job_cfg = tmp_path / "job.toml"
    job_cfg.write_text(
        '[execution]\nschema_version = 2\ndefault_platform = "local"\n'
        '[execution.platforms.local]\ndefault_scheduler = "main"\n'
        'schedulers.main.executor = "qrun"\nschedulers.main.handler = ["qrun", "handler"]\ntransport = "local"\n'
        f'storage.work_root = "{tmp_path / "work"}"\n'
    )
    monkeypatch.setenv("CORAGENT_JOB_CONFIG", str(job_cfg))

    class FakeRuntime:
        default = "local/main"
        platforms = {"local/main": SimpleNamespace(config={"transport": "local", "work_root": str(tmp_path / "work")})}

        def job_start(self, spec, platform=None):
            return JobReceipt(
                job_id=spec.job_id,
                platform=platform or "local/main",
                cwd=str(spec.cwd),
                command=list(spec.command),
                submitted_at="2026-10-01T00:00:00+00:00",
                workspace_id=spec.workspace_id,
                metadata={
                    "submission_error": {
                        "code": "submission_preparation_failed",
                        "message": "simulated prep failure",
                        "action_outcome": "not_submitted",
                        "retryable": False,
                    }
                },
            )

    monkeypatch.setattr(execution, "_job_manager", lambda _root: FakeRuntime())
    result = execution.dispatch("start", {
        "workspace_root": str(root),
        "request_id": "req-not-submitted-1",
        "command": ["true"],
    })
    assert result["state"] == "failed"
    record = read_execution(root, result["job_id"])
    assert record["state"] == "failed"


def test_root_chown_helpers_reject_symlinks_and_drop_privileges(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from coragent_packaging.installer import install_link_relay, install_wizard
    import pwd

    # install_link_relay.create_enrollment rejects symlinked relay.db
    state = tmp_path / "relay-state"
    state.mkdir()
    (state / "relay.db").symlink_to(tmp_path / "target")
    with pytest.raises(ValueError, match="symbolic link"):
        install_link_relay.create_enrollment(tmp_path, state, None)

    # install_wizard.align_service_ownership rejects symlinked config dir
    install_root = tmp_path / "install"
    install_root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (install_root / "config").symlink_to(outside)
    user = pwd.getpwuid(os.getuid()).pw_name
    args = SimpleNamespace(
        service_scope="system",
        service_user=user,
        install_root=str(install_root),
        workspace_root=str(tmp_path / "ws"),
    )
    with pytest.raises(ValueError, match="symlink|symbolic link"):
        install_wizard.align_service_ownership(args)


# ---------------------------------------------------------------------------
# 6. Packaging, installer, uninstaller and ignore hygiene
# ---------------------------------------------------------------------------

def test_system_service_unit_omits_bogus_run_user_readwritepath(tmp_path: Path):
    from coragent_packaging.installer import install_wizard
    import pwd

    user = pwd.getpwuid(os.getuid()).pw_name
    args = SimpleNamespace(
        install_root=str(tmp_path / "install"),
        workspace_root=str(tmp_path / "ws"),
        service_scope="system",
        service_user=user,
        service_group=None,
        email_enabled=False,
        email_config_file=None,
    )
    unit = install_wizard.app_server_unit(args)
    assert 'ReadWritePaths="/run/coragent"' in unit
    assert f'/run/user/{os.getuid()}/coragent' not in unit


def test_offline_conda_lock_writes_outside_readonly_release_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from coragent_packaging.installer._runtime_install import _offline_conda_lock

    release_dir = tmp_path / "release"
    release_dir.mkdir()
    lock = release_dir / "environment.lock.txt"
    lock.write_text("@EXPLICIT\nhttps://conda.anaconda.org/conda-forge/linux-64/pkg-1.0-0.conda#abc\n")
    cache_dir = tmp_path / "pkgs"
    cache_dir.mkdir()
    (cache_dir / "pkg-1.0-0.conda").write_bytes(b"archive")
    work_dir = tmp_path / "writable"
    work_dir.mkdir()

    monkeypatch.setenv("CONDA_PKGS_DIRS", str(cache_dir))
    release_dir.chmod(0o500)
    try:
        rewritten = _offline_conda_lock(lock, work_dir=work_dir)
        assert rewritten is not None
        assert rewritten.parent == work_dir
        assert "file://" in rewritten.read_text()
        rewritten.unlink()
    finally:
        release_dir.chmod(0o700)


def test_uninstall_keep_link_relay_preserves_unit_and_blocks_remove_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from coragent_packaging.installer import uninstall

    fake_home = tmp_path / "home"
    unit_dir = fake_home / ".config/systemd/user"
    unit_dir.mkdir(parents=True)
    root = tmp_path / "install"
    (root / "runtimes/link-relay/current/apps/relay").mkdir(parents=True)
    relay_unit = unit_dir / "coragent-relay.service"
    relay_unit.write_text(f"[Service]\nWorkingDirectory={root / 'runtimes/link-relay/current/apps/relay'}\n")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    args = SimpleNamespace(
        service_scope="user",
        keep_link_relay=True,
        purge_relay_state=False,
        purge_all=False,
        purge_workspaces=True,
        purge_config=True,
        purge_runtime=True,
        remove_root=True,
        non_interactive=True,
        yes=True,
    )
    removed = uninstall.remove_service_units(args, root)
    assert str(relay_unit) not in removed
    assert relay_unit.exists()
    with pytest.raises(ValueError, match="--keep-link-relay cannot be combined with --remove-root"):
        uninstall.choose_options(args, root)


def test_uninstall_link_relay_validates_state_dir_before_purge(tmp_path: Path):
    from coragent_packaging.installer.uninstall_link_relay import validate_state_dir

    with pytest.raises(ValueError, match="broad state directory"):
        validate_state_dir(Path("/var/lib"))
    dirty_state = tmp_path / "docs"
    dirty_state.mkdir()
    (dirty_state / "important.txt").write_text("keep")
    with pytest.raises(ValueError, match="unmanaged entries"):
        validate_state_dir(dirty_state)
    clean_state = tmp_path / "relay-state"
    clean_state.mkdir()
    (clean_state / "relay.db").write_bytes(b"sqlite")
    validate_state_dir(clean_state)


def test_dockerignore_and_npmignore_exclude_private_configs_and_drafts():
    dockerignore = (ROOT / ".dockerignore").read_text()
    for required in ("/config/config.toml", "/config/credentials.json", ".pi/remote.toml", ".git/"):
        assert required in dockerignore
    npmignore = (ROOT / ".npmignore").read_text()
    for required in ("/docs/CORHUB_CLIENT_PLAN.zh-CN.md", "/assets/figures/"):
        assert required in npmignore
