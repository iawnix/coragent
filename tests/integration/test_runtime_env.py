from __future__ import annotations

from research_agent.bootstrap.layout import paths as app_paths
from research_agent.bootstrap.layout import paths as layout_paths

import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from research_agent.bootstrap.env import (
    PACKAGE_ROOT_OVERRIDE,
    RUNTIME_PROBE_VERSION,
    RuntimeEnvironmentError,
    bind_runtime_process_environment,
    configured_python,
    default_env_prefix,
    default_env_store,
    default_kernel_prefix,
    default_runtime_home,
    package_root_from_file,
    python_payload_sha256,
    require_runtime_python,
    resolve_package_root,
    runtime_manifest_path,
    seed_installation_runtime,
    seed_installation_runtime_from_entrypoint,
    seed_workspace_root_from_argv,
    spec_sha256,
    write_manifest,
)
import research_agent.bootstrap.cli as runtime_cli
from research_agent.bootstrap.probe import probe_runtime_capabilities
from coragent_packaging.installer import _runtime_install as runtime_install
from apps.cli._bootstrap import bootstrap_python_package

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def explicit_runtime_selection(monkeypatch):
    # This suite tests manifest selection independently of the runner's CLI override.
    monkeypatch.delenv("CORAGENT_PYTHON", raising=False)


def _write_runtime_specs(package: Path) -> None:
    (package / "environment.yml").write_text("name: test\n", encoding="utf-8")
    (package / "environment.lock.txt").write_text(
        "@EXPLICIT\nhttps://example.test/python-3.11-build.conda\n",
        encoding="utf-8",
    )


def test_resolve_package_root_honors_process_binding(monkeypatch, tmp_path: Path) -> None:
    package = tmp_path / "package"
    monkeypatch.setenv(PACKAGE_ROOT_OVERRIDE, str(package))

    assert resolve_package_root() == package.resolve()


def test_package_bootstrap_replaces_an_inherited_package_root(monkeypatch) -> None:
    monkeypatch.setenv(PACKAGE_ROOT_OVERRIDE, "/tmp/other-coragent-release")
    monkeypatch.setenv("CORAGENT_DISABLE_RUNTIME_REEXEC", "1")

    bootstrap_python_package(ROOT)

    assert os.environ[PACKAGE_ROOT_OVERRIDE] == str(ROOT)


def test_package_root_detection_uses_identity_marker_without_skills(tmp_path: Path) -> None:
    package = tmp_path / "package"
    source_file = package / "packages" / "agent-runtime" / "agents" / "compute" / "runtime.ts"
    source_file.parent.mkdir(parents=True)
    source_file.write_text("export {};\n", encoding="utf-8")
    (package / "apps/cli").mkdir(parents=True)
    (package / "packaging/coragent_packaging/manifests").mkdir(parents=True)
    (package / "packaging/coragent_packaging/manifests/identity.json").write_text("{}\n")
    (package / "package.json").write_text("{}\n", encoding="utf-8")

    assert package_root_from_file(source_file) == package


def test_default_env_prefix_is_spec_hash_scoped(tmp_path: Path) -> None:
    package = tmp_path / "skill"
    package.mkdir()
    _write_runtime_specs(package)

    prefix = default_env_prefix(package, tmp_path / "envs")

    assert prefix.parent == tmp_path / "envs" / "base"
    assert prefix.name == spec_sha256(package)[:12]


def test_control_base_hash_covers_the_explicit_lock(tmp_path: Path) -> None:
    package = tmp_path / "skill"
    package.mkdir()
    _write_runtime_specs(package)
    initial = spec_sha256(package)

    (package / "environment.lock.txt").write_text(
        "@EXPLICIT\nhttps://example.test/python-3.11-newbuild.conda\n",
        encoding="utf-8",
    )

    assert spec_sha256(package) != initial


def test_control_installation_and_test_dependencies_have_separate_locks() -> None:
    import tomllib
    dependencies = tomllib.loads((ROOT / "backend/pyproject.toml").read_text())["project"]["dependencies"]
    assert {item.split(">=")[0] for item in dependencies} == {"jsonschema", "packaging"}
    lock = (ROOT / "environment.lock.txt").read_text()
    assert "@EXPLICIT" in lock
    assert "/rdkit-" not in lock and "/pytest-" not in lock
    assert "/rdkit-" in (ROOT / "tools/test/environment.lock.txt").read_text()


