"""Tests for decoupled Qrun CLI, compute CLI, --core-only, and generic Plugin config_sections."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import sys

import pytest

from research_agent.bootstrap.layout import paths as app_paths
from research_agent.foundation.plugins import (
    PLUGIN_DIRS_ENV,
    discover_plugin_config_sections,
    validate_plugin_config_section,
)
from coragent_packaging.installer import (
    _job_install,
    install_compute,
    install_qrun,
    install_wizard,
)

ROOT = Path(__file__).resolve().parents[2]
INSTALLER_CLI = ROOT / "packaging/coragent_packaging/installer/installer.py"


def _make_pack_with_config_section(base: Path) -> Path:
    pack = base / "materials"
    (pack / "guide").mkdir(parents=True)
    (pack / "scripts").mkdir(parents=True)
    (pack / "guide/SKILL.md").write_text(
        "---\nname: materials-guide\ndescription: Synthetic materials pack for testing config sections.\n---\n# Guide\n",
        encoding="utf-8",
    )
    (pack / "scripts/cfg.py").write_text(
        "def parse_materials_cfg(value):\n"
        "    if not isinstance(value, dict) or value.get('endpoint') == 'bad':\n"
        "        raise ValueError('invalid materials endpoint')\n"
        "    return value\n",
        encoding="utf-8",
    )
    manifest = {
        "schema_version": "coragent-plugin/1",
        "id": "materials",
        "name": "Materials Pack",
        "version": "1.0.0",
        "skills": ["."],
        "execution": [],
        "environments": [],
        "config_sections": {
            "materials_db": {
                "validator": "scripts/cfg.py",
                "validator_function": "parse_materials_cfg",
                "generated_filename": "materials-db.toml",
                "env_var": "CORAGENT_MATERIALS_DB_CONFIG",
                "inject_backends": ["dft_prep"],
            }
        },
        "resources": "resources.json",
    }
    (pack / "plugin.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    files = {}
    for path in sorted(pack.rglob("*")):
        if path.is_file():
            rel = path.relative_to(pack).as_posix()
            files[rel] = "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()
    (pack / "resources.json").write_text(
        json.dumps({"schema_version": "coragent-resources/1", "files": files}, indent=2) + "\n",
        encoding="utf-8",
    )
    return pack


def test_generic_pack_config_section_validation_and_dynamic_env_injection(tmp_path: Path, monkeypatch):
    pack = _make_pack_with_config_section(tmp_path / "packs")
    monkeypatch.setenv(PLUGIN_DIRS_ENV, str(pack))

    sections = discover_plugin_config_sections(package_root=ROOT)
    assert ("materials", "materials_db") in sections
    assert sections[("materials", "materials_db")]["env_var"] == "CORAGENT_MATERIALS_DB_CONFIG"
    assert sections[("materials", "materials_db")]["inject_backends"] == ["dft_prep"]

    assert validate_plugin_config_section("materials_db", {"endpoint": "https://db.local"}, plugin_id="materials", package_root=ROOT) == {
        "endpoint": "https://db.local"
    }
    with pytest.raises(ValueError, match="plugin configuration validator failed"):
        validate_plugin_config_section("materials_db", {"endpoint": "bad"}, plugin_id="materials", package_root=ROOT)

    # Generic [plugins.<pack_id>] table in config.toml drives dynamic env injection in _job_install.plan()
    install_root = tmp_path / "inst"
    layout = app_paths(install_root).initialize()
    from coragent_packaging.installer._plugins import install_plugin
    install_plugin(install_root, str(pack))
    layout.configuration.update(plugins={"materials": {"materials_db": {"endpoint": "https://db.local"}}})
    job_toml = tmp_path / "job.toml"
    job_toml.write_text(
        '[execution]\nschema_version = 2\ndefault_platform = "local"\n'
        '[execution.platforms.local]\ndefault_scheduler = "main"\nschedulers.main.executor = "external"\n'
        'schedulers.main.handler = ["/bin/true"]\ntransport = "local"\nstorage.work_root = "/fixture/jobs"\n'
        'submission = {resources = {cpus = 1, memory_mb = 512}}\n'
        '[execution.platforms.local.bindings.dft_prep]\ncommand = "/usr/bin/true"\n',
        encoding="utf-8",
    )
    args = install_wizard.parse_args(
        ["--install-root", str(install_root), "--job-config", str(job_toml), "--plugin", str(pack), "--core-only"],
        use_environment=False,
    )
    plan = _job_install.plan(args, ROOT)
    env = plan["settings"]["targets"]["local/main"]["backends"]["dft_prep"]["environment"]
    assert env["CORAGENT_MATERIALS_DB_CONFIG"].endswith("generated/plugins/materials/materials-db.toml")

    # AppLayout.materialize() generically projects & validates any Plugin's config_sections.
    import tomllib
    layout.materialize(strict=True)
    projected = layout.generated / "plugins" / "materials" / "materials-db.toml"
    assert projected.is_file()
    assert tomllib.loads(projected.read_text(encoding="utf-8")) == {"endpoint": "https://db.local"}
    status_doc = json.loads((layout.generated / "configuration-status.json").read_text(encoding="utf-8"))
    assert status_doc["plugins.materials.materials_db"] == {"state": "configured", "plugin_id": "materials"}

    layout.configuration.update(plugins={"materials": {"materials_db": {"endpoint": "bad"}}})
    layout.materialize(strict=False)
    assert not projected.exists()
    bad_status = json.loads((layout.generated / "configuration-status.json").read_text(encoding="utf-8"))
    assert bad_status["plugins.materials.materials_db"]["state"] == "invalid"
    with pytest.raises(ValueError, match="configuration is invalid"):
        layout.materialize(strict=True)


def test_qrun_cli_export_status_and_standalone_dry_run(tmp_path: Path):
    exported = tmp_path / "bin" / "qrun"
    completed = subprocess.run(
        [sys.executable, "-B", str(INSTALLER_CLI), "install", "qrun", "export", "--output", str(exported), "--json"],
        capture_output=True, text=True, check=True,
    )
    info = json.loads(completed.stdout)
    assert info["ok"] is True
    assert exported.is_file()
    assert bool(exported.stat().st_mode & stat.S_IXUSR)
    assert info["sha256"] == "sha256:" + hashlib.sha256(exported.read_bytes()).hexdigest()

    # Exported standalone qrun runs --help cleanly with isolated stdlib Python (-I -S not needed, just -I)
    help_run = subprocess.run([sys.executable, "-I", str(exported), "--help"], capture_output=True, text=True, check=True)
    assert "qrun" in help_run.stdout.lower()

    # Standalone install dry-run needs zero CoRAgent installation
    standalone = subprocess.run(
        [
            sys.executable, "-B", str(INSTALLER_CLI), "install", "qrun", "install",
            "--standalone", "--state-dir", str(tmp_path / "qrun-state"),
            "--work-root", str(tmp_path / "work"),
            "--cpus", "4", "--memory-mb", "4096", "--dry-run", "--json",
        ],
        capture_output=True, text=True, check=True,
    )
    plan = json.loads(standalone.stdout)
    assert plan["dry_run"] is True and plan["mode"] == "standalone"
    assert plan["pool"]["cpus"] == 4 and plan["pool"]["memory_mb"] == 4096

    # Installation status works cleanly with zero managed pools
    inst_root = tmp_path / "inst"
    status_run = subprocess.run(
        [sys.executable, "-B", str(INSTALLER_CLI), "install", "qrun", "status", "--install-root", str(inst_root), "--json"],
        capture_output=True, text=True, check=True,
    )
    status = json.loads(status_run.stdout)
    assert status["pools"] == []


def test_compute_cli_prepare_dry_run_and_core_only_guard(tmp_path: Path):
    inst_root = tmp_path / "inst"
    job_toml = tmp_path / "job.toml"
    job_toml.write_text(
        '[execution]\nschema_version = 2\ndefault_platform = "local"\n'
        '[execution.platforms.local]\ndefault_scheduler = "main"\nschedulers.main.executor = "qrun"\nschedulers.main.handler = ["qrun", "handler"]\n'
        'transport = "local"\nstorage.work_root = "/fixture/jobs"\n'
        'submission = {resources = {cpus = 1, memory_mb = 512}}\n'
        '[execution.platforms.local.bindings.xtb]\ncommand = "/usr/bin/xtb"\n',
        encoding="utf-8",
    )

    # compute prepare --dry-run plans environments without touching Qrun pools
    completed = subprocess.run(
        [
            sys.executable, "-B", str(INSTALLER_CLI), "install", "compute", "prepare",
            "--install-root", str(inst_root),
            "--job-config", str(job_toml),
            "--plugin", "chemical",
            "--job-profile", "local/main:chemical.wrapper",
            "--dry-run", "--json",
        ],
        capture_output=True, text=True, check=True,
    )
    payload = json.loads(completed.stdout)
    assert payload["dry_run"] is True
    assert payload["action"] == "compute_prepare"
    assert payload["scientific_execution"]["qrun_pools"] == []
    assert len(payload["scientific_execution"]["environments"]) == 1
    assert payload["scientific_execution"]["environments"][0]["profile"] == "chemical.wrapper"

    # --core-only sets without_managed_qrun and rejects conflicting compute/qrun flags
    core_args = install_wizard.parse_args(
        ["--install-root", str(inst_root), "--core-only", "--non-interactive", "--yes", "--dry-run"],
        use_environment=False,
    )
    assert core_args.core_only is True and core_args.without_managed_qrun is True

    with pytest.raises(ValueError, match="--core-only cannot be combined"):
        install_wizard.parse_args(
            ["--install-root", str(inst_root), "--core-only", "--manage-qrun", "local/main"],
            use_environment=False,
        )


def test_pluggable_compute_attach_detach_list_and_zero_restart_hot_reload(tmp_path: Path, monkeypatch):
    from research_agent.application import execution
    from research_agent.jobs import platforms_from_config
    from research_agent.jobs.config_contract import resolve_job_config_path

    inst_root = tmp_path / "inst"
    layout = app_paths(inst_root).initialize()
    layout.materialize(strict=True)
    assert not layout.job_config.exists()

    # Simulate a running CoRAgent Core process started with --core-only (no CORAGENT_JOB_CONFIG).
    monkeypatch.delenv("CORAGENT_JOB_CONFIG", raising=False)
    monkeypatch.setenv("CORAGENT_INSTALL_ROOT", str(layout.root))
    monkeypatch.setenv("CORAGENT_JOB_CONFIG_DEFAULT", str(layout.job_config))

    with pytest.raises(ValueError, match="job_config_required"):
        resolve_job_config_path(required=True)

    listed_empty = json.loads(subprocess.run(
        [sys.executable, "-B", str(INSTALLER_CLI), "install", "compute", "list", "--install-root", str(inst_root), "--json"],
        capture_output=True, text=True, check=True,
    ).stdout)
    assert listed_empty["plugins"] == []
    assert listed_empty["targets"] == []
    assert listed_empty["job_config_active"] is False

    # Plugin 1: concise [platforms.*] syntax (explicit default_platform for multi-platform clarity).
    node_a = tmp_path / "node_a.toml"
    node_a.write_text(
        'default_platform = "node_a"\n'
        '[platforms.node_a]\n'
        'default_scheduler = "main"\n'
        'transport = "local"\n'
        'storage.work_root = "/fixture/node_a_jobs"\n'
        'schedulers.main.executor = "external"\n'
        'schedulers.main.handler = ["/bin/true"]\n'
        'submission = {resources = {cpus = 2, memory_mb = 1024}}\n'
        '[platforms.node_a.bindings.xtb]\n'
        'command = "/usr/bin/true"\n',
        encoding="utf-8",
    )

    attached_a = json.loads(subprocess.run(
        [sys.executable, "-B", str(INSTALLER_CLI), "install", "compute", "attach", str(node_a),
         "--install-root", str(inst_root), "--json"],
        capture_output=True, text=True, check=True,
    ).stdout)
    assert attached_a["ok"] is True
    assert attached_a["name"] == "node_a"
    assert attached_a["targets"] == ["node_a/main"]
    assert attached_a["hot_reloaded"] is True
    assert (layout.execution_dir / "node_a.toml").is_file()
    assert layout.job_config.is_file()
    status_doc = json.loads((layout.generated / "configuration-status.json").read_text(encoding="utf-8"))
    assert status_doc["execution"] == {"state": "configured", "dropins": ["node_a.toml"]}

    # Zero-restart check: running process sees node_a/main immediately with CORAGENT_JOB_CONFIG still unset.
    assert resolve_job_config_path(required=True) == layout.job_config
    platforms, default_name = platforms_from_config()
    assert sorted(platforms) == ["node_a/main"]
    assert default_name == "node_a/main"
    workspace = tmp_path / "ws"
    workspace.mkdir()
    mgr = execution._job_manager(workspace)
    assert sorted(mgr.platforms) == ["node_a/main"]

    # Shell invocation passing empty --config "" (e.g. expanded unset $CORAGENT_JOB_CONFIG) also hot-resolves.
    env_for_cli = {
        **os.environ,
        "PYTHONPATH": str(ROOT / "backend/src"),
        "CORAGENT_INSTALL_ROOT": str(layout.root),
        "CORAGENT_JOB_CONFIG_DEFAULT": str(layout.job_config),
    }
    env_for_cli.pop("CORAGENT_JOB_CONFIG", None)
    exec_list = subprocess.run(
        [sys.executable, "-m", "research_agent.application.executors", "--list", "--config", ""],
        env=env_for_cli, capture_output=True, text=True, check=True,
    )
    assert json.loads(exec_list.stdout)["target"]["platform"] == "node_a"

    # Duplicate platform from a differently named plugin is rejected without corrupting live job.toml.
    dup_node_a = tmp_path / "dup_a.toml"
    dup_node_a.write_text(node_a.read_text(encoding="utf-8"), encoding="utf-8")
    dup_res = subprocess.run(
        [sys.executable, "-B", str(INSTALLER_CLI), "install", "compute", "attach", str(dup_node_a),
         "--install-root", str(inst_root)],
        capture_output=True, text=True, check=False,
    )
    assert dup_res.returncode == 1
    assert "duplicate execution platform" in dup_res.stderr
    assert not (layout.execution_dir / "dup_a.toml").exists()

    # Plugin 2: full [execution] syntax, dry-run then attach.
    node_b = tmp_path / "node_b.toml"
    node_b.write_text(
        '[execution]\nschema_version = 2\n'
        '[execution.platforms.node_b]\n'
        'default_scheduler = "gpu"\n'
        'transport = "ssh"\n'
        'ssh_host = "gpu.example.test"\n'
        'storage.work_root = "/remote/node_b_jobs"\n'
        'schedulers.gpu.executor = "external"\n'
        'schedulers.gpu.handler = ["/bin/true"]\n'
        'submission = {resources = {cpus = 4, memory_mb = 4096}}\n',
        encoding="utf-8",
    )
    dry = json.loads(subprocess.run(
        [sys.executable, "-B", str(INSTALLER_CLI), "install", "compute", "attach", str(node_b),
         "--install-root", str(inst_root), "--dry-run", "--json"],
        capture_output=True, text=True, check=True,
    ).stdout)
    assert dry["dry_run"] is True and dry["targets"] == ["node_b/gpu"]
    assert not (layout.execution_dir / "node_b.toml").exists()

    subprocess.run(
        [sys.executable, "-B", str(INSTALLER_CLI), "install", "compute", "attach", str(node_b),
         "--install-root", str(inst_root), "--json"],
        capture_output=True, text=True, check=True,
    )
    # Hot reload immediately exposes both node_a/main and node_b/gpu.
    mgr2 = execution._job_manager(workspace)
    assert sorted(mgr2.platforms) == ["node_a/main", "node_b/gpu"]
    assert mgr2.platforms["node_b/gpu"].config["work_root"] == "/remote/node_b_jobs"

    # Replace plugin 2 in place -> updated work_root is hot-reloaded immediately.
    node_b.write_text(node_b.read_text(encoding="utf-8").replace("/remote/node_b_jobs", "/remote/node_b_v2"), encoding="utf-8")
    subprocess.run(
        [sys.executable, "-B", str(INSTALLER_CLI), "install", "compute", "attach", str(node_b),
         "--install-root", str(inst_root), "--replace", "--json"],
        capture_output=True, text=True, check=True,
    )
    mgr3 = execution._job_manager(workspace)
    assert mgr3.platforms["node_b/gpu"].config["work_root"] == "/remote/node_b_v2"

    listed_both = json.loads(subprocess.run(
        [sys.executable, "-B", str(INSTALLER_CLI), "install", "compute", "list", "--install-root", str(inst_root), "--json"],
        capture_output=True, text=True, check=True,
    ).stdout)
    assert [p["name"] for p in listed_both["plugins"]] == ["node_a", "node_b"]
    assert [t["target"] for t in listed_both["targets"]] == ["node_a/main", "node_b/gpu"]

    # Detach node_a -> node_b/gpu remains active and becomes default.
    detached_a = json.loads(subprocess.run(
        [sys.executable, "-B", str(INSTALLER_CLI), "install", "compute", "detach", "node_a",
         "--install-root", str(inst_root), "--json"],
        capture_output=True, text=True, check=True,
    ).stdout)
    assert detached_a["ok"] is True
    assert detached_a["remaining_targets"] == ["node_b/gpu"]
    platforms_after_a, default_after_a = platforms_from_config()
    assert sorted(platforms_after_a) == ["node_b/gpu"]
    assert default_after_a == "node_b/gpu"

    # Detach last plugin node_b -> job.toml is cleanly removed and runtime returns job_config_required.
    detached_b = json.loads(subprocess.run(
        [sys.executable, "-B", str(INSTALLER_CLI), "install", "compute", "detach", "node_b",
         "--install-root", str(inst_root), "--json"],
        capture_output=True, text=True, check=True,
    ).stdout)
    assert detached_b["ok"] is True
    assert detached_b["job_config_active"] is False
    assert not layout.job_config.exists()
    with pytest.raises(ValueError, match="job_config_required"):
        resolve_job_config_path(required=True)


def test_compute_attach_verify_failure_rolls_back_and_symlinks_rejected(tmp_path: Path, monkeypatch):
    inst_root = tmp_path / "inst"
    layout = app_paths(inst_root).initialize()
    layout.materialize(strict=True)

    plugin = tmp_path / "bad_verify.toml"
    plugin.write_text(
        '[platforms.bad_node]\n'
        'default_scheduler = "main"\n'
        'transport = "local"\n'
        'storage.work_root = "/fixture/bad_jobs"\n'
        'schedulers.main.executor = "external"\n'
        'schedulers.main.handler = ["/bin/true"]\n'
        'submission = {resources = {cpus = 1, memory_mb = 512}}\n',
        encoding="utf-8",
    )

    monkeypatch.setattr(
        install_compute._job_acceptance,
        "accept",
        lambda *_args, **_kwargs: {"targets": {"bad_node/main": {"status": "failed"}}},
    )
    with pytest.raises(ValueError, match="compute environment verification failed"):
        install_compute.main(["attach", str(plugin), "--install-root", str(inst_root), "--verify"])
    assert not (layout.execution_dir / "bad_verify.toml").exists()
    assert not layout.job_config.exists()

    # Symlink inside execution.d/ is rejected by materialize(strict=True).
    layout.execution_dir.mkdir(parents=True, exist_ok=True)
    (layout.execution_dir / "link.toml").symlink_to(plugin)
    with pytest.raises(ValueError, match="must be a regular file"):
        layout.materialize(strict=True)


def _qrun_publication_fixture(tmp_path: Path, monkeypatch):
    from coragent_packaging.installer import _qrun_install
    from research_agent.bootstrap.layout import paths as app_paths

    root = tmp_path / "install"
    layout = app_paths(root).initialize()
    credentials = layout.configuration.credentials()
    credentials.setdefault("secrets", {})["tri.token"] = "plaintext-tri-token"
    layout.credentials.write_text(json.dumps(credentials), encoding="utf-8")
    layout.credentials.chmod(0o600)
    layout.configuration.update(execution={
        "schema_version": 2,
        "default_platform": "local",
        "platforms": {"local": {
            "transport": "local", "default_scheduler": "qrun",
            "storage": {"work_root": str(tmp_path / "work")},
            "schedulers": {"qrun": {
                "executor": "qrun",
                "handler": ["qrun", "handler"],
                "handler_environment": {"TRI_AUTH_TOKEN": "credential:tri.token"},
            }},
        }},
    })
    calls = []
    monkeypatch.setattr(_qrun_install, "plan", lambda args, settings: [{"targets": ["local/qrun"]}])
    monkeypatch.setattr(_qrun_install, "prepare", lambda value, args, package: calls.append("prepare") or object())
    monkeypatch.setattr(_qrun_install, "rollback", lambda transaction: calls.append("rollback"))
    return root, layout, calls


def test_qrun_install_keeps_credential_references_and_projects_through_materialize(tmp_path: Path, monkeypatch):
    from coragent_packaging.installer import _qrun_install, install_qrun

    root, layout, calls = _qrun_publication_fixture(tmp_path, monkeypatch)
    monkeypatch.setattr(_qrun_install, "commit", lambda transaction: calls.append("commit"))
    assert install_qrun.main(["install", "--install-root", str(root), "--json"]) == 0
    assert calls == ["prepare", "commit"]
    assert "plaintext-tri-token" not in layout.config_file.read_text(encoding="utf-8")
    saved = layout.configuration.read()["execution"]["platforms"]["local"]["schedulers"]["qrun"]
    assert saved["handler_environment"]["TRI_AUTH_TOKEN"] == "credential:tri.token"
    status = json.loads((layout.generated / "configuration-status.json").read_text(encoding="utf-8"))
    assert status["execution"]["state"] == "configured"
    assert layout.job_config.is_file()


def test_qrun_install_failure_restores_operator_configuration(tmp_path: Path, monkeypatch):
    from coragent_packaging.installer import _qrun_install, install_qrun

    root, layout, calls = _qrun_publication_fixture(tmp_path, monkeypatch)
    before = layout.config_file.read_bytes()

    def fail(transaction):
        raise RuntimeError("fixture commit failure")

    monkeypatch.setattr(_qrun_install, "commit", fail)
    with pytest.raises(RuntimeError, match="fixture commit failure"):
        install_qrun.main(["install", "--install-root", str(root)])
    assert calls == ["prepare", "rollback"]
    assert layout.config_file.read_bytes() == before
    assert not layout.job_config.exists()


def test_effective_execution_unifies_dropins_for_qrun_verify_tri_and_job_install(tmp_path: Path):
    import runpy
    verify_tri_nodes = runpy.run_path(str(ROOT / "packs/batch-schedulers/scripts/verify_tri_nodes.py"))

    inst_root = tmp_path / "inst"
    layout = app_paths(inst_root).initialize()

    # Attach two drop-ins without any default_platform -> must fail cleanly rather than silently guessing.
    p1 = tmp_path / "p1.toml"
    p1.write_text(
        '[platforms.p1]\ndefault_scheduler = "qrun"\ntransport = "local"\n'
        'storage.work_root = "/fixture/p1"\nschedulers.qrun.executor = "qrun"\nschedulers.qrun.handler = ["qrun", "handler"]\n'
        'submission = {resources = {cpus = 2, memory_mb = 1024}}\n',
        encoding="utf-8",
    )
    p2 = tmp_path / "p2.toml"
    p2.write_text(
        '[platforms.p2]\ndefault_scheduler = "tri"\ntransport = "ssh"\nssh_host = "tri.example.test"\n'
        'storage.work_root = "/fixture/p2"\nschedulers.tri.executor = "tri"\n'
        'schedulers.tri.handler = ["/usr/bin/python3", "/opt/tri.py"]\n'
        'submission = {resources = {cpus = 2, memory_mb = 1024}}\n',
        encoding="utf-8",
    )
    assert install_compute.main(["attach", str(p1), "--install-root", str(inst_root), "--json"]) == 0
    with pytest.raises(ValueError, match="explicit default_platform"):
        install_compute.main(["attach", str(p2), "--install-root", str(inst_root), "--json"])

    # Setting default_platform explicitly allows attaching p2.
    p2.write_text('default_platform = "p1"\n' + p2.read_text(encoding="utf-8"), encoding="utf-8")
    assert install_compute.main(["attach", str(p2), "--install-root", str(inst_root), "--json"]) == 0

    # qrun status sees drop-in Qrun targets.
    status_run = subprocess.run(
        [sys.executable, "-B", str(INSTALLER_CLI), "install", "qrun", "status", "--install-root", str(inst_root), "--json"],
        capture_output=True, text=True, check=True,
    )
    assert json.loads(status_run.stdout)["configured_qrun_targets"] == ["p1/qrun"]

    # verify_tri_nodes reads config.toml + execution.d/ cleanly without KeyError.
    tri_settings = verify_tri_nodes["settings_from_config"](layout.config_file)
    assert "p2/tri" in tri_settings["targets"]

    # _job_install plan -> prepare (core_only) -> publish -> verify_publication succeeds with drop-ins
    # and never duplicates drop-in platforms into config.toml.
    args = install_wizard.parse_args(
        ["--install-root", str(inst_root), "--core-only", "--non-interactive", "--yes"],
        use_environment=False,
    )
    planned = _job_install.plan(args, ROOT)
    assert planned["dropin_platforms"] == ["p1", "p2"]
    assert planned["targets"] == []
    prepared = _job_install.prepare(planned, args, ROOT, sys.executable)
    assert prepared["readiness"]["status"] == "skipped_core_only"
    published = _job_install.publish(prepared)
    assert published["job"]["status"] == "configured"
    assert "execution" not in layout.configuration.read()
    _job_install.verify_publication(prepared, sys.executable, timeout=60)


def test_core_only_skips_previously_managed_compute_provisioning(tmp_path: Path, monkeypatch):
    inst_root = tmp_path / "inst"
    layout = app_paths(inst_root).initialize()
    store = tmp_path / "store"
    binding = {
        "manager": "conda",
        "conda_executable": "/opt/conda/bin/conda",
        "prefix": str(store / "wrapper-abc"),
        "lock_ref": str(store / "locks/abc/wrapper.lock"),
    }
    layout.configuration.update(execution={
        "schema_version": 2,
        "default_platform": "local",
        "platforms": {"local": {
            "transport": "local",
            "default_scheduler": "main",
            "storage": {"work_root": str(tmp_path / "work")},
            "schedulers": {"main": {"executor": "external", "handler": ["/bin/true"]}},
            "submission": {"resources": {"cpus": 1, "memory_mb": 512}},
            "bindings": {"xtb": {"command": "/usr/bin/true", "python": binding}},
        }},
    })
    record_path = layout.state / _job_install.RECORD
    record_path.parent.mkdir(parents=True, exist_ok=True)
    record_path.write_text(json.dumps({
        "schema_version": "coragent-job-install/1",
        "environments": [{
            "target": "local/main", "kind": "local", "profile": "wrapper",
            "backends": ["xtb"], "binding": binding, "managed": True, "store": str(store),
        }],
    }), encoding="utf-8")

    monkeypatch.setattr(_job_install, "invoke_target", lambda *a, **kw: pytest.fail("--core-only must never provision compute envs"))
    args = install_wizard.parse_args(
        ["--install-root", str(inst_root), "--core-only", "--non-interactive", "--yes"],
        use_environment=False,
    )
    planned = _job_install.plan(args, ROOT)
    assert planned["targets"] == []
    assert all(not row.get("prepare") for row in planned["environments"])
    prepared = _job_install.prepare(planned, args, ROOT, sys.executable)
    assert prepared["readiness"]["status"] == "skipped_core_only"


def test_resolve_job_config_path_enforces_single_source_symlinks_and_status(tmp_path: Path, monkeypatch):
    from research_agent.jobs.config_contract import resolve_job_config_path

    inst_root = tmp_path / "inst"
    layout = app_paths(inst_root).initialize()
    layout.generated.mkdir(parents=True, exist_ok=True)
    layout.job_config.write_text("[execution]\nschema_version = 2\n", encoding="utf-8")

    # CORAGENT_INSTALL_ROOT alone is never guessed as a job.toml path.
    monkeypatch.delenv("CORAGENT_JOB_CONFIG", raising=False)
    monkeypatch.delenv("CORAGENT_JOB_CONFIG_DEFAULT", raising=False)
    monkeypatch.setenv("CORAGENT_INSTALL_ROOT", str(inst_root))
    with pytest.raises(ValueError, match="job_config_required"):
        resolve_job_config_path(required=True)

    # CORAGENT_JOB_CONFIG == CORAGENT_JOB_CONFIG_DEFAULT behaves as hot-reloadable default.
    monkeypatch.setenv("CORAGENT_JOB_CONFIG_DEFAULT", str(layout.job_config))
    monkeypatch.setenv("CORAGENT_JOB_CONFIG", str(layout.job_config))
    assert resolve_job_config_path(required=True) == layout.job_config

    # Invalid configuration-status.json surfaces execution_configuration_invalid.
    (layout.generated / "configuration-status.json").write_text(
        json.dumps({"execution": {"state": "invalid", "error": "broken"}}), encoding="utf-8",
    )
    with pytest.raises(ValueError, match="execution_configuration_invalid"):
        resolve_job_config_path(required=True)
    (layout.generated / "configuration-status.json").unlink()

    # Removing generated/job.toml cleanly returns job_config_required even when CORAGENT_JOB_CONFIG echoed the default.
    layout.job_config.unlink()
    with pytest.raises(ValueError, match="job_config_required"):
        resolve_job_config_path(required=True)

    # Symlink job.toml is rejected.
    target = tmp_path / "real.toml"
    target.write_text("[execution]\n", encoding="utf-8")
    layout.job_config.symlink_to(target)
    with pytest.raises(ValueError, match="cannot be a symlink"):
        resolve_job_config_path(required=True)


def test_wizard_rollback_removes_newly_installed_packs_and_generated_pack_configs(tmp_path: Path):
    inst_root = tmp_path / "inst"
    layout = app_paths(inst_root).initialize()
    args = install_wizard.parse_args(
        ["--install-root", str(inst_root), "--service-scope", "none", "--non-interactive", "--yes"],
        use_environment=False,
    )
    snapshot = install_wizard.snapshot_install_configuration(inst_root, args)

    # Simulate pack installation + generated pack config after snapshot.
    layout.plugins.mkdir(parents=True, exist_ok=True)
    new_pack = layout.plugins / "demo.json"
    new_pack.write_text("{}\n", encoding="utf-8")
    gen_pack = layout.generated / "plugins" / "demo"
    gen_pack.mkdir(parents=True)
    (gen_pack / "demo.toml").write_text("secret = 'x'\n", encoding="utf-8")

    install_wizard.restore_install_configuration(inst_root, snapshot, activate_services=False)
    assert not new_pack.exists()
    assert not gen_pack.exists()
