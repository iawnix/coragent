"""Systemd service lifecycle, ownership alignment, and release/configuration rollback."""

from __future__ import annotations

import argparse
import json
import os
import pwd
import shutil
import stat
import subprocess
import tempfile
import time
import urllib.request
from pathlib import Path

from research_agent.bootstrap.layout import paths as app_paths

from coragent_packaging.installer._wizard_config import prepare_runtime_dirs
from coragent_packaging.installer._wizard_units import (
    _selected_service_names,
    _service_working_directory,
    app_server_unit,
    web_unit,
)


def _service_unit_directory(scope: str) -> Path:
    if scope == "system":
        return Path("/etc/systemd/system")
    config_home = (os.environ.get("XDG_CONFIG_HOME") or "").strip()
    return Path(config_home or (Path.home() / ".config")) / "systemd/user"


def app_server_service_instances(scope: list[str]) -> list[str]:
    """Return loaded concrete instances of the retired per-workspace unit."""
    completed = subprocess.run(
        ["systemctl", *scope, "list-units", "--all", "--plain", "--no-legend", "coragent@*.service"],
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    if completed.returncode != 0:
        return []
    instances: list[str] = []
    for line in completed.stdout.splitlines():
        name = line.split(None, 1)[0] if line.strip() else ""
        if name.startswith("coragent@") and name.endswith(".service") and "/" not in name:
            instances.append(name)
    return instances


def _run_systemctl(scope: list[str], *arguments: str) -> None:
    completed = subprocess.run(
        ["systemctl", *scope, *arguments],
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout).strip()
        command = " ".join(("systemctl", *scope, *arguments))
        raise RuntimeError(f"{command} failed: {detail or f'exit status {completed.returncode}'}")


def _service_status(scope: list[str], scope_name: str, name: str) -> dict[str, str]:
    values: dict[str, str] = {"name": name, "scope": scope_name}
    for key, action in (("enabled", "is-enabled"), ("active", "is-active")):
        completed = subprocess.run(
            ["systemctl", *scope, action, name],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        values[key] = (completed.stdout or completed.stderr).strip() or "unknown"
    return values


def validate_service_ownership(
    args: argparse.Namespace,
    *,
    unit_dir_fn=_service_unit_directory,
) -> None:
    if args.service_scope == "none":
        return
    unit_dir = unit_dir_fn(args.service_scope)
    expected_root = str(Path(args.install_root)).replace("%", "%%")
    names = [*_selected_service_names(args)]
    if "coragent-web.service" not in names:
        names.append("coragent-web.service")
    names.append("coragent@.service")
    for name in names:
        unit = unit_dir / name
        if unit.is_symlink():
            raise ValueError(f"service unit is a symbolic link: {unit}")
        if not unit.exists():
            continue
        if not unit.is_file():
            raise ValueError(f"service unit is not a regular file: {unit}")
        working_directory = _service_working_directory(unit.read_text(encoding="utf-8"))
        if working_directory != expected_root:
            owner = working_directory or "unknown"
            raise ValueError(
                f"service {name} belongs to another installation ({owner}): {unit}; "
                "uninstall that installation or remove the stale unit before retrying"
            )


def verify_service_units(args: argparse.Namespace, units: list[tuple[str, str]]) -> None:
    analyzer = shutil.which("systemd-analyze")
    if analyzer is None:
        raise RuntimeError("service configuration requires systemd-analyze to verify generated units")
    with tempfile.TemporaryDirectory(prefix="coragent-systemd-verify-") as temporary:
        unit_root = Path(temporary)
        unit_paths: list[Path] = []
        for name, content in units:
            path = unit_root / name
            path.write_text(content, encoding="utf-8")
            unit_paths.append(path)
        dependency_units = ["basic.target", "network-online.target"]
        if args.service_scope == "system":
            dependency_units.extend(["sysinit.target", "local-fs.target"])
        for name in dependency_units:
            (unit_root / name).write_text("[Unit]\nDescription=CoRAgent verification dependency\n", encoding="utf-8")
        environment = dict(os.environ)
        environment["SYSTEMD_UNIT_PATH"] = str(unit_root)
        if args.service_scope == "user" and not environment.get("XDG_RUNTIME_DIR"):
            runtime = unit_root / "runtime"
            runtime.mkdir(mode=0o700)
            environment["XDG_RUNTIME_DIR"] = str(runtime)
        scope = "--system" if args.service_scope == "system" else "--user"
        completed = subprocess.run(
            [analyzer, scope, "--man=no", "verify", *(str(path) for path in unit_paths)],
            env=environment,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        if completed.returncode != 0:
            detail = (completed.stderr or completed.stdout).strip()
            raise RuntimeError(f"generated systemd service validation failed: {detail}")


def align_service_ownership(args: argparse.Namespace) -> None:
    """Make the private installation usable by the selected system service user."""
    if args.service_scope != "system":
        return
    root = Path(args.install_root)
    account = pwd.getpwnam(args.service_user)
    # Release stores are owner-only too, so state-only chown would leave the
    # service unable to traverse or execute the selected package.
    if root.is_symlink() or not root.is_dir():
        raise ValueError(f"installation root must be a physical directory: {root}")
    for owned_root in (root, app_paths(root).config, app_paths(root).state):
        if owned_root.is_symlink():
            raise ValueError(f"installation directory cannot be a symbolic link: {owned_root}")
        if not owned_root.exists():
            continue
        if not owned_root.is_dir():
            raise ValueError(f"installation directory must be a physical directory: {owned_root}")
        for current, directories, files in os.walk(owned_root, followlinks=False):
            current_path = Path(current)
            if current_path.is_symlink():
                continue
            os.chown(current_path, account.pw_uid, account.pw_gid, follow_symlinks=False)
            for name in [*directories, *files]:
                child = current_path / name
                if not child.is_symlink():
                    os.chown(child, account.pw_uid, account.pw_gid, follow_symlinks=False)
    workspace_root = Path(args.workspace_root)
    if workspace_root.is_symlink() or not workspace_root.is_dir():
        raise ValueError(f"workspace root must be a physical directory: {workspace_root}")
    current = workspace_root.lstat()
    if current.st_uid not in {account.pw_uid, os.getuid()}:
        raise ValueError(
            f"workspace root is owned by another account: {workspace_root}; "
            f"make it accessible to {args.service_user} before installing the system service"
        )
    os.chown(workspace_root, account.pw_uid, account.pw_gid, follow_symlinks=False)
    catalog = workspace_root / ".coragent-catalog"
    if catalog.is_dir() and not catalog.is_symlink():
        os.chown(catalog, account.pw_uid, account.pw_gid, follow_symlinks=False)
        for entry in catalog.iterdir():
            if entry.is_file() and not entry.is_symlink():
                os.chown(entry, account.pw_uid, account.pw_gid, follow_symlinks=False)


def configure_services(
    args: argparse.Namespace,
    *,
    start: bool | None = None,
    unit_dir_fn=_service_unit_directory,
    validate_ownership_fn=validate_service_ownership,
    verify_units_fn=verify_service_units,
    instances_fn=app_server_service_instances,
    run_systemctl_fn=_run_systemctl,
    status_fn=_service_status,
    prepare_dirs_fn=prepare_runtime_dirs,
    align_ownership_fn=align_service_ownership,
) -> list[dict[str, str]]:
    if args.service_scope == "none":
        return []
    validate_ownership_fn(args)
    units: list[tuple[str, str]] = [("coragent.service", app_server_unit(args))]
    if args.with_web:
        units.append(("coragent-web.service", web_unit(args)))
    prepare_dirs_fn(Path(args.install_root))
    align_ownership_fn(args)
    verify_units_fn(args, units)
    unit_dir = unit_dir_fn(args.service_scope)
    unit_dir.mkdir(mode=0o755, parents=True, exist_ok=True)
    names: list[str] = []
    scope = [] if args.service_scope == "system" else ["--user"]
    if not args.with_web:
        stale_web = unit_dir / "coragent-web.service"
        if stale_web.exists() or stale_web.is_symlink():
            if stale_web.is_symlink() or not stale_web.is_file():
                raise ValueError(f"optional web service unit is not a regular file: {stale_web}")
            for action in ("stop", "disable"):
                run_systemctl_fn(scope, action, stale_web.name)
            stale_web.unlink()
    for name, content in units:
        (unit_dir / name).write_text(content, encoding="utf-8")
        (unit_dir / name).chmod(0o644)
        names.append(name)
    template_unit = unit_dir / "coragent@.service"
    if template_unit.exists() or template_unit.is_symlink():
        if template_unit.is_symlink() or not template_unit.is_file():
            raise ValueError(f"template service unit is not a regular file: {template_unit}")
        # A template unit is not an invocable systemd unit. Stop every
        # concrete instance before removing it, otherwise an old per-workspace
        # Host can continue writing session state after the unified Host starts.
        scope = [] if args.service_scope == "system" else ["--user"]
        for instance in instances_fn(scope):
            run_systemctl_fn(scope, "disable", "--now", instance)
        template_unit.unlink()
    run_systemctl_fn(scope, "daemon-reload")
    managed_names = names
    if args.enable_services:
        for name in managed_names:
            run_systemctl_fn(scope, "enable", name)
    should_start = args.start_services if start is None else start
    if should_start:
        for name in managed_names:
            run_systemctl_fn(scope, "restart", name)
    return [status_fn(scope, args.service_scope, name) for name in names]


def activate_installed_services(
    args,
    services,
    *,
    run_systemctl_fn=_run_systemctl,
    status_fn=_service_status,
):
    if args.service_scope == "none" or not args.start_services:
        return services
    scope = [] if args.service_scope == "system" else ["--user"]
    for service in services:
        run_systemctl_fn(scope, "restart", service["name"])
    return [status_fn(scope, args.service_scope, service["name"]) for service in services]


def verify_running_services(args, installed, *, timeout_seconds=30):
    """Verify the selected Host identity and Web's actual State bridge."""
    if args.service_scope == "none" or not args.start_services:
        return {"status": "not_started"}
    from research_agent.bootstrap.launcher import (
        _validate_host_release,
        resolve_host_socket,
        resolve_installation,
    )

    root = Path(args.install_root)
    installation = resolve_installation(Path(installed["package_root"]) / "agent", root)
    deadline = time.monotonic() + timeout_seconds
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    while True:
        try:
            _validate_host_release(installation, resolve_host_socket(installation))
            if args.with_web:
                host = args.web_host
                if host in {"0.0.0.0", "::"}:
                    host = "127.0.0.1" if host == "0.0.0.0" else "::1"
                if ":" in host:
                    host = f"[{host}]"
                token_path = (
                    Path(args.web_auth_token_file).expanduser()
                    if args.web_auth_token_file
                    else app_paths(root).generated / "web/auth.token"
                )
                token = token_path.read_text().strip()
                request = urllib.request.Request(
                    f"http://{host}:{args.web_port}/api/workspaces",
                    headers={"Authorization": "Bearer " + token},
                )
                with opener.open(request, timeout=2) as response:
                    value = json.load(response)
                if not isinstance(value, dict) or not isinstance(value.get("workspaces"), list):
                    raise RuntimeError("Web returned an invalid workspace catalog")
            return {"status": "verified", "release_id": installed["release_id"], "web": bool(args.with_web)}
        except (OSError, RuntimeError, ValueError) as error:
            if time.monotonic() >= deadline:
                raise RuntimeError(f"installed service readiness failed: {error}") from error
            time.sleep(0.1)


def stop_installation_services(
    args,
    *,
    validate_ownership_fn=validate_service_ownership,
    unit_dir_fn=_service_unit_directory,
    instances_fn=app_server_service_instances,
    run_systemctl_fn=_run_systemctl,
    status_fn=_service_status,
):
    """Quiesce every managed State/Pi writer before replacing the release."""
    if args.service_scope == "none":
        return
    validate_ownership_fn(args)
    scope = [] if args.service_scope == "system" else ["--user"]
    unit_dir = unit_dir_fn(args.service_scope)
    names = [name for name in ("coragent-web.service", "coragent.service") if (unit_dir / name).is_file()]
    if (unit_dir / "coragent@.service").is_file():
        names.extend(instances_fn(scope))
    for name in names:
        run_systemctl_fn(scope, "stop", name)
        # systemctl stop waits for the service cgroup, including Pi children.
        # Do not touch independent coragent-job units or their result directories.
        status = status_fn(scope, args.service_scope, name)
        if status["active"] not in {"inactive", "failed"}:
            raise RuntimeError(f"installation writer did not stop: {name} ({status['active']})")


def snapshot_active_release(root: Path) -> dict[str, object] | None:
    package_home = root
    current = package_home / "current"
    state = app_paths(root).install_state
    if not current.is_symlink() or not state.is_file():
        return None
    launchers = {
        name: os.readlink(root / name)
        for name in ("coragent", "coragent-web")
        if (root / name).is_symlink()
    }
    state_bytes = state.read_bytes()
    runtime_manifest: tuple[str, bytes] | None = None
    try:
        state_object = json.loads(state_bytes.decode("utf-8"))
        manifest_path = state_object.get("runtime_manifest") if isinstance(state_object, dict) else None
        if isinstance(manifest_path, str) and Path(manifest_path).is_file():
            runtime_manifest = (manifest_path, Path(manifest_path).read_bytes())
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        pass
    return {
        "current": os.readlink(current),
        "state": state_bytes,
        "launchers": launchers,
        "runtime_manifest": runtime_manifest,
    }


def _snapshot_file(path: Path) -> dict[str, object]:
    if path.is_symlink():
        return {"kind": "symlink", "target": os.readlink(path)}
    if path.is_file():
        return {
            "kind": "file",
            "content": path.read_bytes(),
            "mode": stat.S_IMODE(path.stat().st_mode),
        }
    if path.exists():
        raise RuntimeError(f"rollback target must be a regular file or absent: {path}")
    return {"kind": "absent"}


def snapshot_install_configuration(
    root: Path,
    args: argparse.Namespace,
    *,
    unit_dir_fn=_service_unit_directory,
    instances_fn=app_server_service_instances,
    status_fn=_service_status,
) -> dict[str, object]:
    """Capture installer-owned configuration before any install side effect."""
    layout = app_paths(root)
    snapshot_paths = [root / name for name in ("coragent", "current", "coragent-web", "uninstall.sh")]
    snapshot_paths += [
        layout.locator,
        layout.marker,
        layout.config_file,
        layout.credentials,
        layout.remote_config,
        layout.host_state / "server-id",
        layout.host_state / "link.json",
        layout.host_state / "host.token",
        layout.generated / "web/auth.token",
        layout.pi_config / "models.json",
        layout.pi_config / "auth.json",
        layout.generated / "secrets/service.env",
        layout.job_config,
        layout.generated / "configuration-status.json",
    ]
    snapshot_paths += [
        layout.state / "installation" / name
        for name in ("source-provenance.json", "job-environments.json", "job-readiness.json")
    ]
    generated_packs_root = layout.generated / "plugins"
    if generated_packs_root.is_dir() and not generated_packs_root.is_symlink():
        snapshot_paths += sorted(
            path for path in generated_packs_root.rglob("*") if path.is_file() and not path.is_symlink()
        )
    snapshot_paths += sorted(layout.plugins.glob("*.json"))
    paths = {str(path): _snapshot_file(path) for path in snapshot_paths}
    services: dict[str, object] = {}
    instances = []
    if getattr(args, "service_scope", "none") != "none":
        unit_dir = unit_dir_fn(args.service_scope)
        names = ["coragent.service", "coragent-web.service", "coragent@.service"]
        for name in names:
            unit_path = unit_dir / name
            services[str(unit_path)] = {
                "file": _snapshot_file(unit_path),
                "status": status_fn(
                    [] if args.service_scope == "system" else ["--user"],
                    args.service_scope,
                    name,
                ),
            }
        if (unit_dir / "coragent@.service").is_file():
            scope = [] if args.service_scope == "system" else ["--user"]
            instances = [status_fn(scope, args.service_scope, name) for name in instances_fn(scope)]
    releases_root = root / "releases"
    release_ids = (
        sorted(path.name for path in releases_root.iterdir() if path.is_dir() and not path.is_symlink())
        if releases_root.is_dir() and not releases_root.is_symlink()
        else []
    )
    package_home = root
    workspace_root = Path(args.workspace_root).expanduser().resolve()
    return {
        "files": paths,
        "services": services,
        "service_scope": getattr(args, "service_scope", "none"),
        "service_instances": instances,
        "package_selection": {
            "current": _snapshot_file(package_home / "current"),
            "state": _snapshot_file(app_paths(root).install_state),
        },
        "release_ids": release_ids,
        "workspace_root": {
            "path": str(workspace_root),
            "existed": workspace_root.exists(),
            "empty": workspace_root.is_dir() and not any(workspace_root.iterdir()),
        },
    }


def _restore_file(path: Path, snapshot: dict[str, object]) -> None:
    kind = snapshot.get("kind")
    if kind == "absent":
        if path.is_symlink() or path.is_file():
            path.unlink()
        elif path.exists():
            raise RuntimeError(f"rollback target is no longer a regular file: {path}")
        return
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if kind == "symlink":
        target = snapshot.get("target")
        if not isinstance(target, str):
            raise RuntimeError(f"rollback symlink target is invalid: {path}")
        temporary = path.parent / f".{path.name}.rollback.{os.getpid()}"
        temporary.unlink(missing_ok=True)
        temporary.symlink_to(target)
        os.replace(temporary, path)
        return
    if kind != "file" or not isinstance(snapshot.get("content"), bytes):
        raise RuntimeError(f"rollback file snapshot is invalid: {path}")
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.rollback.", dir=path.parent)
    temporary = Path(temporary_name)
    try:
        mode = snapshot.get("mode", 0o600)
        os.fchmod(descriptor, int(mode) if isinstance(mode, int) else 0o600)
        with os.fdopen(descriptor, "wb") as handle:
            descriptor = -1
            handle.write(snapshot["content"])
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if descriptor != -1:
            os.close(descriptor)
        temporary.unlink(missing_ok=True)


def _make_tree_removable(path: Path) -> None:
    """Restore owner write permissions before removing a read-only release tree."""
    if path.is_symlink() or not path.exists():
        return

    def visit(item: Path) -> None:
        if item.is_symlink() or not item.is_dir():
            return
        mode = stat.S_IMODE(item.lstat().st_mode)
        os.chmod(item, mode | stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR)
        for child in item.iterdir():
            visit(child)

    visit(path)


def restore_service_activation(snapshot, *, run_systemctl_fn=_run_systemctl):
    services = snapshot.get("services", {})
    if not services:
        return
    scope = [] if snapshot.get("service_scope") == "system" else ["--user"]
    run_systemctl_fn(scope, "daemon-reload")
    statuses = [row["status"] for row in services.values() if isinstance(row, dict) and isinstance(row.get("status"), dict)]
    statuses.extend(snapshot.get("service_instances", []))
    for status in statuses:
        name = status["name"]
        if "@." in name:
            continue
        enabled = status.get("enabled")
        if enabled in {"enabled", "enabled-runtime"}:
            run_systemctl_fn(scope, "enable", name)
        elif enabled in {"disabled", "masked"}:
            run_systemctl_fn(scope, "disable", name)
        if status.get("active") == "active":
            run_systemctl_fn(scope, "restart", name)
        elif status.get("active") in {"inactive", "failed"}:
            run_systemctl_fn(scope, "stop", name)


def restore_install_configuration(
    root: Path,
    snapshot: dict[str, object],
    *,
    activate_services: bool = True,
    restore_activation_fn=restore_service_activation,
) -> None:
    files = snapshot.get("files")
    if isinstance(files, dict):
        for raw_path, raw_snapshot in files.items():
            if isinstance(raw_path, str) and isinstance(raw_snapshot, dict):
                _restore_file(Path(raw_path), raw_snapshot)

    services = snapshot.get("services")
    if isinstance(services, dict) and services:
        for raw_path, raw_value in services.items():
            if isinstance(raw_path, str) and isinstance(raw_value, dict):
                file_snapshot = raw_value.get("file")
                if isinstance(file_snapshot, dict):
                    _restore_file(Path(raw_path), file_snapshot)

    release_ids = snapshot.get("release_ids")
    releases_root = root / "releases"
    if isinstance(release_ids, list) and releases_root.is_dir() and not releases_root.is_symlink():
        original = {item for item in release_ids if isinstance(item, str)}
        for path in releases_root.iterdir():
            if path.name in original or path.is_symlink() or not path.is_dir():
                continue
            _make_tree_removable(path)
            shutil.rmtree(path)

    layout = app_paths(root)
    # Revision bytes remain available to existing sessions; restore only selections.
    for selector in layout.plugins.glob("*.json"):
        if str(selector) not in files:
            selector.unlink()
    generated_packs_root = layout.generated / "plugins"
    if generated_packs_root.is_dir() and not generated_packs_root.is_symlink():
        recorded_files = set(files.keys()) if isinstance(files, dict) else set()
        for path in sorted(generated_packs_root.rglob("*"), reverse=True):
            if path.is_symlink():
                path.unlink()
            elif path.is_file() and str(path) not in recorded_files:
                path.unlink()
            elif path.is_dir() and not any(path.iterdir()):
                path.rmdir()

    package_selection = snapshot.get("package_selection")
    if isinstance(package_selection, dict):
        package_home = root
        for name in ("current", "state"):
            selection = package_selection.get(name)
            if isinstance(selection, dict):
                _restore_file((app_paths(root).install_state if name == "state" else package_home / name), selection)

    workspace = snapshot.get("workspace_root")
    if isinstance(workspace, dict) and workspace.get("existed") is False:
        path_value = workspace.get("path")
        if isinstance(path_value, str):
            path = Path(path_value)
            if path.is_dir() and not path.is_symlink() and not any(path.iterdir()):
                path.rmdir()
    if activate_services:
        restore_activation_fn(snapshot)


def restore_active_release(root: Path, snapshot: dict[str, object] | None) -> None:
    if not snapshot:
        return
    package_home = root
    current = package_home / "current"
    target = snapshot.get("current")
    if isinstance(target, str):
        temporary = package_home / f".current.rollback.{os.getpid()}"
        temporary.unlink(missing_ok=True)
        temporary.symlink_to(target)
        os.replace(temporary, current)
    state = snapshot.get("state")
    if isinstance(state, bytes):
        install_state = app_paths(root).install_state
        install_state.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        descriptor, temporary_name = tempfile.mkstemp(prefix=".install-state.rollback.", dir=install_state.parent)
        temporary = Path(temporary_name)
        try:
            os.fchmod(descriptor, 0o600)
            with os.fdopen(descriptor, "wb") as handle:
                descriptor = -1
                handle.write(state)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, install_state)
        finally:
            if descriptor != -1:
                os.close(descriptor)
            temporary.unlink(missing_ok=True)
    launchers = snapshot.get("launchers")
    if isinstance(launchers, dict):
        for name, target in launchers.items():
            if not isinstance(name, str) or not isinstance(target, str):
                continue
            path = root / name
            temporary = path.parent / f".{path.name}.rollback.{os.getpid()}"
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            temporary.unlink(missing_ok=True)
            temporary.symlink_to(target)
            os.replace(temporary, path)
    runtime_manifest = snapshot.get("runtime_manifest")
    if (
        isinstance(runtime_manifest, tuple)
        and len(runtime_manifest) == 2
        and isinstance(runtime_manifest[0], str)
        and isinstance(runtime_manifest[1], bytes)
    ):
        manifest_path = Path(runtime_manifest[0])
        if manifest_path.parent.is_dir():
            descriptor, temporary_name = tempfile.mkstemp(
                prefix=f".{manifest_path.name}.rollback.", dir=manifest_path.parent
            )
            temporary = Path(temporary_name)
            try:
                os.fchmod(descriptor, 0o600)
                with os.fdopen(descriptor, "wb") as handle:
                    descriptor = -1
                    handle.write(runtime_manifest[1])
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temporary, manifest_path)
            finally:
                if descriptor != -1:
                    os.close(descriptor)
                temporary.unlink(missing_ok=True)
