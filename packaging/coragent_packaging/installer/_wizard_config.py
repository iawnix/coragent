"""Option validation, configuration writers, Pi runtime binding, and Link enrollment."""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import pwd
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import tomllib
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

from research_agent.bootstrap.layout import paths as app_paths

from coragent_packaging.installer import _job_install
from coragent_packaging.installer._installation_metadata import read_workspace_root, write_workspace_root
from coragent_packaging.installer._wizard_logging import (
    ROOT,
    _ensure_private_directory,
    _write_private_config_bytes,
    _write_private_text,
)
from coragent_packaging.installer.install_from_github import validate_commit, validate_ref, validate_repo
from coragent_packaging.installer.link_relay_discovery import discover_link_relay
from coragent_packaging.manifests._component_release import validate_install_root

WEB_TOKEN_PATTERN = re.compile(r"^[A-Za-z0-9_-]{8,100}$")
SERVICE_CONFIG_SCHEMA = "coragent-service/1"
REMOTE_HOST_CONFIG_SCHEMA = "coragent-remote-host/1"
PI_AGENT_CONFIG_FILES = ("models.json", "auth.json")
PI_AGENT_CONFIG_MAX_BYTES = 2 * 1024 * 1024
DEFAULT_SERVICE_SCOPE = "user"


def _load_existing_remote_host_defaults(args: argparse.Namespace, root: Path) -> None:
    if args.remote_host is not None or any(
        (args.remote_host_socket, args.remote_proxy_path, args.ssh_config, *(args.ssh_option or []))
    ):
        return
    document = app_paths(root).configuration.read(required=False).get("remote_host", {})
    if isinstance(document, dict) and document.get("schema_version") == REMOTE_HOST_CONFIG_SCHEMA:
        args.remote_host = document.get("ssh_host")
        args.remote_host_socket = document.get("host_socket")
        args.remote_proxy_path = document.get("proxy_path")
        args.ssh_config = document.get("ssh_config")
        args.ssh_option = list(document.get("ssh_options", []))


def _existing_link_configuration(root: Path) -> tuple[str, str] | None:
    manifest = app_paths(root).state / "host/link.json"
    if not manifest.is_file() or manifest.is_symlink():
        return None
    try:
        value = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(value, dict) or value.get("schema_version") != "coragent-link/1":
        return None
    relay_url = value.get("relay_url")
    host_id = value.get("host_id")
    if not isinstance(relay_url, str) or not isinstance(host_id, str):
        return None
    return relay_url, host_id


def _discover_relay(args: argparse.Namespace, *, discover_fn=discover_link_relay) -> dict[str, str] | None:
    """Discover a local Relay without starting or mutating it."""
    cached = getattr(args, "_link_relay_discovery", None)
    if cached is not None:
        return cached
    discovered = discover_fn(getattr(args, "link_relay_root", None))
    args._link_relay_discovery = discovered
    return discovered


def _discover_relay_url(args: argparse.Namespace, *, discover_fn=discover_link_relay) -> str | None:
    discovered = _discover_relay(args, discover_fn=discover_fn)
    return discovered.get("relay_url") if discovered else None


def _link_host_enrolled_for_url(args: argparse.Namespace) -> bool:
    """Return whether this install already has a Host token for the Relay."""
    if args.phone_access != "link" or not isinstance(args.link_url, str):
        return False
    root = Path(args.install_root)
    existing = _existing_link_configuration(root)
    token_file = app_paths(root).state / "host/host.token"
    return token_file.is_file() and existing is not None and existing[0] == args.link_url.rstrip("/")


def _validate_link_url(value: object) -> str:
    if not isinstance(value, str) or not value or len(value) > 512:
        raise ValueError("--link-url must be a CoRAgent Link Relay origin")
    try:
        parsed = urllib.parse.urlsplit(value)
        _ = parsed.port
    except ValueError as exc:
        raise ValueError("--link-url must be a CoRAgent Link Relay origin") from exc
    loopback = parsed.hostname in {"127.0.0.1", "::1", "localhost"}
    if not parsed.hostname or (parsed.scheme != "https" and not (loopback and parsed.scheme == "http")):
        raise ValueError("--link-url must use HTTPS except on loopback")
    if parsed.username or parsed.password or parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
        raise ValueError("--link-url must contain only scheme, host, and port")
    return value.rstrip("/")


