"""Installation resolution, workspace setup, and process environment configuration."""

from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
import tomllib
from dataclasses import replace
from pathlib import Path
from urllib.parse import urlsplit

from research_agent.bootstrap.env import DISABLE_REEXEC, ENV_OVERRIDE, PACKAGE_ROOT_OVERRIDE
from research_agent.bootstrap.layout import paths
from research_agent.foundation.protocol import WORKSPACE_ID_PATTERN

from ._launcher_types import (
    CoRAgentHostError,
    Installation,
    LaunchRequest,
    PACKAGE_NAME,
    PROXY_SCHEMES,
    PROXY_VARIABLES,
    REMOTE_ENVIRONMENT_ENV,
    REMOTE_HOST_CONFIG_SCHEMA,
    SERVICE_CONFIG_SCHEMA,
    SUITE_PACKAGE_NAME,
    SUITE_SCHEMA_VERSIONS,
)

app_paths = paths


def resolve_installation(package_root: str | Path, install_root: str | Path) -> Installation:
    requested_install = Path(install_root).expanduser()
    if requested_install.is_symlink():
        raise CoRAgentHostError(f"installation root cannot be a symbolic link: {requested_install}")
    if not requested_install.is_dir():
        raise CoRAgentHostError(f"installation root is not a directory: {requested_install}")
    root = requested_install.resolve()
    expected_agent = Path(package_root).expanduser().resolve()
    layout = paths(root)
    layout.read_config()
    layout.materialize()
    if (root / ".pi").exists() or (root / ".agents").exists():
        raise CoRAgentHostError("old installation layout is unsupported; install a fresh release")
    package_home = root
    releases_root = package_home / "releases"
    current = package_home / "current"
    if not current.is_symlink():
        raise CoRAgentHostError(
            f"no selected CoRAgent Package release: {current}\n"
            "CoRAgent: install a validated package before starting a research workspace"
        )
    try:
        suite_root = current.resolve(strict=True)
        releases = releases_root.resolve(strict=True)
    except OSError as exc:
        raise CoRAgentHostError(f"selected CoRAgent Package is unavailable: {current}: {exc}") from exc
    if suite_root.parent != releases:
        raise CoRAgentHostError(f"selected CoRAgent Package escaped the release store: {suite_root}")
    selected_agent = suite_root / "agent"
    if selected_agent.is_symlink() or not selected_agent.is_dir():
        raise CoRAgentHostError(f"selected CoRAgent Package has no regular Agent component: {selected_agent}")
    selected_agent_resolved = selected_agent.resolve()
    if selected_agent_resolved != expected_agent:
        raise CoRAgentHostError(
            "launcher Agent does not match the selected CoRAgent Package: "
            f"launcher={expected_agent}; selected={selected_agent_resolved}. "
            "This usually means an old standalone Agent is still being invoked; "
            "close old sessions, reinstall the selected CoRAgent Package, "
            "then restart coragent.service."
        )
    _validate_suite_identity(suite_root, expected_agent)
    runtime_home = layout.runtime_home
    service_scope, host_runtime_dir = _configured_service(root)
    return Installation(
        root=root,
        package_root=expected_agent,
        workspaces_root=_configured_workspace_root(root),
        runtime_home=runtime_home,
        runtime_manifest=runtime_home / "env.json",
        env_root=layout.env_root,
        process_cache_root=app_paths(root).cache,
        job_config_default=app_paths(root).job_config,
        service_scope=service_scope,
        host_runtime_dir=host_runtime_dir,
        remote_host_config=paths(root).remote_config,
    )


def _configured_service(root: Path) -> tuple[str, Path | None]:
    from research_agent.configuration.configuration import SERVICE_CONFIG_KEYS

    path = paths(root).marker
    value = paths(root).read_config().get("service")
    if value is None:
        return "user", None
    if not isinstance(value, dict) or set(value) - SERVICE_CONFIG_KEYS:
        raise CoRAgentHostError(f"service configuration is invalid: {path}")
    if value.get("schema_version", SERVICE_CONFIG_SCHEMA) != SERVICE_CONFIG_SCHEMA:
        raise CoRAgentHostError(f"service configuration is invalid: {path}")
    scope = value.get("scope")
    runtime_value = value.get("runtime_dir")
    if scope not in {"none", "user", "system"}:
        raise CoRAgentHostError(f"service configuration is invalid: {path}")
    if scope == "none":
        if runtime_value is not None:
            raise CoRAgentHostError(f"service configuration is invalid: {path}")
        return scope, None
    if not isinstance(runtime_value, str) or not runtime_value.startswith("/") or "\x00" in runtime_value:
        raise CoRAgentHostError(f"service configuration is invalid: {path}")
    runtime_dir = Path(runtime_value)
    if runtime_dir == Path("/") or runtime_dir.is_symlink():
        raise CoRAgentHostError(f"service runtime directory is invalid: {runtime_dir}")
    return scope, runtime_dir


