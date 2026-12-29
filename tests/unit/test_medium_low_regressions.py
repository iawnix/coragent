"""Regression tests for Medium and Low audit fixes across backend, web, packaging and skills."""
from __future__ import annotations

import importlib.util
import json
import os
import socket
import sys
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _load_module(name: str, relative: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / relative)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


# ---------------------------------------------------------------------------
# Backend fixes
# ---------------------------------------------------------------------------

def test_toml_text_handles_non_bmp_unicode_and_inline_none():
    from research_agent.configuration.configuration import toml_text

    doc = {
        "schema_version": 1,
        "display": "Reaction 🚀 𠀀",
        "items": [{"name": "ok", "optional": None}],
    }
    encoded = toml_text(doc)
    parsed = tomllib.loads(encoded)
    assert parsed["display"] == "Reaction 🚀 𠀀"
    assert parsed["items"] == [{"name": "ok"}]


def test_artifact_read_preserves_media_type_and_detects_tampering(tmp_path: Path):
    from research_agent.application import evidence
    from research_agent.research.workspace import admit_research_workspace, initialize_workspace

    ws = tmp_path / "ws"
    initialize_workspace(ws, "ws-art-mt", "research")
    admit_research_workspace(ws)
    created = evidence.dispatch("create", {
        "workspace_root": str(ws),
        "name": "notes.md",
        "content": "# hello\n",
        "media_type": "text/markdown",
    })
    read_back = evidence.dispatch("read", {"workspace_root": str(ws), "artifact_id": created["artifact_id"]})
    assert read_back["media_type"] == "text/markdown"
    assert read_back["content"] == "# hello\n"

    # Tamper payload on disk -> artifact_read must fail integrity verification.
    payload_path = ws / "artifacts" / created["artifact_id"] / "payload"
    payload_path.write_bytes(b"tampered")
    with pytest.raises(ValueError, match="artifact_integrity_mismatch"):
        evidence.dispatch("read", {"workspace_root": str(ws), "artifact_id": created["artifact_id"]})


def test_job_probe_with_command_does_not_mutate_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from research_agent.application import execution
    from research_agent.research.workspace import admit_research_workspace, initialize_workspace

    ws = tmp_path / "ws"
    initialize_workspace(ws, "ws-probe", "research")
    admit_research_workspace(ws)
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
        platforms = {"local/main": object()}

        def job_probe(self, spec, platform=None):
            return {"platform": platform, "available": True, "cwd_exists": spec.cwd.is_dir()}

    from research_agent.jobs.config_contract import load_job_config
    monkeypatch.setattr(execution, "_load_execution_runtime", lambda: (load_job_config(job_cfg), FakeRuntime()))
    result = execution.dispatch("probe", {
        "workspace_root": str(ws),
        "job_id": "job_1",
        "command": ["true"],
    })
    assert result["available"] is True
    assert not (ws / "runs/jobs/job_1").exists()


def test_empty_xdg_runtime_dir_falls_back_to_absolute_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from research_agent.bootstrap.layout import paths

    monkeypatch.setenv("XDG_RUNTIME_DIR", "")
    guards = paths(tmp_path / "install").guards
    assert guards.is_absolute()
    assert str(guards).startswith(f"/run/user/{os.getuid()}/coragent/")


def test_type_guards_in_config_contract_and_execution_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from research_agent.application.execution_environment import check_binding
    from research_agent.jobs.config_contract import resolve_target

    settings = {
        "execution": {
            "default_platform": "local",
            "platforms": {"local": {"default_scheduler": "main", "schedulers": {"main": {'handler': ['qrun', 'handler'], "executor": "qrun"}}}},
        }
    }
    with pytest.raises(ValueError, match="execution_platform_unavailable"):
        resolve_target(settings, {"platform": None})

    from research_agent.application import execution_environment

    monkeypatch.setattr(
        execution_environment,
        "check_configuration",
        lambda _params: (None, {"environment": "local/main", "backend": "gaussian", "runtime": "python", "python": {}}),
    )
    with pytest.raises(ValueError, match="executor_binding_invalid"):
        check_binding({
            "command": ["python3"],
            "metadata": {
                "execution_argv": ["run.py"],
                "executor": "not-a-dict",
            },
        }, probe=False)