def _validate_workspace_root(value: object, install_root: Path) -> Path:
    requested = Path(value).expanduser() if isinstance(value, str) and value else app_paths(install_root).workspace_root
    if not requested.is_absolute():
        raise ValueError("--workspace-root must be absolute")
    if requested.is_symlink():
        raise ValueError("--workspace-root cannot be a symbolic link")
    resolved = requested.resolve()
    install = install_root.resolve()
    home = Path.home().resolve()
    if (
        resolved.parent == Path("/")
        or resolved == home
        or resolved in home.parents
        or resolved == install
        or resolved in install.parents
    ):
        raise ValueError("--workspace-root must be a dedicated directory")
    for protected in (app_paths(install).config, app_paths(install).state, install / "runtimes", install / "releases"):
        if resolved == protected or protected in resolved.parents:
            raise ValueError("--workspace-root cannot be inside installation control or runtime state")
    if resolved.exists() and not resolved.is_dir():
        raise ValueError("--workspace-root must be a directory")
    return resolved


def _read_config_input(source_value, *, kind):
    source = Path(source_value).expanduser()
    if not source.is_absolute() or source.is_symlink() or not source.is_file():
        raise ValueError(f"--{kind}-config must be an existing absolute regular file")
    raw = source.read_bytes()
    if len(raw) > 2 * 1024 * 1024:
        raise ValueError("configuration is too large")
    try:
        return tomllib.loads(raw.decode("utf-8"))
    except (UnicodeError, tomllib.TOMLDecodeError) as error:
        raise ValueError(f"invalid {kind} TOML configuration") from error


def _validate_job_config(parsed: dict[str, object], args) -> dict:
    """Validate the shared environment shape before installing it."""
    # Import the same public contract as Job Manager and the Skill helper.
    spec = importlib.util.spec_from_file_location(
        "research_agent_job_config", ROOT / "backend/src/research_agent/jobs/config_contract.py"
    )
    contract = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(contract)
    contract.validate_job_config(parsed)
    # Bootstrap must work before jsonschema/packaging are installed. Full
    # catalog and dependency validation runs in the prepared Host interpreter.
    from coragent_packaging.installer import _plugins
    from research_agent.foundation.plugins import discover_plugins

    with _plugins.resolve_preview_plugin_dirs(
        getattr(args, "plugin", None),
        install_root=args.install_root,
        source_root=getattr(args, "source_root", None),
    ) as directories:
        catalogs = [
            json.loads(path.read_text())
            for plugin in discover_plugins(plugin_dirs=directories, strict=False)
            for path in plugin["execution"]
        ]
        return contract.validate_catalog_bindings(parsed, catalogs)