def _configured_remote_host(path: Path) -> dict[str, object] | None:
    """Read the optional owner-only SSH terminal profile."""
    if not path.exists() and not path.is_symlink():
        return None
    if path.is_symlink() or not path.is_file():
        raise CoRAgentHostError(f"remote Host configuration is unsafe: {path}")
    info = path.stat()
    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
        raise CoRAgentHostError(f"remote Host configuration must be owner-only: {path}")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CoRAgentHostError(f"remote Host configuration is invalid: {path}: {exc}") from exc
    expected = {"schema_version", "ssh_host", "host_socket", "proxy_path", "ssh_config", "ssh_options"}
    if not isinstance(value, dict) or set(value) != expected or value.get("schema_version") != REMOTE_HOST_CONFIG_SCHEMA:
        raise CoRAgentHostError(f"remote Host configuration is invalid: {path}")
    ssh_host = value.get("ssh_host")
    host_socket = value.get("host_socket")
    proxy_path = value.get("proxy_path")
    ssh_config = value.get("ssh_config")
    ssh_options = value.get("ssh_options")
    if (
        not isinstance(ssh_host, str)
        or not ssh_host
        or ssh_host.startswith("-")
        or not isinstance(host_socket, str)
        or not host_socket.startswith("/")
        or not isinstance(proxy_path, str)
        or not proxy_path.startswith("/")
        or (ssh_config is not None and (not isinstance(ssh_config, str) or not ssh_config.startswith("/")))
        or not isinstance(ssh_options, list)
        or any(not isinstance(item, str) or not item or any(char in item for char in "\x00\r\n") for item in ssh_options)
        or any(char in item for item in (ssh_host, host_socket, proxy_path, ssh_config or "") for char in "\x00\r\n")
    ):
        raise CoRAgentHostError(f"remote Host configuration is invalid: {path}")
    return {
        "remote_host": ssh_host,
        "remote_host_socket": host_socket,
        "remote_proxy_path": proxy_path,
        "ssh_config": ssh_config,
        "ssh_options": tuple(ssh_options),
    }


def resolve_remote_terminal_request(installation: Installation, request: LaunchRequest) -> LaunchRequest:
    """Apply the installation profile, while letting explicit CLI values win."""
    configured = _configured_remote_host(installation.remote_host_config) if installation.remote_host_config else None
    if not configured:
        return request
    values = {}
    for key, value in configured.items():
        selected = getattr(request, key)
        values[key] = selected if selected not in (None, "", ()) else value
    if request.ssh_options:
        values["ssh_options"] = request.ssh_options
    return replace(request, **values)


def _configured_workspace_root(root: Path) -> Path:
    value = str(paths(root).workspace_root)
    requested = Path(value).expanduser()
    if not requested.is_absolute() or requested.is_symlink():
        raise CoRAgentHostError(f"configured workspace root must be an absolute physical path: {requested}")
    resolved = requested.resolve()
    home = Path.home().resolve()
    if (
        resolved.parent == Path("/")
        or resolved == home
        or resolved in home.parents
        or resolved == root
        or resolved in root.parents
    ):
        raise CoRAgentHostError(f"configured workspace root must be a dedicated directory: {resolved}")
    for protected in (app_paths(root).generated, paths(root).state, root / "runtimes", root / "releases"):
        if resolved == protected or protected in resolved.parents:
            raise CoRAgentHostError(f"configured workspace root overlaps installation state: {resolved}")
    return resolved