# ---------------------------------------------------------------------------
# Web, CLI & Packaging fixes
# ---------------------------------------------------------------------------

def test_coragent_web_host_header_and_token_validation(tmp_path: Path):
    sys.path.insert(0, str(ROOT / "apps/web"))
    try:
        from coragent_web import cli, server

        assert server._host_allowed_for_loopback("127.0.0.1:8766", "127.0.0.1") is True
        assert server._host_allowed_for_loopback("localhost:8766", "127.0.0.1") is True
        assert server._host_allowed_for_loopback("[::1]:8766", "::1") is True
        assert server._host_allowed_for_loopback("evil.example:8766", "127.0.0.1") is False

        with pytest.raises(SystemExit):
            cli.main([
                "--provider", "/bin/true",
                "serve", "--state-dir", str(tmp_path),
                "--host", "0.0.0.0", "--allow-remote",
                "--auth-token", "   ",
            ])
    finally:
        sys.path.remove(str(ROOT / "apps/web"))


def test_coragent_web_ipv6_server_selects_af_inet6(tmp_path: Path, monkeypatch):
    sys.path.insert(0, str(ROOT / "apps/web"))
    try:
        from coragent_web.provider import ProviderClient
        from coragent_web import server as web_server

        provider = ProviderClient("/bin/true", tmp_path)
        assert web_server._IPv6ThreadingHTTPServer.address_family == socket.AF_INET6
        assert web_server._IPv6ThreadingHTTPServer.daemon_threads is True
        try:
            srv = web_server.create_server("::1", 0, tmp_path, provider=provider)
        except OSError:
            chosen = {}
            class _FakeV6:
                address_family = socket.AF_INET6
                def __init__(self, addr, handler):
                    chosen["addr"] = addr
                    chosen["handler"] = handler
            monkeypatch.setattr(web_server, "_IPv6ThreadingHTTPServer", _FakeV6)
            srv = web_server.create_server("::1", 0, tmp_path, provider=provider)
            assert srv.address_family == socket.AF_INET6
            assert chosen["addr"] == ("::1", 0)
        else:
            try:
                assert srv.address_family == socket.AF_INET6
                assert srv.daemon_threads is True
            finally:
                srv.server_close()
    finally:
        sys.path.remove(str(ROOT / "apps/web"))


def test_research_web_bridge_sanitize_handles_corrupt_state_dir(tmp_path: Path):
    import subprocess

    link_state = tmp_path / "symlink-state"
    real_state = tmp_path / "real-state"
    real_state.mkdir()
    link_state.symlink_to(real_state)
    completed = subprocess.run(
        [sys.executable, str(ROOT / "apps/cli/research_web_bridge.py"), "--state-dir", str(link_state), "--workspace-root", str(tmp_path / "ws")],
        input=json.dumps({"schema_version": "research-memory-provider-request/1", "request_id": "req-1", "operation": "catalog"}) + "\n",
        env={**os.environ, "CORAGENT_PYTHON": sys.executable},
        text=True,
        capture_output=True,
        check=True,
    )
    reply = json.loads(completed.stdout.strip())
    assert reply["ok"] is False
    assert "Traceback" not in completed.stderr


def test_link_relay_discovery_has_no_hardcoded_developer_paths():
    from coragent_packaging.installer.link_relay_discovery import DEFAULT_RELAY_ROOTS

    assert len(DEFAULT_RELAY_ROOTS) == 2
    assert DEFAULT_RELAY_ROOTS[0] == Path("/opt/coragent-relay")
    assert DEFAULT_RELAY_ROOTS[1].parts[-3:] == (".local", "share", "coragent-relay")
    source = (ROOT / "packaging/coragent_packaging/installer/link_relay_discovery.py").read_text()
    assert "/home/iaw/" not in source
    assert "/home/soft/" not in source