def validate_options(args: argparse.Namespace, *, discover_fn=discover_link_relay) -> None:
    validate_repo(args.coragent_repo)
    validate_ref(args.coragent_ref)
    if args.coragent_commit:
        validate_commit(args.coragent_commit)
    if not args.install_root:
        raise ValueError("--install-root is required in non-interactive mode")
    args.install_root = str(validate_install_root(Path(args.install_root)))
    if not 1 <= args.job_check_timeout <= 3600:
        raise ValueError("--job-check-timeout must be between 1 and 3600 seconds")
    if args.package_archive and not args.package_manifest:
        raise ValueError("--package-archive requires --package-manifest")
    for filename in (args.package_manifest, args.package_archive):
        if filename and (not Path(filename).expanduser().is_file() or Path(filename).expanduser().is_symlink()):
            raise ValueError("package inputs must be existing regular files")
    _load_existing_remote_host_defaults(args, Path(args.install_root))
    if args.job_config:
        source = Path(args.job_config).expanduser()
        if not source.is_absolute() or source.is_symlink() or not source.is_file():
            raise ValueError("--job-config must be an existing absolute regular file")
        try:
            parsed_job = tomllib.loads(source.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
            raise ValueError(f"invalid job TOML configuration: {source}: {error}") from error
        _validate_job_config(
            _job_install.contract().configuration_document(_job_install.plan(args)["settings"])
            if args.job_profile
            else parsed_job,
            args,
        )
    else:
        layout = app_paths(args.install_root)
        execution = layout.configuration.read(required=False).get("execution")
        if execution is not None:
            _validate_job_config({"execution": layout.configuration.resolve_credentials(execution)}, args)
    if args.workspace_root is None:
        args.workspace_root = str(read_workspace_root(Path(args.install_root)))
    args.workspace_root = str(_validate_workspace_root(args.workspace_root, Path(args.install_root)))
    remote_values = (args.remote_host_socket, args.remote_proxy_path, args.ssh_config, *(args.ssh_option or []))
    if args.remote_host is None and any(value for value in remote_values):
        raise ValueError("--remote-host is required when SSH terminal options are supplied")
    if args.remote_host is not None:
        if not isinstance(args.remote_host, str) or not args.remote_host or args.remote_host.startswith("-"):
            raise ValueError("--remote-host must be a non-empty host name")
        for option, value in (
            ("--remote-host-socket", args.remote_host_socket),
            ("--remote-proxy-path", args.remote_proxy_path),
        ):
            if not isinstance(value, str) or not value.startswith("/"):
                raise ValueError(f"{option} must be an absolute path when --remote-host is used")
        if args.ssh_config is not None and (not isinstance(args.ssh_config, str) or not args.ssh_config.startswith("/")):
            raise ValueError("--ssh-config must be an absolute path")
        checked_values = (args.remote_host, args.remote_host_socket, args.remote_proxy_path, *(args.ssh_option or []))
        if any(not isinstance(value, str) or not value or any(char in value for char in "\x00\r\n") for value in checked_values):
            raise ValueError("remote terminal SSH options must not contain control characters")
        if args.ssh_config is not None and any(char in args.ssh_config for char in "\x00\r\n"):
            raise ValueError("remote terminal SSH options must not contain control characters")
    args.ssh_option = list(args.ssh_option or [])
    existing_link = _existing_link_configuration(Path(args.install_root))
    if args.phone_access is None:
        args.phone_access = "link" if existing_link is not None else "disabled"
    if args.link_url is None and existing_link is not None:
        args.link_url = existing_link[0]
    if args.with_web is None:
        args.with_web = True
    if args.web_auth_token is not None:
        if not args.with_web:
            raise ValueError("--web-auth-token requires --with-web")
        if WEB_TOKEN_PATTERN.fullmatch(args.web_auth_token) is None:
            raise ValueError("--web-auth-token must contain 8 to 100 URL-safe characters")
    if not args.with_web and args.web_port is not None:
        raise ValueError("--web-port requires --with-web")
    if args.with_web:
        if args.web_port is None:
            args.web_port = 8766
        if not 1 <= args.web_port <= 65535:
            raise ValueError("--web-port must be between 1 and 65535")
        if (
            not isinstance(args.web_host, str)
            or not args.web_host.strip()
            or len(args.web_host) > 255
            or any(ord(c) < 32 or c.isspace() for c in args.web_host)
        ):
            raise ValueError("--web-host must be a non-empty address")
        loopback = args.web_host in {"127.0.0.1", "::1", "localhost"}
        if not loopback and not args.allow_remote:
            raise ValueError("non-loopback --web-host requires --allow-remote")
        if args.web_auth_token_file:
            token_path = Path(args.web_auth_token_file).expanduser()
            root = Path(args.install_root).resolve()
            allowed_roots = {app_paths(root).state.resolve(), app_paths(root).generated.resolve()}
            resolved_parents = set(token_path.resolve().parents)
            if not token_path.is_absolute() or token_path.is_symlink() or not (allowed_roots & resolved_parents):
                raise ValueError("--web-auth-token-file must be an absolute path inside the local state or generated directory")
    elif args.allow_remote:
        raise ValueError("--allow-remote requires --with-web")
    args.service_scope = args.service_scope or DEFAULT_SERVICE_SCOPE
    if args.service_scope == "none" and (args.enable_services or args.start_services):
        raise ValueError("--enable-services and --start-services require a service scope")
    if args.service_scope != "none":
        # A normal installation must leave coragent with a usable Host.
        args.enable_services = True
        args.start_services = True
    if args.service_scope == "system" and os.geteuid() != 0:
        raise ValueError("system services require root; choose --service-scope user")
    if args.service_scope == "system":
        if not args.service_user or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]{0,63}", args.service_user):
            raise ValueError("--service-user is required for system services")
        try:
            service_account = pwd.getpwnam(args.service_user)
        except KeyError as exc:
            raise ValueError(f"service user does not exist: {args.service_user}") from exc
        install_path = Path(args.install_root).resolve()
        service_home = Path(service_account.pw_dir).resolve()
        if service_home == Path("/") or service_home in install_path.parents or install_path == service_home:
            if service_account.pw_uid != os.getuid():
                raise ValueError("system service installation under another user's home is not supported; use /opt or /var/lib")
    if args.service_scope == "user" and args.service_user:
        current_user = pwd.getpwuid(os.getuid()).pw_name
        if args.service_user != current_user:
            raise ValueError("--service-user is only supported with --service-scope system")
    if args.phone_access == "link":
        if not args.link_url:
            args.link_url = _discover_relay_url(args, discover_fn=discover_fn)
        args.link_url = _validate_link_url(args.link_url)
        if args.link_enrollment_url:
            args.link_enrollment_url = _validate_link_url(args.link_enrollment_url)
        token_file = app_paths(Path(args.install_root)).state / "host/host.token"
        enrolled_for_url = token_file.is_file() and existing_link is not None and existing_link[0] == args.link_url
        if not enrolled_for_url and not args.link_enrollment_code and not getattr(args, "_defer_link_enrollment", False):
            raise ValueError("--link-enrollment-code is required when enrolling a new CoRAgent Host")
    elif args.link_url or args.link_enrollment_code or args.link_enrollment_url:
        raise ValueError("Link Relay options require --phone-access link")
    if args.service_scope != "none" and shutil.which("systemctl") is None:
        raise ValueError("the managed App Server Host requires systemctl; install on a systemd host or use an explicit staging scope")