def test_kernel_prefix_binds_payload_and_control_environment(tmp_path: Path) -> None:
    package = tmp_path / "skill"
    package.mkdir()
    _write_runtime_specs(package)
    _write_test_python_payload(package)

    prefix = default_kernel_prefix(package, tmp_path / "envs")

    assert prefix.parent == tmp_path / "envs" / "kernels"
    assert default_kernel_prefix(package, tmp_path / "envs") == prefix
    (package / "environment.lock.txt").write_text("@EXPLICIT\nhttps://example.test/new-build.conda\n")
    updated = default_kernel_prefix(package, tmp_path / "envs")
    assert updated != prefix
    (package / "backend/src/research_agent/application/__init__.py").write_text("# changed payload\n")
    assert default_kernel_prefix(package, tmp_path / "envs") != updated


def test_default_env_store_is_package_relative_without_override(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("CORAGENT_ENV_ROOT", raising=False)
    monkeypatch.delenv("CORAGENT_WORKSPACE_ROOT", raising=False)
    package = tmp_path / "skill"
    package.mkdir()

    assert default_env_store(package) == Path(os.environ["CORAGENT_HOST_ENV_ROOT"])


def test_installed_current_entrypoint_seeds_installation_owned_runtime_paths(tmp_path: Path) -> None:
    installation = tmp_path / "coragent"
    layout_paths(installation).initialize()
    package_home = installation / "."
    release = package_home / "releases" / "release-a"
    script = release / "web" / "bin" / "coragent-web"
    script.parent.mkdir(parents=True)
    script.write_text("# probe\n", encoding="utf-8")
    current = package_home / "current"
    current.symlink_to("releases/release-a", target_is_directory=True)
    environment: dict[str, str] = {}

    resolved = seed_installation_runtime_from_entrypoint(
        current / "web" / "bin" / "coragent-web",
        environ=environment,
    )

    runtime_home = app_paths(installation).state / 'installation/python'
    assert resolved == installation
    assert environment == {
        "CORAGENT_RUNTIME_HOME": str(runtime_home),
        "CORAGENT_RUNTIME_MANIFEST": str(runtime_home / "env.json"),
        "CORAGENT_ENV_ROOT": str(
            layout_paths(installation).env_root
        ),
    }


@pytest.mark.parametrize("entrypoint_kind", ["launcher", "internal"])
def test_unified_suite_entrypoint_seeds_installation_owned_runtime_paths(
    tmp_path: Path,
    entrypoint_kind: str,
) -> None:
    installation = tmp_path / "coragent"
    layout_paths(installation).initialize()
    package_home = installation / "."
    release = package_home / "releases" / "release-a"
    script = release / "web" / "bin" / "coragent-web"
    script.parent.mkdir(parents=True)
    script.write_text("# probe\n", encoding="utf-8")
    current = package_home / "current"
    current.symlink_to("releases/release-a", target_is_directory=True)
    launcher = installation / "coragent-web"
    launcher.symlink_to("./current/web/bin/coragent-web")
    entrypoint = (
        launcher
        if entrypoint_kind == "launcher"
        else current / "web" / "bin" / "coragent-web"
    )
    environment: dict[str, str] = {}

    resolved = seed_installation_runtime_from_entrypoint(
        entrypoint,
        environ=environment,
    )

    runtime_home = app_paths(installation).state / 'installation/python'
    assert resolved == installation
    assert environment == {
        "CORAGENT_RUNTIME_HOME": str(runtime_home),
        "CORAGENT_RUNTIME_MANIFEST": str(runtime_home / "env.json"),
        "CORAGENT_ENV_ROOT": str(
            layout_paths(installation).env_root
        ),
    }


def test_unified_suite_entrypoint_rejects_target_outside_managed_releases(
    tmp_path: Path,
) -> None:
    installation = tmp_path / "coragent"
    layout_paths(installation).initialize()
    authored = installation / "checkout" / "bin" / "coragent-web"
    authored.parent.mkdir(parents=True)
    authored.write_text("# authored\n", encoding="utf-8")
    launcher = installation / "coragent-web"
    launcher.symlink_to("checkout/bin/coragent-web")
    environment: dict[str, str] = {}

    assert seed_installation_runtime_from_entrypoint(
        launcher,
        environ=environment,
    ) is None
    assert environment == {}


def test_suite_web_launcher_seeds_installation_owned_runtime_paths(
    tmp_path: Path,
) -> None:
    installation = tmp_path / "coragent"
    layout_paths(installation).initialize()
    package_home = installation / "."
    release = package_home / "releases" / "release-a"
    script = release / "web" / "bin" / "coragent-web"
    script.parent.mkdir(parents=True)
    script.write_text("# historical probe\n", encoding="utf-8")
    current = package_home / "current"
    current.symlink_to("releases/release-a", target_is_directory=True)
    launcher = installation / "coragent-web"
    launcher.symlink_to("./current/web/bin/coragent-web")
    environment: dict[str, str] = {}

    resolved = seed_installation_runtime_from_entrypoint(
        launcher,
        environ=environment,
    )

    runtime_home = app_paths(installation).state / 'installation/python'
    assert resolved == installation
    assert environment == {
        "CORAGENT_RUNTIME_HOME": str(runtime_home),
        "CORAGENT_RUNTIME_MANIFEST": str(runtime_home / "env.json"),
        "CORAGENT_ENV_ROOT": str(layout_paths(installation).env_root),
    }


def test_runtime_path_seed_preserves_explicit_configuration_and_ignores_authored_path(
    tmp_path: Path,
) -> None:
    explicit = {
        "CORAGENT_RUNTIME_HOME": "/configured/runtime",
        "CORAGENT_RUNTIME_MANIFEST": "/configured/env.json",
        "CORAGENT_ENV_ROOT": "/configured/envs",
    }
    stable = tmp_path / "." / "current" / "web" / "bin" / "coragent-web"
    release = tmp_path / "." / "releases" / "release-a" / "web" / "bin"
    release.mkdir(parents=True)
    (release / "coragent-web").write_text("#!/bin/sh\n", encoding="utf-8")
    current = tmp_path / "." / "current"
    current.symlink_to("releases/release-a", target_is_directory=True)

    layout_paths(tmp_path).initialize()
    assert seed_installation_runtime_from_entrypoint(stable, environ=explicit) == tmp_path
    assert explicit == {
        "CORAGENT_RUNTIME_HOME": "/configured/runtime",
        "CORAGENT_RUNTIME_MANIFEST": "/configured/env.json",
        "CORAGENT_ENV_ROOT": "/configured/envs",
    }

    authored_environment: dict[str, str] = {}
    authored = tmp_path / "checkout" / "apps/web/bin/coragent-web"
    assert seed_installation_runtime_from_entrypoint(
        authored,
        environ=authored_environment,
    ) is None
    assert authored_environment == {}


def test_authoritative_installation_seed_replaces_stale_runtime_paths(tmp_path: Path) -> None:
    environment = {
        "CORAGENT_RUNTIME_HOME": "/stale/runtime",
        "CORAGENT_RUNTIME_MANIFEST": "/stale/env.json",
        "CORAGENT_ENV_ROOT": "/stale/envs",
    }

    seed_installation_runtime(tmp_path, environ=environment, authoritative=True)

    runtime_home = app_paths(tmp_path).state / 'installation/python'
    assert environment == {
        "CORAGENT_RUNTIME_HOME": str(runtime_home),
        "CORAGENT_RUNTIME_MANIFEST": str(runtime_home / "env.json"),
        "CORAGENT_ENV_ROOT": str(layout_paths(tmp_path).env_root),
    }


def test_workspace_root_owns_runtime_home_and_env_store(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("CORAGENT_ENV_ROOT", raising=False)
    monkeypatch.delenv("CORAGENT_RUNTIME_HOME", raising=False)
    workspace = tmp_path / "workspace"
    package = tmp_path / "pi" / "git" / "github.com" / "iawnix" / "CoRAgent"
    workspace.mkdir()
    package.mkdir(parents=True)
    _write_runtime_specs(package)

    assert default_runtime_home(package, workspace) == app_paths(workspace).state / 'installation/python'
    assert default_env_store(package, workspace) == layout_paths(workspace).env_root
    assert runtime_manifest_path(package, workspace_root=workspace) == app_paths(workspace).state / 'installation/python' / "env.json"


def test_configured_python_reads_runtime_manifest(tmp_path: Path) -> None:
    package = tmp_path / "skill"
    package.mkdir()
    _write_runtime_specs(package)
    payload_sha256 = _write_test_python_payload(package)
    runtime_probe = _runtime_probe(payload_sha256=payload_sha256)
    # Keep this fixture valid on both Conda (where ``sys.prefix`` equals
    # ``sys.base_prefix``) and venv interpreters.  The production contract
    # deliberately requires distinct base and kernel prefixes, so model that
    # layout with small synthetic files rather than weakening the validator.
    base_prefix = tmp_path / "managed-base"
    kernel_prefix = tmp_path / "managed-kernel"
    base_python = base_prefix / "bin" / "python"
    python = kernel_prefix / "bin" / "python"
    jsonschema_origin = base_prefix / "lib" / "jsonschema.py"
    packaging_origin = base_prefix / "lib" / "packaging.py"
    for path in (base_python, python, jsonschema_origin, packaging_origin):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# test runtime file\n", encoding="utf-8")
    runtime_probe["python"]["executable"] = str(python)
    runtime_probe["distribution"]["root"] = str(kernel_prefix)
    runtime_probe["modules"]["jsonschema"]["origin"] = str(jsonschema_origin)
    runtime_probe["modules"]["packaging"]["origin"] = str(packaging_origin)
    manifest_path = write_manifest(
        package,
        {
            "schema_version": "agent-runtime/3",
            "python_executable": str(python),
            "env_prefix": str(base_prefix),
            "base_python_executable": str(base_python),
            "kernel_env_prefix": str(kernel_prefix),
            "spec_sha256": spec_sha256(package),
            "python_payload_sha256": payload_sha256,
            "runtime_probe": runtime_probe,
        },
    )

    assert stat.S_IMODE(manifest_path.stat().st_mode) == 0o600
    assert configured_python(package) == python.resolve()


def test_seed_workspace_root_from_argv_sets_runtime_env(monkeypatch, tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    monkeypatch.delenv("CORAGENT_WORKSPACE_ROOT", raising=False)

    seed_workspace_root_from_argv(["report_workspace", "--root", str(workspace)])

    try:
        assert os.environ["CORAGENT_WORKSPACE_ROOT"] == str(workspace)
    finally:
        os.environ.pop("CORAGENT_WORKSPACE_ROOT", None)


def test_configured_python_ignores_stale_runtime_manifest(tmp_path: Path) -> None:
    package = tmp_path / "skill"
    package.mkdir()
    _write_runtime_specs(package)
    write_manifest(
        package,
        {
            "schema_version": "agent-runtime/3",
            "python_executable": sys.executable,
            "spec_sha256": "stale",
        },
    )

    assert configured_python(package) is None


def test_runtime_one_manifest_is_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    package = tmp_path / "skill"
    package.mkdir()
    _write_runtime_specs(package)
    _write_test_python_payload(package)
    manifest = runtime_manifest_path(package)
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(
        json.dumps(
            {
                "schema_version": "agent-runtime/1",
                "env_prefix": str(tmp_path / "previous-runtime"),
                "python_executable": sys.executable,
            }
        )
        + "\n",
        encoding="utf-8",
    )

    assert configured_python(package) is None


def test_configured_python_rejects_unprobed_or_external_modules(tmp_path: Path) -> None:
    package = tmp_path / "skill"
    package.mkdir()
    _write_runtime_specs(package)
    payload_sha256 = _write_test_python_payload(package)
    env_prefix = tmp_path / "managed-base"
    kernel_prefix = tmp_path / "managed-kernel"
    base_python = env_prefix / "bin" / "python"
    python = kernel_prefix / "bin" / "python"
    jsonschema_origin = env_prefix / "lib" / "jsonschema.py"
    packaging_origin = env_prefix / "lib" / "packaging.py"
    for path in (base_python, python, jsonschema_origin, packaging_origin):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# test runtime file\n", encoding="utf-8")
    base = {
        "schema_version": "agent-runtime/3",
        "python_executable": str(python),
        "env_prefix": str(env_prefix),
        "base_python_executable": str(base_python),
        "kernel_env_prefix": str(kernel_prefix),
        "spec_sha256": spec_sha256(package),
        "python_payload_sha256": payload_sha256,
    }
    write_manifest(package, {**base, "runtime_probe": {"ok": True}})
    assert configured_python(package) is None

    probe = _runtime_probe(payload_sha256=payload_sha256)
    probe["python"]["executable"] = str(python)
    probe["modules"]["jsonschema"]["origin"] = str(jsonschema_origin)
    probe["modules"]["packaging"]["origin"] = str(packaging_origin)
    probe["distribution"]["root"] = str(kernel_prefix)
    write_manifest(package, {**base, "runtime_probe": probe})
    assert configured_python(package) == python

    probe["distribution"]["version"] = "0.10.0"
    write_manifest(package, {**base, "runtime_probe": probe})
    assert configured_python(package) is None
    probe["distribution"]["version"] = "0.12.0"

    external_packaging = tmp_path / "user-site" / "packaging.py"
    external_packaging.parent.mkdir()
    external_packaging.write_text("# external test module\n", encoding="utf-8")
    probe["modules"]["packaging"]["origin"] = str(external_packaging)
    write_manifest(package, {**base, "runtime_probe": probe})
    assert configured_python(package) is None


def test_required_runtime_fails_closed_for_stale_manifest(tmp_path: Path) -> None:
    package = tmp_path / "skill"
    package.mkdir()
    _write_runtime_specs(package)
    write_manifest(
        package,
        {
            "schema_version": "agent-runtime/3",
            "python_executable": sys.executable,
            "spec_sha256": "stale",
        },
    )

    with pytest.raises(RuntimeEnvironmentError, match="missing or stale"):
        require_runtime_python(package)


def test_runtime_process_binding_owns_python_commands(monkeypatch: pytest.MonkeyPatch) -> None:
    executable = Path(sys.executable).resolve()
    monkeypatch.setenv("PATH", f"/usr/bin{os.pathsep}{executable.parent}")
    monkeypatch.setenv("PYTHONHOME", "/tmp/foreign-python")
    monkeypatch.delenv("PYTHONNOUSERSITE", raising=False)

    bind_runtime_process_environment(executable)

    assert os.environ["CORAGENT_PYTHON"] == str(executable)
    assert os.environ["PATH"].split(os.pathsep)[0] == str(executable.parent)
    assert os.environ["PATH"].split(os.pathsep).count(str(executable.parent)) == 1
    assert os.environ["PYTHONNOUSERSITE"] == "1"
    assert "PYTHONHOME" not in os.environ


def test_control_runtime_probe_does_not_import_scientific_dependencies(monkeypatch) -> None:
    import builtins
    original_import = builtins.__import__
    def reject_science(name, *args, **kwargs):
        assert name.split(".")[0] not in {"numpy", "rdkit", "ase", "scipy", "matplotlib", "xyzrender"}
        return original_import(name, *args, **kwargs)
    monkeypatch.setattr(builtins, "__import__", reject_science)
    result = probe_runtime_capabilities(require_distribution=False)
    assert result["schema_version"] == RUNTIME_PROBE_VERSION
    assert result["ok"] is True
    assert result["capabilities"] == {"json_schema_validation": True, "version_constraints": True}
    for module in ("jsonschema", "packaging"):
        assert Path(result["modules"][module]["origin"]).is_file()


def test_reused_control_base_is_repaired_when_its_probe_fails(
    tmp_path: Path,
    monkeypatch,
) -> None:
    prefix = tmp_path / "envs/base/spec"
    python = prefix / "bin/python"
    python.parent.mkdir(parents=True)
    python.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    python.chmod(0o755)
    spec = tmp_path / "environment.lock.txt"
    spec.write_text("@EXPLICIT\nhttps://example.test/python-3.11-build.conda\n", encoding="utf-8")
    probes = iter(
        [
            runtime_install.RuntimeInstallError("jsonschema is missing"),
            {"ok": True},
        ]
    )

    def probe(*_args):
        result = next(probes)
        if isinstance(result, Exception):
            raise result
        return result

    calls: list[list[str]] = []

    def run(command, **_kwargs):
        calls.append(command)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(runtime_install, "_run_base_probe", probe)
    monkeypatch.setattr(runtime_install, "run_conda_with_pycache_repair", run)

    action = runtime_install._prepare_base(
        "/opt/conda/bin/conda",
        prefix,
        python,
        spec,
        tmp_path,
        "reuse",
    )

    assert action == "update"
    assert calls == [["/opt/conda/bin/conda", "install", "--yes", "--prefix", str(prefix), "--file", str(spec)]]


def test_control_base_reports_lock_install_failure_before_probing(tmp_path: Path, monkeypatch) -> None:
    prefix = tmp_path / "envs/base/spec"
    lock = tmp_path / "environment.lock.txt"
    lock.write_text("@EXPLICIT\n")
    calls = []
    def run(command, **_kwargs):
        calls.append(command)
        return subprocess.CompletedProcess(command, 7)
    monkeypatch.setattr(runtime_install, "run_conda_with_pycache_repair", run)
    monkeypatch.setattr(runtime_install, "_run_base_probe", lambda *_args: pytest.fail("probe ran after failed install"))
    with pytest.raises(runtime_install.RuntimeInstallError, match="Conda create failed with exit code 7"):
        runtime_install._prepare_base("/opt/conda/bin/conda", prefix, prefix / "bin/python", lock, tmp_path, "create")
    assert calls == [["/opt/conda/bin/conda", "create", "--yes", "--prefix", str(prefix), "--file", str(lock)]]


def test_damaged_control_base_requires_conda_for_repair(
    tmp_path: Path,
    monkeypatch,
) -> None:
    prefix = tmp_path / "envs/base/spec"
    python = prefix / "bin/python"
    python.parent.mkdir(parents=True)
    python.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    python.chmod(0o755)
    spec = tmp_path / "environment.lock.txt"
    spec.write_text("@EXPLICIT\nhttps://example.test/python-3.11-build.conda\n", encoding="utf-8")
    monkeypatch.setattr(
        runtime_install,
        "_run_base_probe",
        lambda *_args: (_ for _ in ()).throw(
            runtime_install.RuntimeInstallError("jsonschema is missing")
        ),
    )

    with pytest.raises(runtime_install.RuntimeInstallError, match="required to repair"):
        runtime_install._prepare_base(
            None,
            prefix,
            python,
            spec,
            tmp_path,
            "reuse",
        )


def test_install_env_dry_run_reports_hashed_prefix(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CORAGENT_WORKSPACE_ROOT", raising=False)
    completed = subprocess.run(
        [
            sys.executable,
            str(ROOT / "packaging/coragent_packaging/installer/install_env.py"),
            "--package-root",
            str(ROOT),
            "--env-root",
            str(tmp_path / "envs"),
            "--dry-run",
            "--json",
        ],
        cwd=ROOT,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=True,
    )
    payload = json.loads(completed.stdout)

    assert payload["action"] == "create"
    assert payload["base_action"] == "create"
    assert payload["kernel_action"] == "create"
    assert payload["dry_run"] is True
    assert payload["env_prefix"].startswith(str(tmp_path / "envs" / "base"))
    assert payload["kernel_env_prefix"].startswith(str(tmp_path / "envs" / "kernels"))
    assert payload["manifest_path"] == str(app_paths(ROOT.parent).runtime_home / "env.json")
    assert payload["environment_lock"] == str(ROOT / "environment.lock.txt")
    assert payload["python_executable"].endswith("/bin/python")
    assert payload["python_distribution"] == "coragent"
    assert payload["python_payload_sha256"] == python_payload_sha256(ROOT)


def test_install_env_dry_run_accepworkspace_runtime_home(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    completed = subprocess.run(
        [
            sys.executable,
            str(ROOT / "packaging/coragent_packaging/installer/install_env.py"),
            "--package-root",
            str(ROOT),
            "--workspace-root",
            str(workspace),
            "--dry-run",
            "--json",
        ],
        cwd=ROOT,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=True,
    )
    payload = json.loads(completed.stdout)

    assert payload["runtime_home"] == str(app_paths(workspace).state / 'installation/python')
    assert payload["manifest_path"] == str(app_paths(workspace).state / 'installation/python' / "env.json")
    assert payload["env_prefix"].startswith(str(layout_paths(workspace).env_root / "base"))
    assert payload["kernel_env_prefix"].startswith(str(layout_paths(workspace).env_root / "kernels"))


def test_install_env_accepts_user_conda_root(tmp_path: Path) -> None:
    conda_root = tmp_path / "miniforge"
    conda_bin = conda_root / "bin"
    conda = conda_bin / "conda"
    conda_bin.mkdir(parents=True)
    conda.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    conda.chmod(0o755)

    completed = subprocess.run(
        [
            sys.executable,
            str(ROOT / "packaging/coragent_packaging/installer/install_env.py"),
            "--package-root",
            str(ROOT),
            "--env-root",
            str(tmp_path / "envs"),
            "--conda-root",
            str(conda_root),
            "--dry-run",
            "--json",
        ],
        cwd=ROOT,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=True,
    )
    payload = json.loads(completed.stdout)

    assert payload["conda_root"] == str(conda_root)
    assert payload["conda_executable"] == str(conda)


def test_install_env_reuses_control_base_and_isolates_kernel_overlay(tmp_path: Path) -> None:
    import importlib.metadata
    import sysconfig

    env_root = tmp_path / "envs"
    base_prefix = env_root / "base" / spec_sha256(ROOT)[:12]
    (base_prefix / "bin").mkdir(parents=True)
    shutil.copy2(sys._base_executable, base_prefix / "bin/python")
    library = base_prefix / "lib"
    stdlib = library / f"python{sys.version_info.major}.{sys.version_info.minor}"
    stdlib.mkdir(parents=True)
    # Model a base interpreter, not a nested venv (whose child would inherit
    # the original system prefix and omit this fixture's control packages).
    for source in (Path(sys.base_prefix) / "lib").iterdir():
        if source.name != stdlib.name:
            (library / source.name).symlink_to(source)
    for source in Path(sysconfig.get_path("stdlib")).iterdir():
        if source.name not in {"site-packages", "__pycache__"}:
            (stdlib / source.name).symlink_to(source)
    # Copy the test runner's installed control/build distributions so this
    # integration test stays offline and works when pytest itself uses a venv.
    # No science package is included in the base we give to the real installer.
    site = base_prefix / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}" / "site-packages"
    for name in ("pip", "jsonschema", "packaging", "attrs", "jsonschema-specifications", "referencing",
                 "rpds-py", "typing_extensions", "setuptools", "wheel"):
        distribution = importlib.metadata.distribution(name)
        for relative in distribution.files:
            if ".." in Path(relative).parts or "__pycache__" in Path(relative).parts:
                continue
            source = Path(distribution.locate_file(relative))
            if source.is_file():
                target = site / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target)
        # Conda can install setuptools with egg metadata whose RECORD lists
        # package files but omits metadata. Preserve its command entry points
        # explicitly in the synthetic offline control environment.
        metadata = site / f"{name.replace('-', '_')}-{distribution.version}.dist-info"
        metadata.mkdir(parents=True, exist_ok=True)
        (metadata / "METADATA").write_text(distribution.read_text("METADATA") or distribution.read_text("PKG-INFO"))
        entry_points = distribution.read_text("entry_points.txt")
        if entry_points is not None:
            (metadata / "entry_points.txt").write_text(entry_points)
    runtime_home = tmp_path / "runtime"
    command = [
        sys.executable,
        str(ROOT / "packaging/coragent_packaging/installer/install_env.py"),
        "--package-root",
        str(ROOT),
        "--env-root",
        str(env_root),
        "--runtime-home",
        str(runtime_home),
        "--json",
    ]

    first = subprocess.run(
        command,
        cwd=ROOT,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    assert first.returncode == 0, first.stderr
    second = subprocess.run(
        command,
        cwd=ROOT,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    assert second.returncode == 0, second.stderr
    created = json.loads(first.stdout)
    reused = json.loads(second.stdout)
    manifest = json.loads((runtime_home / "env.json").read_text(encoding="utf-8"))

    kernel_prefix = Path(created["kernel_env_prefix"])
    assert created["base_action"] == "reuse"
    assert created["kernel_action"] == "create"
    assert reused["base_action"] == "reuse"
    assert reused["kernel_action"] == "reuse"
    assert kernel_prefix.parent == env_root / "kernels"
    assert Path(created["python_executable"]).is_relative_to(kernel_prefix)
    assert manifest["schema_version"] == "agent-runtime/3"
    assert Path(manifest["runtime_probe"]["distribution"]["root"]).is_relative_to(kernel_prefix)
    for name in ("jsonschema", "packaging"):
        assert Path(manifest["runtime_probe"]["modules"][name]["origin"]).is_relative_to(base_prefix)


def test_ts_runtime_run_preserves_pythonpath_without_source_injection(monkeypatch) -> None:
    calls: dict[str, object] = {}

    monkeypatch.setattr(runtime_cli, "configured_python", lambda root: Path(sys.executable).resolve())
    monkeypatch.setenv("PYTHONPATH", "/tmp/existing")

    def fake_execve(path, argv, env):
        calls["path"] = path
        calls["argv"] = argv
        calls["env"] = env
        raise SystemExit(0)

    monkeypatch.setattr(runtime_cli.os, "execve", fake_execve)

    with pytest.raises(SystemExit):
        runtime_cli.run_in_runtime(ROOT, ["tools/monitor.py", "--root", "/tmp/ws"])

    assert calls["path"] == str(Path(sys.executable).resolve())
    assert calls["argv"] == [str(Path(sys.executable).resolve()), "tools/monitor.py", "--root", "/tmp/ws"]
    pythonpath = str(calls["env"]["PYTHONPATH"]).split(os.pathsep)
    assert pythonpath == ["/tmp/existing"]


def test_ts_runtime_isolated_run_strips_workspace_runtime_context(monkeypatch) -> None:
    calls: dict[str, object] = {}
    runtime_values = {
        "CORAGENT_WORKSPACE_ROOT": "/tmp/live-workspace",
        "CORAGENT_PYTHON": "/tmp/override-python",
        "CORAGENT_DISABLE_RUNTIME_REEXEC": "1",
        "CORAGENT_ENV_ROOT": "/tmp/live-envs",
        "CORAGENT_RUNTIME_HOME": "/tmp/live-runtime",
        "CORAGENT_RUNTIME_MANIFEST": "/tmp/live-runtime/env.json",
    }
    for name, value in runtime_values.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(runtime_cli, "configured_python", lambda root: Path(sys.executable).resolve())

    def fake_execve(path, argv, env):
        calls["env"] = env
        raise SystemExit(0)

    monkeypatch.setattr(runtime_cli.os, "execve", fake_execve)

    with pytest.raises(SystemExit):
        runtime_cli.run_in_runtime(ROOT, ["-m", "pytest"], isolate_runtime_context=True)

    child_env = calls["env"]
    assert isinstance(child_env, dict)
    assert all(name not in child_env for name in runtime_values)


def test_ts_runtime_isolated_run_cannot_modify_workspace_manifest(tmp_path: Path) -> None:
    workspace = tmp_path / "live-workspace"
    workspace.mkdir()
    manifest = write_manifest(
        ROOT,
        {
            "schema_version": "agent-runtime/3",
            "python_executable": sys.executable,
            "env_prefix": str(Path(sys.base_prefix).resolve()),
            "base_python_executable": str(Path(sys._base_executable).resolve()),
            "kernel_env_prefix": str(Path(sys.prefix).resolve()),
            "spec_sha256": spec_sha256(ROOT),
            "python_payload_sha256": python_payload_sha256(ROOT),
            "runtime_probe": _runtime_probe(payload_sha256=python_payload_sha256(ROOT)),
        },
        workspace_root=workspace,
    )
    before = manifest.read_bytes()
    env = dict(os.environ)
    env["CORAGENT_WORKSPACE_ROOT"] = str(workspace)

    completed = subprocess.run(
        [
            sys.executable,
                str(ROOT / "apps/cli/runtime.py"),
            "run-isolated",
            "-c",
            "print('isolated-runtime-ok')",
        ],
        cwd=ROOT,
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )

    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert completed.stdout.strip() == "isolated-runtime-ok"
    assert manifest.read_bytes() == before


def test_ts_runtime_script_passes_dash_m_arguments() -> None:
    completed = subprocess.run(
        [
            sys.executable,
                str(ROOT / "apps/cli/runtime.py"),
            "run",
            "-c",
            "print('runtime-ok')",
        ],
        cwd=ROOT,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=True,
    )

    assert completed.stdout.strip() == "runtime-ok"


def test_ts_runtime_resolve_reports_external_manifest_path(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    env = dict(os.environ)
    for name in (
        "CORAGENT_PYTHON",
        "CORAGENT_RUNTIME_HOME",
        "CORAGENT_RUNTIME_MANIFEST",
        "CORAGENT_ENV_ROOT",
    ):
        env.pop(name, None)
    completed = subprocess.run(
        [
            sys.executable,
            str(ROOT / "apps/cli/runtime.py"),
            "resolve",
            "--workspace-root",
            str(workspace),
            "--json",
        ],
        cwd=ROOT,
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=True,
    )
    payload = json.loads(completed.stdout)

    assert payload["configured"] is False
    assert payload["manifest_path"] == str(app_paths(workspace).state / 'installation/python' / "env.json")
    assert payload["env_prefix"].startswith(str(layout_paths(workspace).env_root / "base"))
    assert payload["kernel_env_prefix"].startswith(str(layout_paths(workspace).env_root / "kernels"))


def _runtime_probe(*, payload_sha256: str | None = None) -> dict[str, object]:
    result = probe_runtime_capabilities(require_distribution=False)
    result["distribution"] = {
        "name": "coragent", "installed": True, "version": "0.12.0",
        "root": str(Path(sys.prefix).resolve()),
        "payload_sha256": payload_sha256 or python_payload_sha256(ROOT),
    }
    return result


def _write_test_python_payload(package: Path) -> str:
    source = package / "backend" / "src" / "research_agent" / "application"
    source.mkdir(parents=True)
    (source / "__init__.py").write_text('"""test payload"""\n', encoding="utf-8")
    (package / "package.json").write_text(
        '{"name":"@iawnix/coragent","version":"0.12.0"}\n',
        encoding="utf-8",
    )
    return python_payload_sha256(package)