def test_uninstall_link_relay_unquote_systemd_handles_unquoted_escapes():
    from coragent_packaging.installer.uninstall_link_relay import _unquote_systemd

    assert _unquote_systemd(r"/opt/my\x20relay/100%%/apps/relay") == "/opt/my relay/100%/apps/relay"
    assert _unquote_systemd(r'"/opt/my relay/100%%/apps/relay"') == "/opt/my relay/100%/apps/relay"


def test_uninstall_honors_xdg_config_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from coragent_packaging.installer import uninstall

    custom_xdg = tmp_path / "xdg-cfg"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(custom_xdg))
    assert uninstall._user_systemd_dir() == custom_xdg / "systemd/user"


# ---------------------------------------------------------------------------
# Skills fixes
# ---------------------------------------------------------------------------

def test_gaussian_relaxed_scan_distinguishes_scan_points_from_opt_cycles(tmp_path: Path):
    gaussian_io = _load_module("test_gaussian_io_scan", "packs/chemical/scripts/gaussian/gaussian_io.py")
    log = tmp_path / "relaxed_scan.log"
    lines = ["#p HF/STO-3G Opt=ModRedundant\n ----\n"]
    # 3 scan points, 2 optimization cycles each, MaxCycles = 50
    for pt in range(1, 4):
        for cyc in range(1, 3):
            lines.append(f" Step number {cyc} out of a maximum of 50 on scan point {pt} out of 3\n")
            lines.append(f" SCF Done:  E(RHF) =  {-75.0 - pt * 0.1 - cyc * 0.01:.6f} A.U. after 5 cycles\n")
    lines.append(" Normal termination of Gaussian\n")
    log.write_text("".join(lines))
    parsed = gaussian_io.parse_scan_log(log)
    assert parsed["summary"]["scan_complete"] is True
    assert len(parsed["profile"]["points"]) == 3
    assert [p["point_number"] for p in parsed["profile"]["points"]] == [1, 2, 3]
    assert parsed["profile"]["points"][0]["energy_hartree"] == pytest.approx(-75.12)


def test_gaussian_bidirectional_irc_parses_both_paths():
    gaussian_io = _load_module("test_gaussian_io_bi_irc", "packs/chemical/scripts/gaussian/gaussian_io.py")
    lines = [
        " #p HF/STO-3G IRC=(CalcFC,MaxPoints=2)",
        " Beginning calculation of the FORWARD path.",
        " SCF Done:  E(RHF) =  -75.1 A.U. after 5 cycles",
        " Point Number:   1          Path Number:   1",
        " CURRENT STRUCTURE",
        " 1 6 0.0 0.0 0.0",
        " NET REACTION COORDINATE UP TO THIS POINT = 0.10",
        " SCF Done:  E(RHF) =  -75.2 A.U. after 5 cycles",
        " Point Number:   2          Path Number:   1",
        " CURRENT STRUCTURE",
        " 1 6 0.1 0.0 0.0",
        " NET REACTION COORDINATE UP TO THIS POINT = 0.20",
        " Beginning calculation of the REVERSE path.",
        " SCF Done:  E(RHF) =  -75.15 A.U. after 5 cycles",
        " Point Number:   1          Path Number:   2",
        " CURRENT STRUCTURE",
        " 1 6 -0.1 0.0 0.0",
        " NET REACTION COORDINATE UP TO THIS POINT = 0.10",
    ]
    parsed = gaussian_io.parse_irc_path(lines, route="#p HF/STO-3G IRC=(CalcFC,MaxPoints=2)")
    assert parsed["point_count"] == 3
    assert parsed["direction"] == "both"
    assert parsed["path_directions"] == {"1": "forward", "2": "reverse"}