def configure_workspace_root(args: argparse.Namespace) -> dict[str, str]:
    root = Path(args.install_root).resolve()
    requested = Path(args.workspace_root)
    if requested.is_symlink():
        raise ValueError(f"workspace root cannot be a symbolic link: {requested}")
    workspace_root = requested.resolve()
    workspace_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not workspace_root.is_dir():
        raise ValueError(f"workspace root is not a directory: {workspace_root}")
    workspace_root.chmod(0o700)
    catalog_directory = workspace_root / ".coragent-catalog"
    if catalog_directory.is_symlink():
        raise ValueError("workspace catalog cannot be a symbolic link")
    catalog_directory.mkdir(mode=0o700, exist_ok=True)
    config = write_workspace_root(root, workspace_root)
    return {"status": "configured", "path": str(config), "workspace_root": str(workspace_root)}


def configure_service_runtime(args: argparse.Namespace) -> dict[str, str | None]:
    """Persist the service scope and socket runtime selected by the installer."""
    root = Path(args.install_root).resolve()
    scope = args.service_scope or "none"
    if scope == "none":
        runtime_dir: str | None = None
    elif scope == "system":
        runtime_dir = "/run/coragent"
    else:
        service_user = getattr(args, "service_user", None) or pwd.getpwuid(os.getuid()).pw_name
        service_uid = pwd.getpwnam(service_user).pw_uid
        runtime_parent = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{service_uid}"
        runtime_dir = str(Path(runtime_parent) / "coragent")
    document = {
        "schema_version": SERVICE_CONFIG_SCHEMA,
        "scope": scope,
        "runtime_dir": runtime_dir,
    }
    if args.service_user:
        document["user"] = args.service_user
    from research_agent.bootstrap.layout import paths

    destination = paths(root).update_config(service=document)
    return {"status": "configured", "path": str(destination), "scope": scope, "runtime_dir": runtime_dir}