def _validate_suite_identity(suite_root: Path, agent_root: Path) -> None:
    manifest_path = suite_root / ".coragent-package-release.json"
    package_path = agent_root / "package.json"
    for path, label in ((manifest_path, "Package manifest"), (package_path, "Agent package manifest")):
        if path.is_symlink() or not path.is_file():
            raise CoRAgentHostError(f"selected CoRAgent Package has no valid {label}: {path}")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        package = json.loads(package_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise CoRAgentHostError(f"selected CoRAgent Package metadata is invalid: {exc}") from exc
    suite_package = manifest.get("package") if isinstance(manifest, dict) else None
    components = manifest.get("components") if isinstance(manifest, dict) else None
    agent = components.get("agent") if isinstance(components, dict) else None
    if (
        not isinstance(manifest, dict)
        or set(manifest) != {"schema_version", "release_id", "package", "components", "archive", "created_at_utc"}
        or manifest.get("schema_version") not in SUITE_SCHEMA_VERSIONS
        or manifest.get("release_id") != suite_root.name
        or not isinstance(suite_package, dict)
        or suite_package.get("name") != SUITE_PACKAGE_NAME
        or not isinstance(agent, dict)
        or not isinstance(package, dict)
        or package.get("name") != PACKAGE_NAME
        or suite_package.get("version") != package.get("version")
        or agent.get("version") != package.get("version")
    ):
        raise CoRAgentHostError(f"selected CoRAgent Package identity is invalid: {suite_root}")


def configure_runtime_environment(installation: Installation) -> None:
    os.environ.pop(ENV_OVERRIDE, None)
    os.environ.pop(DISABLE_REEXEC, None)
    os.environ["CORAGENT_RUNTIME_HOME"] = str(installation.runtime_home)
    os.environ["CORAGENT_RUNTIME_MANIFEST"] = str(installation.runtime_manifest)
    os.environ["CORAGENT_ENV_ROOT"] = str(installation.env_root)


def normalize_proxy_environment() -> None:
    """Make inherited proxy variables acceptable to Node's Undici client.

    Undici requires an absolute proxy URL, while shell profiles commonly use
    ``host:port``. Normalize that shorthand and discard malformed values so a
    stale proxy setting cannot prevent Pi from starting at all.
    """
    for variable in PROXY_VARIABLES:
        value = os.environ.get(variable)
        if not value:
            continue
        normalized = value.strip()
        if "://" not in normalized:
            normalized = f"http://{normalized}"
        try:
            parsed = urlsplit(normalized)
            valid = (
                parsed.scheme.lower() in PROXY_SCHEMES
                and bool(parsed.hostname)
                and not any(character.isspace() for character in normalized)
            )
            if valid:
                # Accessing port validates malformed numeric ports as well.
                _ = parsed.port
        except ValueError:
            valid = False
        if valid:
            if normalized != value:
                os.environ[variable] = normalized
                print(f"CoRAgent: normalized {variable} to an HTTP proxy URL", file=sys.stderr)
        else:
            os.environ.pop(variable, None)
            print(f"CoRAgent: ignoring invalid {variable} proxy setting", file=sys.stderr)


def prepare_workspace(installation: Installation, workspace_name: str) -> Path:
    if not WORKSPACE_ID_PATTERN.fullmatch(workspace_name):
        raise CoRAgentHostError(
            f"invalid workspace name: {workspace_name}\n"
            "CoRAgent: use 1-80 letters, digits, dots, underscores, or hyphens; start with a letter or digit"
        )
    container = installation.workspaces_root
    if container.is_symlink():
        raise CoRAgentHostError(f"workspace container cannot be a symbolic link: {container}")
    container.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not container.is_dir():
        raise CoRAgentHostError(f"workspace container is not a directory: {container}")
    requested = container / workspace_name
    if requested.is_symlink():
        raise CoRAgentHostError(f"workspace cannot be a symbolic link: {requested}")
    if requested.exists() and not requested.is_dir():
        raise CoRAgentHostError(f"workspace path is not a directory: {requested}")
    requested.mkdir(mode=0o700, exist_ok=True)
    workspace = requested.resolve()
    if workspace.parent != container.resolve():
        raise CoRAgentHostError(f"resolved workspace escaped the installation workspace container: {workspace}")
    pi_root = workspace / ".pi"
    sessions = pi_root / "sessions"
    if pi_root.is_symlink() or sessions.is_symlink():
        raise CoRAgentHostError(f"workspace Pi state paths cannot be symbolic links: {workspace}")
    sessions.mkdir(parents=True, exist_ok=True, mode=0o700)
    pi_root.chmod(0o700)
    sessions.chmod(0o700)
    _configure_workspace_pi_settings(pi_root / "settings.json")
    return workspace


def resolve_existing_workspace(installation: Installation, workspace_name: str) -> Path:
    if not WORKSPACE_ID_PATTERN.fullmatch(workspace_name):
        raise CoRAgentHostError(f"invalid workspace name: {workspace_name}", exit_code=2)
    container = installation.workspaces_root
    requested = container / workspace_name
    if container.is_symlink() or requested.is_symlink() or not requested.is_dir():
        raise CoRAgentHostError(
            f"workspace is unavailable: {requested}\n"
            "Create it first with CoRAgent --workspace <name>.\n"
            "If this installation was upgraded unsuccessfully, rerun install.sh."
        )
    workspace = requested.resolve()
    if workspace.parent != container.resolve():
        raise CoRAgentHostError(f"resolved workspace escaped the installation workspace container: {workspace}")
    return workspace


def _configure_workspace_pi_settings(path: Path) -> None:
    if path.is_symlink():
        raise CoRAgentHostError(f"workspace Pi settings cannot be a symbolic link: {path}")
    try:
        settings = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except (OSError, json.JSONDecodeError) as exc:
        raise CoRAgentHostError(f"invalid workspace Pi settings: {path}: {exc}") from exc
    if not isinstance(settings, dict):
        raise CoRAgentHostError(f"workspace Pi settings must contain a JSON object: {path}")
    if settings.get("quietStartup") is True:
        return
    settings["quietStartup"] = True
    _atomic_write_json(path, settings)


def _atomic_write_json(path: Path, value: dict) -> None:
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(value, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _require_config_file(value: str, label: str) -> Path:
    path = Path(value).expanduser()
    if not path.is_absolute() or path.is_symlink() or not path.is_file() or not os.access(path, os.R_OK):
        raise CoRAgentHostError(f"invalid {label}: {path}")
    return path.resolve()


def configure_remote(installation: Installation) -> None:
    configured = os.environ.get("CORAGENT_JOB_CONFIG")
    if not configured and installation.job_config_default:
        status_path = installation.job_config_default.parent / "configuration-status.json"
        if status_path.is_file() and json.loads(status_path.read_text()).get("execution", {}).get("state") == "invalid":
            os.environ["CORAGENT_JOB_CONFIG"] = str(installation.job_config_default)
            os.environ.pop(REMOTE_ENVIRONMENT_ENV, None)
            os.environ["CORAGENT_REMOTE_DISPLAY_TARGET"] = "configuration error"
            print(
                "CoRAgent: execution configuration is invalid; new calculation operations are unavailable.",
                file=sys.stderr,
            )
            return
    if not configured:
        if installation.job_config_default and installation.job_config_default.is_file():
            configured = str(installation.job_config_default)
    if not configured:
        os.environ.pop("CORAGENT_JOB_CONFIG", None)
        os.environ.pop(REMOTE_ENVIRONMENT_ENV, None)
        os.environ["CORAGENT_REMOTE_DISPLAY_TARGET"] = "not configured"
        return
    path = Path(configured).expanduser()
    os.environ["CORAGENT_JOB_CONFIG"] = str(path)
    try:
        path = _require_config_file(configured, "CORAGENT_JOB_CONFIG")
        with path.open("rb") as handle:
            config = tomllib.load(handle)
        from research_agent.jobs import config_contract as contract

        config = contract.validate_job_config(config)
        environment_name = contract.default_target(config)
        environments = contract.configured_targets(config)
        environment = environments[environment_name]
        remote_name = (
            environment_name
            if environment["kind"] == "remote"
            else next((name for name, item in environments.items() if item["kind"] == "remote"), None)
        )
        if remote_name is None:
            os.environ.pop(REMOTE_ENVIRONMENT_ENV, None)
            os.environ["CORAGENT_JOB_CONFIG"] = str(path)
            os.environ["CORAGENT_REMOTE_DISPLAY_TARGET"] = "not configured"
            return
        environment = environments[remote_name]
        host = environment["ssh_host"]
        scheduler = environment.get("cluster_name", environment["executor"])
        scheduler = scheduler.title()
    except (OSError, TypeError, ValueError, CoRAgentHostError):
        os.environ.pop(REMOTE_ENVIRONMENT_ENV, None)
        os.environ["CORAGENT_REMOTE_DISPLAY_TARGET"] = "configuration error"
        print(
            "CoRAgent: execution configuration is invalid; new calculation operations are unavailable.",
            file=sys.stderr,
        )
        return
    os.environ["CORAGENT_JOB_CONFIG"] = str(path)
    os.environ[REMOTE_ENVIRONMENT_ENV] = remote_name
    os.environ["CORAGENT_REMOTE_DISPLAY_TARGET"] = f"{host} · {scheduler}"


def resolve_pi_source(installation: Installation) -> Path:
    """Resolve the installation-pinned Pi source for every Native client."""
    pin_path = installation.package_root / "packaging/coragent_packaging/pi/source.json"
    try:
        pin = json.loads(pin_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise CoRAgentHostError(f"cannot read the pinned Pi source descriptor: {pin_path}") from exc
    commit = pin.get("commit") if isinstance(pin, dict) else None
    if not isinstance(commit, str) or not commit:
        raise CoRAgentHostError(f"pinned Pi source descriptor has no commit: {pin_path}")
    source = (installation.root / "runtimes/pi" / commit).resolve()
    configured = os.environ.get("CORAGENT_PI_RUNTIME_ROOT")
    if configured and Path(configured).expanduser().resolve() != source:
        raise CoRAgentHostError("CORAGENT_PI_RUNTIME_ROOT is installation-managed and cannot be overridden")
    if not source.is_dir() or source.is_symlink():
        raise CoRAgentHostError(f"installed Pi Runtime is missing or invalid: {source}")
    return source


def configure_process_environment(installation: Installation, workspace: Path, workspace_name: str) -> None:
    os.environ[PACKAGE_ROOT_OVERRIDE] = str(installation.package_root)
    os.environ["CORAGENT_INSTALL_ROOT"] = str(installation.root)
    os.environ["CORAGENT_PLUGIN_CONFIG_ROOT"] = str(app_paths(installation.root).generated / "plugins")
    os.environ["CORAGENT_PLUGIN_DATA_ROOT"] = str(app_paths(installation.root).state / "plugins")
    os.environ["CORAGENT_CONFIG"] = str(paths(installation.root).config_file)
    os.environ["CORAGENT_CREDENTIALS_FILE"] = str(paths(installation.root).credentials)
    if installation.job_config_default:
        os.environ["CORAGENT_JOB_CONFIG_DEFAULT"] = str(installation.job_config_default)
    os.environ["CORAGENT_WORKSPACE_ROOT"] = str(workspace)
    os.environ["PI_CODING_AGENT_DIR"] = str(app_paths(installation.root).pi_config)
    # ``configure_remote`` runs before this function and may have validated a
    # caller-selected job profile. Preserve that path for the terminal and
    # Host instead of silently switching back to the installation default.
    if not os.environ.get("CORAGENT_JOB_CONFIG"):
        if installation.job_config_default and installation.job_config_default.is_file():
            os.environ["CORAGENT_JOB_CONFIG"] = str(installation.job_config_default)
        else:
            os.environ.pop("CORAGENT_JOB_CONFIG", None)
    python_cache = installation.process_cache_root / "python" / workspace_name
    pytest_cache = installation.process_cache_root / "pytest" / workspace_name
    for path in (installation.process_cache_root, python_cache.parent, pytest_cache.parent, python_cache, pytest_cache):
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        path.chmod(0o700)
    os.environ["PYTHONPYCACHEPREFIX"] = str(python_cache)
    # pytest exposes cache_dir as an ini option; ``--cache-dir`` was removed
    # from modern pytest and makes isolated runtime invocations fail before
    # the requested command is started.
    cache_option = f"-o cache_dir={pytest_cache}"
    existing = os.environ.get("PYTEST_ADDOPTS", "")
    os.environ["PYTEST_ADDOPTS"] = f"{existing} {cache_option}".strip()


def configure_host_process_environment(installation: Installation) -> None:
    """Configure the installation-wide environment used by the Host process."""
    os.environ[PACKAGE_ROOT_OVERRIDE] = str(installation.package_root)
    os.environ["CORAGENT_INSTALL_ROOT"] = str(installation.root)
    os.environ["CORAGENT_PLUGIN_CONFIG_ROOT"] = str(app_paths(installation.root).generated / "plugins")
    os.environ["CORAGENT_PLUGIN_DATA_ROOT"] = str(app_paths(installation.root).state / "plugins")
    os.environ["CORAGENT_CONFIG"] = str(paths(installation.root).config_file)
    os.environ["CORAGENT_CREDENTIALS_FILE"] = str(paths(installation.root).credentials)
    if installation.job_config_default:
        os.environ["CORAGENT_JOB_CONFIG_DEFAULT"] = str(installation.job_config_default)
    # The Host's Pi App Server and every SessionWorker must resolve the pinned
    # Pi SDK from the installation-owned checkout.  Client launches set this
    # in their terminal path; the systemd Host has no terminal bootstrap, so
    # bind it explicitly before the server process is spawned.
    os.environ["CORAGENT_PI_RUNTIME_ROOT"] = str(resolve_pi_source(installation))
    os.environ["CORAGENT_HOST_STATE_ROOT"] = str(paths(installation.root).host_state)
    os.environ["CORAGENT_SESSION_ROOT"] = str(paths(installation.root).sessions)
    os.environ["CORAGENT_WORKSPACE_ROOT"] = str(installation.workspaces_root)
    os.environ["PI_CODING_AGENT_DIR"] = str(app_paths(installation.root).pi_config)
    diagnostic_path = app_paths(installation.root).log / "worker-diagnostics.log"
    if diagnostic_path.is_symlink() or (diagnostic_path.exists() and not diagnostic_path.is_file()):
        raise CoRAgentHostError(f"Pi Worker diagnostics path is not a regular file: {diagnostic_path}")
    diagnostic_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # A new Host process owns a new diagnostic window. Do not surface a stale
    # Worker traceback from an earlier release as the cause of a later error.
    diagnostic_path.write_text("", encoding="utf-8")
    diagnostic_path.chmod(0o600)
    os.environ["CORAGENT_PI_DIAGNOSTIC_FILE"] = str(diagnostic_path)
    from .link import LinkError, configure_link_environment

    try:
        configure_link_environment(installation.root)
    except LinkError as exc:
        raise CoRAgentHostError(str(exc)) from exc
    python_cache = installation.process_cache_root / "python" / "host"
    pytest_cache = installation.process_cache_root / "pytest" / "host"
    for path in (installation.process_cache_root, python_cache.parent, pytest_cache.parent, python_cache, pytest_cache):
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        path.chmod(0o700)
    os.environ["PYTHONPYCACHEPREFIX"] = str(python_cache)
    cache_option = f"-o cache_dir={pytest_cache}"
    existing = os.environ.get("PYTEST_ADDOPTS", "")
    os.environ["PYTEST_ADDOPTS"] = f"{existing} {cache_option}".strip()


def bind_workspace_mode(workspace: Path, workspace_name: str) -> dict[str, object]:
    """Create/attach the framework manifest before the Pi client starts.

    ``CoRAgent`` is the trusted Host boundary, so research admission is
    completed here.  The immutable mode is then exported to the downstream
    client; Research State and capability implementations remain outside this module.
    """
    from research_agent.research.workspace import (
        WorkspaceModeError,
        admit_research_workspace,
        initialize_workspace,
    )

    try:
        manifest = initialize_workspace(workspace, workspace_name, "research")
        manifest = admit_research_workspace(workspace)
        return manifest
    except WorkspaceModeError as exc:
        raise CoRAgentHostError(f"CoRAgent workspace mode initialization failed: {exc}") from exc


def prepare_remote_terminal_cwd(installation: Installation, workspace_name: str) -> Path:
    """Create an isolated local cwd for an SSH terminal's presentation process."""
    if not WORKSPACE_ID_PATTERN.fullmatch(workspace_name):
        raise CoRAgentHostError(f"invalid workspace name: {workspace_name}", exit_code=2)
    root = app_paths(installation.root).cache / "remote-terminal" / workspace_name
    if root.is_symlink():
        raise CoRAgentHostError(f"remote terminal cwd cannot be a symbolic link: {root}")
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not root.is_dir():
        raise CoRAgentHostError(f"remote terminal cwd is not a directory: {root}")
    root.chmod(0o700)
    return root