def test_gaussian_relaxed_scan_real_ordering_and_hpmodes_and_cis_solvent(tmp_path: Path, monkeypatch):
    # parse_log lazily imports its sibling gaussian_cclib.
    monkeypatch.syspath_prepend(str(ROOT / "packs/chemical/scripts/gaussian"))
    gaussian_io = _load_module("test_gaussian_io_extra", "packs/chemical/scripts/gaussian/gaussian_io.py")
    # Real Gaussian relaxed scan prints SCF Done BEFORE Step number ... on scan point p.
    scan_log = tmp_path / "real_scan.log"
    scan_log.write_text(
        "#p HF/STO-3G Opt=ModRedundant\n ----\n"
        " SCF Done:  E(RHF) =  -75.11 A.U. after 5 cycles\n"
        " Step number 1 out of a maximum of 50 on scan point 1 out of 2\n"
        " SCF Done:  E(RHF) =  -75.12 A.U. after 5 cycles\n"
        " Step number 2 out of a maximum of 50 on scan point 1 out of 2\n"
        " SCF Done:  E(RHF) =  -75.20 A.U. after 5 cycles\n"
        " Step number 1 out of a maximum of 50 on scan point 2 out of 2\n"
        " Normal termination of Gaussian\n"
    )
    parsed_scan = gaussian_io.parse_scan_log(scan_log)
    assert [p["energy_hartree"] for p in parsed_scan["profile"]["points"]] == pytest.approx([-75.12, -75.20])

    # Freq=HPModes uses "Frequencies ---" and cis-Decalin solvent must not trigger CIS excited-state rejection.
    freq_log = tmp_path / "hpmodes.log"
    freq_log.write_text(
        " #p wB97X/6-31G(d) Opt Freq=HPModes SCRF=(SMD,Solvent=cis-Decalin)\n"
        " ----------------\n"
        " SCF Done:  E(RwB97X) =  -100.5 A.U. after 10 cycles\n"
        " Maximum Force            0.000001     0.000450     YES\n"
        " RMS     Force            0.000001     0.000300     YES\n"
        " Maximum Displacement     0.000001     0.001800     YES\n"
        " RMS     Displacement     0.000001     0.001200     YES\n"
        " Stationary point found.\n"
        " Harmonic frequencies (cm**-1), IR intensities (KM/Mole), Raman scattering\n"
        " Frequencies ---    -350.1234               120.4567               500.0000\n"
        " Step number 1 out of a maximum of 2\n"
        " Normal termination of Gaussian\n"
    )
    parsed_freq = gaussian_io.parse_log(freq_log)
    assert parsed_freq["frequencies"] == pytest.approx([-350.1234, 120.4567, 500.0])
    assert parsed_freq["summary"]["optimization_completed"] is True
    assert parsed_freq["summary"]["energy_evidence"]["status"] == "supported"


def test_xtb_vibrational_spectrum_omits_translational_rotational_zero_modes(tmp_path: Path):
    xtb_parser = _load_module("test_xtb_parser_vib", "packs/chemical/scripts/xtb/parser.py")
    vib = tmp_path / "vibspectrum"
    vib.write_text(
        "$vibrational spectrum\n"
        "     1                 0.00           0.00000    NO    NO\n"
        "     2                 0.00           0.00000    NO    NO\n"
        "     3                 0.00           0.00000    NO    NO\n"
        "     4                 0.00           0.00000    NO    NO\n"
        "     5                 0.00           0.00000    NO    NO\n"
        "     6                 0.00           0.00000    NO    NO\n"
        "     7     a         350.12          12.34567   YES    NO\n"
        "     8     a        1620.45          45.00000   YES    NO\n"
    )
    freqs = xtb_parser.parse_vibrational_spectrum(vib)
    assert freqs == [350.12, 1620.45]