def configure_remote_host(args: argparse.Namespace) -> dict[str, object]:
    """Persist the optional terminal connection in the authoritative document."""
    from coragent_packaging.installer._configuration import commit_sections

    layout = app_paths(args.install_root)
    if args.remote_host is None:
        commit_sections(args.install_root, remote_host=None).materialize()
        return {"status": "disabled", "path": str(layout.remote_config)}
    document = {
        "schema_version": REMOTE_HOST_CONFIG_SCHEMA,
        "ssh_host": args.remote_host,
        "host_socket": args.remote_host_socket,
        "proxy_path": args.remote_proxy_path,
        "ssh_options": list(args.ssh_option or []),
    }
    if args.ssh_config:
        document["ssh_config"] = args.ssh_config
    commit_sections(args.install_root, remote_host=document).materialize()
    return {"status": "configured", "path": str(layout.remote_config), "ssh_host": args.remote_host}


def _write_job_readiness(root: Path, result: dict) -> None:
    record = app_paths(root).state / "installation/job-readiness.json"
    _write_private_config_bytes((json.dumps(result, indent=2) + "\n").encode(), record)


def verify_job_bindings(args, installed, backend_configs):
    """Probe with the installed control runtime, after extension installation."""
    if getattr(args, "_prepared_job_plan", None) is not None:
        _job_install.verify_publication(
            args._prepared_job_plan,
            installed["runtime"]["python_executable"],
            timeout=args.job_check_timeout,
        )
        return
    job = backend_configs.get("job", {})
    if job.get("status") == "not_configured":
        return
    python = installed.get("runtime", {}).get("python_executable")
    if not python:
        raise RuntimeError("environment verification requires the installed Python runtime")
    environment = {
        **os.environ,
        "CORAGENT_INSTALL_ROOT": str(Path(args.install_root).expanduser().resolve()),
        "CORAGENT_PACKAGE_ROOT": str(Path(installed["package_root"]) / "agent"),
    }
    completed = subprocess.run(
        [python, "-m", "research_agent.application.environment_check", "--config", job["path"]],
        env=environment,
        text=True,
        capture_output=True,
        check=False,
    )
    if completed.returncode:
        raise RuntimeError("job environment verification failed: " + completed.stderr.strip())
    job["readiness"] = json.loads(completed.stdout)
    _write_job_readiness(Path(args.install_root), job)


def _job_config_bytes(config: dict) -> bytes:
    from research_agent.configuration.configuration import toml_text

    return toml_text(config).encode()


def configure_backend_configs(args: argparse.Namespace) -> dict[str, dict[str, str]]:
    """Import explicit execution configuration; plugin settings live in config.toml."""
    from coragent_packaging.installer._configuration import commit_sections

    root = Path(args.install_root).expanduser().resolve()
    layout = app_paths(root)
    document = layout.configuration.read(required=False)
    job_input = getattr(args, "job_config", None)
    updates = {"execution": _read_config_input(job_input, kind="job")["execution"]} if job_input else {}
    candidate = {**document, **updates}
    readiness = _validate_job_config({"execution": candidate["execution"]}, args) if "execution" in candidate else None
    commit_sections(root, **updates).materialize()
    result = {
        "job": {
            "status": ("configured" if job_input else "preserved") if "execution" in candidate else "not_configured",
            "path": str(layout.job_config),
        }
    }
    if readiness is not None:
        result["job"].update(sha256=hashlib.sha256(layout.job_config.read_bytes()).hexdigest(), readiness=readiness)
        _write_job_readiness(root, result["job"])
    return result


def active_suite_root(root: Path) -> Path:
    """Resolve the sole selected immutable application release."""
    current = root / "current"
    if not current.is_symlink():
        raise RuntimeError("no selected application release")
    selected = current.resolve(strict=True)
    if selected.parent != root / "releases" or not (selected / "agent").is_dir():
        raise RuntimeError("selected release escapes the application store")
    return selected


def bind_pi_runtime_node_modules(root: Path, source: Path) -> None:
    """Expose Pi's dependencies to TypeScript loaded from the CoRAgent release.

    The published CoRAgent archive intentionally omits a second ``node_modules``
    tree. Pi's source resolver loads CoRAgent Agent Runtime files from the selected
    release, so Node's normal upward package lookup must have a release-local
    link to the exact pinned Pi dependency tree.
    """
    package_root = active_suite_root(root) / "agent"
    link = package_root / "node_modules"
    runtime_modules = source / "node_modules"
    if link.exists() or link.is_symlink():
        if link.is_symlink() and link.resolve() == runtime_modules.resolve():
            return
        raise RuntimeError(f"CoRAgent release node_modules path is already occupied: {link}")
    original_mode = stat.S_IMODE(package_root.stat().st_mode)
    try:
        package_root.chmod(original_mode | 0o700)
        link.symlink_to(os.path.relpath(runtime_modules, package_root), target_is_directory=True)
    finally:
        package_root.chmod(original_mode)


def prepare_app_server_runtime(
    root: Path,
    *,
    suite_root: Path | None = None,
    bind: bool = True,
    bind_fn=bind_pi_runtime_node_modules,
) -> Path:
    suite_root = suite_root or active_suite_root(root)
    installer = suite_root / "agent/packaging/coragent_packaging/pi/prepare.py"
    if installer.is_symlink() or not installer.is_file():
        raise RuntimeError(f"installed App Server runtime installer is unavailable: {installer}")
    completed = subprocess.run(
        [sys.executable, str(installer), "--install", str(root)],
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout).strip()
        raise RuntimeError(f"Pi App Server runtime installation failed: {detail}")
    # Prefer the pinned destination, which is deterministic even when npm or
    # git writes diagnostics after the helper's final stdout line.
    source: Path | None = None
    pin_path = suite_root / "agent/packaging/coragent_packaging/pi/source.json"
    try:
        pin = json.loads(pin_path.read_text(encoding="utf-8"))
        commit = pin.get("commit") if isinstance(pin, dict) else None
        if isinstance(commit, str) and commit:
            source = root / "runtimes/pi" / commit
    except (OSError, json.JSONDecodeError):
        pass
    if source is None or not source.is_dir():
        output_lines = [line.strip() for line in completed.stdout.splitlines() if line.strip()]
        candidates = [Path(line) for line in reversed(output_lines)]
        source = next((candidate for candidate in candidates if candidate.is_absolute() and candidate.is_dir()), None)
    if source is None or not source.is_absolute() or not source.is_dir():
        raise RuntimeError("Pi App Server runtime installer returned an invalid source path")
    if bind:
        bind_fn(root, source)
    return source


def ensure_host_identity(root: Path) -> Path:
    state = app_paths(root).state / "host"
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    state.chmod(0o700)
    identity = state / "server-id"
    if identity.is_symlink():
        raise RuntimeError(f"Host identity cannot be a symbolic link: {identity}")
    if identity.exists():
        value = identity.read_text(encoding="ascii").strip()
        if not re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}", value):
            raise RuntimeError(f"Host identity is invalid: {identity}")
        if stat.S_IMODE(identity.stat().st_mode) != 0o600:
            identity.chmod(0o600)
        return identity
    descriptor, temporary_name = tempfile.mkstemp(prefix=".server-id.", dir=state)
    temporary = Path(temporary_name)
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "w", encoding="ascii") as handle:
            descriptor = -1
            handle.write(str(uuid.uuid4()) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, identity)
    finally:
        if descriptor != -1:
            os.close(descriptor)
        temporary.unlink(missing_ok=True)
    return identity