def test_email_rejects_crlf_in_subject_and_attachment_path(tmp_path: Path):
    sys.path.insert(0, str(ROOT / "packs/email/scripts"))
    try:
        from notify_lib.artifacts import workspace_path
        from notify_lib.delivery import _validate_message

        with pytest.raises(ValueError, match="line breaks"):
            workspace_path(tmp_path, "reports/a\r\nb.txt", must_exist=False)
        with pytest.raises(ValueError, match="line breaks"):
            _validate_message({
                "schema_version": "ts-email-message/1",
                "message_id": "msg-1",
                "subject": "hello\r\nBcc: evil@example.com",
                "body": "ok",
            })
    finally:
        sys.path.remove(str(ROOT / "packs/email/scripts"))


def test_cf22d_rejects_zero_temperature_and_batch_rejects_zero_timeout():
    cf22d_settings = _load_module("test_cf22d_settings", "packs/chemical/scripts/cf22d/settings.py")
    with pytest.raises(ValueError, match="temperature"):
        cf22d_settings.normalize_pyscf_settings({"temperature": "0.0"}, "thermo")

    batch = _load_module("test_batch_timeout", "packs/batch-schedulers/scripts/batch.py")
    base_req = {"request_id": "coragent-" + "a" * 64, "job_id": "job_1", "cwd": "/tmp", "script": "run.sh"}
    with pytest.raises(ValueError, match="positive"):
        batch.submit_arguments("slurm", {**base_req, "timeout_seconds": 0})
    with pytest.raises(ValueError, match="positive"):
        batch.submit_arguments("slurm", {**base_req, "resources": {"walltime": "00:00:00"}})


def test_runner_gc_removes_readonly_release_dirs_and_orphaned_evidence(tmp_path: Path):
    from tools.test import runner

    root = tmp_path / "env"
    for name in ("runs", "t", "s", "deps", "builds", "evidence", "registry"):
        (root / name).mkdir(parents=True)
    old_time = 1_000_000_000
    run_dir = root / "runs/old-run"
    ro_dir = run_dir / "install/release"
    ro_dir.mkdir(parents=True)
    (ro_dir / "file.txt").write_text("readonly")
    (run_dir / "run.json").write_text(json.dumps({"status": "passed"}))
    ro_dir.chmod(0o500)
    os.utime(run_dir, (old_time, old_time))

    orphan_ev = root / "evidence/old-run"
    orphan_ev.mkdir()
    (orphan_ev / "result.json").write_text("{}")
    os.utime(orphan_ev, (old_time, old_time))

    try:
        assert runner.gc(root, apply=True) == 0
        assert not run_dir.exists()
        assert not orphan_ev.exists()
    finally:
        if ro_dir.exists():
            ro_dir.chmod(0o700)


def test_runner_gc_handles_0000_dir_and_dangling_symlink(tmp_path: Path):
    from tools.test import runner

    root = tmp_path / "env"
    for name in ("runs", "t", "s", "deps", "builds", "evidence", "registry"):
        (root / name).mkdir(parents=True)
    old_time = 1_000_000_000
    run_dir = root / "runs/locked-run"
    run_dir.mkdir(parents=True)
    (run_dir / "file.txt").write_text("locked")
    os.utime(run_dir, (old_time, old_time))
    run_dir.chmod(0o000)

    dangling = root / "evidence/dangling-ev"
    dangling.symlink_to(tmp_path / "does-not-exist")
    os.utime(dangling, (old_time, old_time), follow_symlinks=False)
    try:
        assert runner.gc(root, apply=True) == 0
        assert not run_dir.exists()
        assert not dangling.is_symlink()
    finally:
        if run_dir.exists():
            run_dir.chmod(0o700)


def test_pi_prepare_rebuilds_when_patch_applied_inplace_and_verifies_without_parent_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from coragent_packaging.pi import prepare

    dest = tmp_path / "pi-runtime/deadbeef"
    (dest / "packages/durable/src").mkdir(parents=True)
    (dest / "packages/durable/src/index.ts").write_text("export {};\n")
    (dest / "node_modules").mkdir()
    force_calls: list[bool] = []
    monkeypatch.setattr(prepare, "apply_patch", lambda _source: True)
    monkeypatch.setattr(prepare, "verify", lambda _source: "deadbeef")
    monkeypatch.setattr(prepare, "hydrate_model_data", lambda _source: None)
    monkeypatch.setattr(prepare, "prepare_build", lambda _source, *, force=False: force_calls.append(force))
    prepare._install_locked(dest, "deadbeef")
    assert force_calls == [True]

    source = (ROOT / "packaging/coragent_packaging/pi/prepare.py").read_text()
    assert 'tempfile.TemporaryDirectory(prefix=".pi-verify-")' in source