def prepare_runtime_dirs(root: Path) -> None:
    layout = app_paths(root).initialize()
    for directory in (
        layout.cache,
        layout.runtime_home,
        layout.root / "runtimes",
        layout.pi_config,
        layout.state / "web",
        layout.generated / "web",
        layout.cache / "app-server-runtime",
        layout.host_state,
        layout.generated / "secrets",
    ):
        if directory.is_symlink() or (directory.exists() and not directory.is_dir()):
            raise RuntimeError(f"runtime path must be a physical directory: {directory}")
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        directory.chmod(0o700)
    ensure_host_identity(root)


def _pi_agent_open_flags(*, directory: bool = False) -> int:
    if not hasattr(os, "O_NOFOLLOW") or (directory and not hasattr(os, "O_DIRECTORY")):
        raise RuntimeError("secure Pi configuration import is unavailable on this platform")
    flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NONBLOCK", 0)
    return flags | (os.O_DIRECTORY if directory else 0)


def _read_pi_agent_configuration_directory(source_dir: Path, name: str) -> bytes | None:
    """Read a bounded config file from an explicit physical agent directory."""
    source = source_dir / name
    descriptors: list[int] = []
    try:
        try:
            current = os.open(source_dir, _pi_agent_open_flags(directory=True))
            descriptors.append(current)
            descriptor = os.open(name, _pi_agent_open_flags(), dir_fd=current)
            descriptors.append(descriptor)
        except FileNotFoundError:
            return None
        except OSError as error:
            raise RuntimeError(
                f"Pi agent configuration source must be a regular file in physical directories: {source}"
            ) from error

        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise RuntimeError(f"Pi agent configuration source must be a regular file: {source}")
        if info.st_size > PI_AGENT_CONFIG_MAX_BYTES:
            raise RuntimeError(f"Pi agent configuration source is too large: {source}")
        chunks: list[bytes] = []
        size = 0
        while size <= PI_AGENT_CONFIG_MAX_BYTES:
            chunk = os.read(descriptor, min(64 * 1024, PI_AGENT_CONFIG_MAX_BYTES + 1 - size))
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
        if size > PI_AGENT_CONFIG_MAX_BYTES:
            raise RuntimeError(f"Pi agent configuration source is too large: {source}")
        return b"".join(chunks)
    finally:
        for descriptor in reversed(descriptors):
            os.close(descriptor)


def provision_pi_agent_configuration(args: argparse.Namespace) -> dict[str, object]:
    """Seed installation-local Pi state without replacing an existing setup."""
    root = Path(args.install_root).expanduser().resolve()
    service_user = args.service_user if args.service_scope == "system" else pwd.getpwuid(os.getuid()).pw_name
    _account = pwd.getpwnam(service_user)
    configured_source = getattr(args, "agent_config_dir", None)
    if not configured_source:
        return {
            "status": "configured" if app_paths(root).configuration.read(required=False).get("models") else "not_configured",
            "directory": str(app_paths(root).pi_config),
            "source": str(app_paths(root).config_file),
            "files": {},
        }
    source_dir = Path(configured_source).expanduser()
    if source_dir.is_symlink() or not source_dir.is_dir():
        raise RuntimeError(
            f"Pi agent configuration directory must be a physical directory in physical directories: {source_dir}"
        )
    source_dir = source_dir.resolve()
    destination_dir = app_paths(root).pi_config
    _ensure_private_directory(destination_dir)
    from coragent_packaging.installer._configuration import commit_sections

    layout = app_paths(root)
    document = layout.configuration.read(required=False)
    credentials = layout.configuration.credentials()
    files: dict[str, str] = {}
    for name in PI_AGENT_CONFIG_FILES:
        existing = document.get("models") if name == "models.json" else credentials.get("models")
        if existing:
            files[name] = "preserved"
            continue
        raw = _read_pi_agent_configuration_directory(source_dir, name)
        if raw is None:
            files[name] = "not_configured"
            continue
        value = json.loads(raw)
        if name == "models.json":
            commit_sections(root, models=value)
            credentials = layout.configuration.credentials()
        else:
            credentials["models"] = value
            _write_private_config_bytes((json.dumps(credentials, indent=2) + "\n").encode(), layout.credentials)
        files[name] = "imported"
    layout.materialize()

    configured = [status for status in files.values() if status != "not_configured"]
    if not configured:
        status = "not_configured"
    elif "imported" in configured:
        status = "imported"
    else:
        status = "preserved"
    return {
        "status": status,
        "directory": str(destination_dir),
        "source": str(source_dir),
        "files": files,
    }


def _redeem_link_enrollment(relay_url: str, code: str, host_id: str) -> dict[str, object]:
    payload = json.dumps({"code": code, "hostId": host_id, "name": "CoRAgent Host"}, separators=(",", ":")).encode("utf-8")
    request = urllib.request.Request(
        urllib.parse.urljoin(relay_url + "/", "v1/enrollments/redeem"),
        data=payload,
        method="POST",
        headers={"Content-Type": "application/json", "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            raw = response.read(64 * 1024 + 1)
    except urllib.error.HTTPError as exc:
        try:
            detail = json.loads(exc.read(16 * 1024)).get("message", exc.reason)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, AttributeError):
            detail = exc.reason
        raise RuntimeError(f"CoRAgent Link Relay rejected Host enrollment ({exc.code}): {detail}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise RuntimeError(f"could not reach CoRAgent Link Relay at {relay_url}: {exc}") from exc
    if len(raw) > 64 * 1024:
        raise RuntimeError("CoRAgent Link Relay enrollment response is too large")
    try:
        value = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RuntimeError("CoRAgent Link Relay returned invalid enrollment JSON") from exc
    if not isinstance(value, dict):
        raise RuntimeError("CoRAgent Link Relay enrollment response must be an object")
    return value


def configure_phone_connection(
    args: argparse.Namespace,
    *,
    redeem=_redeem_link_enrollment,
) -> dict[str, object]:
    """Enroll the installation Host and write its private CoRAgent Link files."""
    root = Path(args.install_root).resolve()
    state = app_paths(root).state / "host"
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    state.chmod(0o700)
    manifest = state / "link.json"
    token_file = state / "host.token"
    if args.phone_access == "disabled":
        manifest.unlink(missing_ok=True)
        token_file.unlink(missing_ok=True)
        return {
            "status": "disabled",
            "manifest": str(manifest),
            "relay_url": None,
            "protocol": "coragent-link.v1",
            "tool_access": "same_as_terminal",
        }

    identity = ensure_host_identity(root)
    host_id = identity.read_text(encoding="ascii").strip()
    existing = _existing_link_configuration(root)
    if args.link_enrollment_code:
        enrollment_url = getattr(args, "link_enrollment_url", None) or args.link_url
        enrollment = redeem(enrollment_url, args.link_enrollment_code, host_id)
        if enrollment.get("hostId") != host_id or enrollment.get("protocol") != "coragent-link.v1":
            raise RuntimeError("CoRAgent Link Relay returned a mismatched Host enrollment")
        host_token = enrollment.get("hostToken")
        if not isinstance(host_token, str) or re.fullmatch(r"cah_[A-Za-z0-9_-]{40,80}", host_token) is None:
            raise RuntimeError("CoRAgent Link Relay returned an invalid Host token")
        _write_private_text(token_file, host_token + "\n")
    elif not token_file.is_file() or existing is None or existing[0] != args.link_url:
        raise RuntimeError("a Host enrollment code is required for this CoRAgent Link Relay")

    payload = {
        "schema_version": "coragent-link/1",
        "protocol": "coragent-link.v1",
        "relay_url": args.link_url,
        "host_id": host_id,
    }
    _write_private_text(manifest, json.dumps(payload, indent=2, sort_keys=True) + "\n")
    return {
        "status": "configured",
        "manifest": str(manifest),
        "relay_url": args.link_url,
        "host_id": host_id,
        "protocol": "coragent-link.v1",
        "tool_access": "same_as_terminal",
    }