def test_launcher_client_command_passes_log_diagnostic_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from research_agent.bootstrap import launcher

    install_root = tmp_path / "install"
    pkg_root = tmp_path / "pkg"
    ws_root = tmp_path / "workspaces"
    (ws_root / "demo").mkdir(parents=True)
    installation = launcher.Installation(
        root=install_root,
        package_root=pkg_root,
        workspaces_root=ws_root,
        process_cache_root=tmp_path / "cache",
        runtime_home=install_root / "runtime",
        runtime_manifest=install_root / "runtime/manifest.json",
        env_root=install_root / "env",
    )
    request = launcher.parse_launch_request(["--workspace", "demo"])
    monkeypatch.setattr(launcher, "_node_binary", lambda: "/usr/bin/node")
    cmd = launcher.build_host_client_command(installation, request, socket_path=tmp_path / "host.sock")
    idx = cmd.index("--diagnostic-file")
    assert Path(cmd[idx + 1]) == launcher.app_paths(install_root).log / "worker-diagnostics.log"


def test_qrun_configure_validation_raises_structured_request_error(tmp_path: Path):
    from contextlib import closing
    from tests.support.qrun_module import qrun

    root = tmp_path / "pool"
    qrun.initialize(root, 2, 1024, [str(tmp_path / "work")])
    with closing(qrun.Queue(root)) as queue:
        with pytest.raises(qrun.RequestError) as exc_info:
            queue.handle({"schema_version": qrun.PROTOCOL, "action": "configure", "cpus": 0})
        assert queue.config["cpus"] == 2
    assert exc_info.value.code == "invalid_arguments"
    assert exc_info.value.outcome == "not_submitted"


def test_configuration_redacts_tri_node_token(tmp_path: Path):
    from coragent_packaging.installer._configuration import commit_sections

    root = tmp_path / "install"
    layout = commit_sections(root, execution={
        "schema_version": 2,
        "default_platform": "cluster",
        "platforms": {
            "cluster": {
                "transport": "local",
                "default_scheduler": "main",
                "storage": {"work_root": str(tmp_path / "work")},
                "schedulers": {
                    "main": {
                        "executor": "tri",
                        "handler": ["/usr/bin/python3", "/opt/tri.py"],
                        "handler_environment": {"TRI_NODE_TOKEN": "fake-node-token-secret"},
                    }
                },
            }
        },
    })
    saved = layout.configuration.read()["execution"]["platforms"]["cluster"]["schedulers"]["main"]["handler_environment"]
    assert saved["TRI_NODE_TOKEN"].startswith("credential:")
    assert layout.configuration.resolve_credentials(saved)["TRI_NODE_TOKEN"] == "fake-node-token-secret"


def test_coragent_web_http_endpoints_auth_host_and_error_status(tmp_path: Path):
    import http.client
    import threading

    sys.path.insert(0, str(ROOT / "apps/web"))
    try:
        from coragent_web.provider import ProviderClient, ProviderClientError
        from coragent_web.server import create_server

        class FakeProvider:
            def __init__(self):
                self.calls = []

            def request(self, operation, *, workspace_id=None, route=None, query=None):
                self.calls.append((operation, workspace_id, route, query))
                if operation == "catalog":
                    return {"workspaces": [{"workspace_id": "ws-1", "name": "Demo"}]}
                if workspace_id == "retryable":
                    raise ProviderClientError("provider timeout", retryable=True)
                if workspace_id == "bad":
                    raise ProviderClientError("invalid route", retryable=False)
                return {"snapshot": {"nodes": [], "tasks": [], "running_jobs": [], "uncollected_jobs": [], "bounds": {"omitted": {"nodes": 0}}}}

        # Test real HTTP server with auth_token=None (loopback Host check)
        provider = FakeProvider()
        srv = create_server("127.0.0.1", 0, tmp_path, provider=provider, auth_token=None)
        port = srv.server_address[1]
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("GET", "/", headers={"Host": f"127.0.0.1:{port}"})
            resp = conn.getresponse()
            assert resp.status == 200
            resp.read()

            conn.request("GET", "/api/health", headers={"Host": f"127.0.0.1:{port}"})
            resp = conn.getresponse()
            assert resp.status == 200
            assert json.loads(resp.read())["ok"] is True

            conn.request("GET", "/api/workspaces", headers={"Host": "evil.example:8080"})
            resp = conn.getresponse()
            assert resp.status == 403
            resp.read()

            conn.request("GET", "/api/workspaces", headers={"Host": f"127.0.0.1:{port}"})
            resp = conn.getresponse()
            assert resp.status == 200
            assert json.loads(resp.read())["workspaces"][0]["workspace_id"] == "ws-1"

            conn.request("GET", "/api/workspace/retryable/snapshot", headers={"Host": f"127.0.0.1:{port}"})
            resp = conn.getresponse()
            assert resp.status == 502
            assert json.loads(resp.read())["retryable"] is True

            conn.request("GET", "/api/workspace/bad/snapshot", headers={"Host": f"127.0.0.1:{port}"})
            resp = conn.getresponse()
            assert resp.status == 400
            resp.read()

            conn.request("GET", "/api/unknown", headers={"Host": f"127.0.0.1:{port}"})
            resp = conn.getresponse()
            assert resp.status == 404
            resp.read()
            conn.close()
        finally:
            srv.shutdown()
            srv.server_close()
            thread.join(timeout=5)

        # Test Bearer auth enforcement
        srv_auth = create_server("127.0.0.1", 0, tmp_path, provider=provider, auth_token="secret-token")
        port_auth = srv_auth.server_address[1]
        thread_auth = threading.Thread(target=srv_auth.serve_forever, daemon=True)
        thread_auth.start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port_auth, timeout=5)
            conn.request("GET", "/api/health")
            resp = conn.getresponse()
            assert resp.status == 200
            resp.read()

            conn.request("GET", "/api/workspaces")
            resp = conn.getresponse()
            assert resp.status == 401
            resp.read()

            conn.request("GET", "/api/workspaces", headers={"Authorization": "Bearer secret-token"})
            resp = conn.getresponse()
            assert resp.status == 200
            resp.read()
            conn.close()
        finally:
            srv_auth.shutdown()
            srv_auth.server_close()
            thread_auth.join(timeout=5)

        # Test ProviderClient error handling
        bad_json = tmp_path / "bad_json.py"
        bad_json.write_text("import sys; sys.stdin.read(); print('not-json')\n", encoding="utf-8")
        client = ProviderClient(bad_json, tmp_path, timeout=5)
        with pytest.raises(ProviderClientError, match="invalid JSON") as exc_info:
            client.request("catalog")
        assert exc_info.value.retryable is True

        wrong_id = tmp_path / "wrong_id.py"
        wrong_id.write_text(
            'import json, sys; sys.stdin.read(); print(json.dumps({"schema_version": "research-memory-provider/1", "request_id": "wrong", "ok": True, "payload": {}}))\n',
            encoding="utf-8",
        )
        with pytest.raises(ProviderClientError, match="identity is invalid"):
            ProviderClient(wrong_id, tmp_path, timeout=5).request("catalog")

        app_js = (ROOT / "apps/web/static/app.js").read_text(encoding="utf-8")
        assert "Object.values(view.bounds.omitted" in app_js
    finally:
        sys.path.remove(str(ROOT / "apps/web"))
