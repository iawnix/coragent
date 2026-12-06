"""Lifecycle launcher for one installed CoRAgent App Server and its clients."""

from __future__ import annotations

import os
import shutil  # noqa: F401 - exposed for test monkeypatching
import subprocess  # noqa: F401 - exposed for test monkeypatching
import sys
from pathlib import Path
from typing import NoReturn

from research_agent.bootstrap.env import (
    RuntimeEnvironmentError,
    bind_runtime_process_environment,
    ensure_runtime_python,
    package_root_from_file,
)
from research_agent.bootstrap.layout import paths

from . import _launcher_host as _host
from ._launcher_env import (  # noqa: F401 - re-exported for callers and tests
    _atomic_write_json,
    _configured_remote_host,
    _configured_service,
    _configured_workspace_root,
    _configure_workspace_pi_settings,
    _require_config_file,
    _validate_suite_identity,
    bind_workspace_mode,
    configure_host_process_environment,
    configure_process_environment,
    configure_remote,
    configure_runtime_environment,
    normalize_proxy_environment,
    prepare_remote_terminal_cwd,
    prepare_workspace,
    resolve_existing_workspace,
    resolve_installation,
    resolve_pi_source,
    resolve_remote_terminal_request,
)
from ._launcher_host import (  # noqa: F401 - re-exported for callers and tests
    _app_server_entry,
    _host_server_id,
    _host_socket_directory,
    _node_binary,
    _prepare_host_state,
    _private_socket_directory,
    _selected_release_id,
    _validate_host_release,
)
from ._launcher_types import (  # noqa: F401 - re-exported for callers and tests
    APP_SERVER_ID,
    APP_SERVER_SERVICE,
    CoRAgentHostError,
    CoRAgentHostUnavailableError,
    EXTENDED_USAGE,
    HOST_IDENTITY_TIMEOUT_SECONDS,
    HOST_READY_POLL_SECONDS,
    HOST_READY_TIMEOUT_SECONDS,
    HOST_START_TIMEOUT_SECONDS,
    Installation,
    LaunchRequest,
    PACKAGE_NAME,
    PROXY_SCHEMES,
    PROXY_VARIABLES,
    REMOTE_ENVIRONMENT_ENV,
    REMOTE_HOST_CONFIG_SCHEMA,
    SERVER_USAGE,
    SERVICE_CONFIG_SCHEMA,
    SESSION_ID,
    SUITE_PACKAGE_NAME,
    SUITE_SCHEMA_VERSIONS,
    USAGE,
    WORKSPACE_ROOT_SCHEMA,
    _has_cli_option,
    _validate_remote_terminal_request,
    parse_launch_request,
)
from .session_guard import (
    SessionGuardError,
    acquire_directory_guard,
    require_guarded_installation,
)

app_paths = paths


def resolve_host_socket(installation: Installation) -> Path:
    return _host.resolve_host_socket(
        installation,
        host_server_id=_host_server_id,
        host_socket_directory=_host_socket_directory,
    )


def ensure_host_running(installation: Installation) -> Path:
    return _host.ensure_host_running(
        installation,
        resolve_socket=resolve_host_socket,
        validate_release=_validate_host_release,
    )


def build_host_server_command(installation: Installation, request: LaunchRequest) -> list[str]:
    return _host.build_host_server_command(
        installation,
        request,
        node_binary=_node_binary,
        host_server_id=_host_server_id,
        host_socket_directory=_host_socket_directory,
    )


def build_host_client_command(
    installation: Installation,
    request: LaunchRequest,
    *,
    socket_path: Path | None = None,
    workspace_path: Path | None = None,
) -> list[str]:
    return _host.build_host_client_command(
        installation,
        request,
        socket_path=socket_path,
        workspace_path=workspace_path,
        node_binary=_node_binary,
        resolve_socket=resolve_host_socket,
    )


def build_gateway_command(
    installation: Installation,
    request: LaunchRequest,
    *,
    socket_path: Path | None = None,
) -> list[str]:
    return _host.build_gateway_command(
        installation,
        request,
        socket_path=socket_path,
        node_binary=_node_binary,
        resolve_socket=resolve_host_socket,
    )


def exec_pi(command: list[str], workspace: Path) -> NoReturn:
    os.chdir(workspace)
    os.execve(command[0], command, dict(os.environ))


def launch_terminal(installation: Installation, request: LaunchRequest, workspace: Path) -> NoReturn:
    """Run the Host-mediated Native Pi client.

    The Harness Host supervises the durable session workers.
    The terminal process is just CoRAgent's terminal client, connected
    to the descriptor selected by ``apps/agent/terminal/main.mjs``.
    """
    if request.session_id and not SESSION_ID.fullmatch(request.session_id):
        raise CoRAgentHostError("invalid session identity", exit_code=2)
    os.environ["CORAGENT_PI_RUNTIME_ROOT"] = str(resolve_pi_source(installation))
    os.environ["CORAGENT_HOST_STATE_ROOT"] = str(paths(installation.root).host_state)
    os.environ["CORAGENT_SESSION_ROOT"] = str(paths(installation.root).sessions)
    os.environ["CORAGENT_SESSION_CWD"] = str(workspace)
    if request.remote_host is not None:
        _validate_remote_terminal_request(request)
        socket_path = None
    else:
        try:
            socket_path = ensure_host_running(installation)
        except CoRAgentHostError as exc:
            raise CoRAgentHostError(f"Pi harness Host is unavailable: {exc}") from exc
    exec_pi(build_host_client_command(installation, request, socket_path=socket_path, workspace_path=workspace), workspace)


def launch(argv: list[str], *, package_root: str | Path, install_root: str | Path) -> int:
    request = parse_launch_request(argv)
    if request.show_help:
        print(SERVER_USAGE if request.host else USAGE + (EXTENDED_USAGE if request.show_all_help else ""), end="")
        return 0
    from research_agent.bootstrap.installation_maintenance import assert_installation_available

    try:
        assert_installation_available(install_root)
    except (OSError, ValueError, RuntimeError) as exc:
        raise CoRAgentHostError(str(exc), code="installation_maintenance_required") from exc
    if request.host and "--service-host" not in argv and os.environ.get("CORAGENT_SYSTEMD_HOST") != "1":
        try:
            service_scope, _runtime_dir = _configured_service(Path(install_root).expanduser().resolve())
        except CoRAgentHostError:
            service_scope = "user"
        if service_scope != "none":
            scope = [] if service_scope == "system" else ["--user"]
            raise CoRAgentHostError(
                "CoRAgent Host is managed by systemd; use:\n"
                f"  systemctl {' '.join(scope + ['start', APP_SERVER_SERVICE])}\n"
                f"  systemctl {' '.join(scope + ['status', APP_SERVER_SERVICE])}",
                exit_code=2,
            )
    normalize_proxy_environment()
    if request.host and request.gateway:
        raise CoRAgentHostError("--host and --gateway cannot be combined", exit_code=2)
    if request.remote_host is not None and (request.host or request.gateway):
        raise CoRAgentHostError("SSH terminal options are only valid for the default workspace client", exit_code=2)
    if request.host and (request.workspace_name or request.session_id or request.continue_latest):
        raise CoRAgentHostError("--host does not accept workspace or session selection", exit_code=2)
    if request.gateway and not request.workspace_name:
        raise CoRAgentHostError("--gateway requires --workspace", exit_code=2)
    if request.gateway and not request.session_id:
        raise CoRAgentHostError("--gateway requires --session-id", exit_code=2)
    installation = resolve_installation(package_root, install_root)
    request = resolve_remote_terminal_request(installation, request)
    if request.remote_host is not None and (request.host or request.gateway):
        raise CoRAgentHostError("SSH terminal options are only valid for the default workspace client", exit_code=2)
    os.environ["CORAGENT_INSTALL_ROOT"] = str(installation.root)
    os.environ["CORAGENT_PLUGIN_CONFIG_ROOT"] = str(app_paths(installation.root).generated / "plugins")
    os.environ["CORAGENT_PLUGIN_DATA_ROOT"] = str(app_paths(installation.root).state / "plugins")
    os.environ["CORAGENT_CONFIG"] = str(paths(installation.root).config_file)
    os.environ["CORAGENT_CREDENTIALS_FILE"] = str(paths(installation.root).credentials)
    if installation.job_config_default:
        os.environ["CORAGENT_JOB_CONFIG_DEFAULT"] = str(installation.job_config_default)
    try:
        require_guarded_installation(installation.root)
    except SessionGuardError as exc:
        raise CoRAgentHostError(str(exc), code=exc.code) from exc

    if request.phone_action:
        from .link import (
            LinkError,
            create_phone_pairing,
            format_devices,
            format_pairing,
            list_phone_devices,
            revoke_phone_device,
        )

        try:
            if request.phone_action == "pair":
                print(format_pairing(create_phone_pairing(installation.root)), end="")
            elif request.phone_action == "devices":
                print(format_devices(list_phone_devices(installation.root)), end="")
            else:
                assert request.phone_device_id is not None
                revoke_phone_device(installation.root, request.phone_device_id)
                print(f"Revoked Phone device {request.phone_device_id}")
        except LinkError as exc:
            raise CoRAgentHostError(str(exc)) from exc
        return 0

    default_client = not (request.host or request.gateway)
    if default_client:
        if not request.workspace_name:
            raise CoRAgentHostError(f"a research workspace is required\n{USAGE}", exit_code=2)
        # Bootstrap imports jsonschema and the control kernel. Select the
        # installation-owned runtime before importing those modules; the
        # user's shell environment must not determine CoRAgent's dependencies.
        configure_runtime_environment(installation)
        try:
            python = ensure_runtime_python(installation.package_root, required=True)
            if python is None:
                raise RuntimeEnvironmentError("managed CoRAgent Python runtime could not be selected")
            bind_runtime_process_environment(python)
        except RuntimeEnvironmentError as exc:
            raise CoRAgentHostError(str(exc)) from exc
        configure_remote(installation)
        if request.remote_host is not None:
            _validate_remote_terminal_request(request)
            workspace = prepare_remote_terminal_cwd(installation, request.workspace_name)
            os.environ["CORAGENT_WORKSPACE_MODE"] = "research"
            os.environ["CORAGENT_WORKSPACE_ID"] = request.workspace_name
        else:
            workspace = prepare_workspace(installation, request.workspace_name)
            manifest = bind_workspace_mode(workspace, request.workspace_name)
            os.environ["CORAGENT_WORKSPACE_MODE"] = str(manifest["workspace_mode"])
            os.environ["CORAGENT_WORKSPACE_ID"] = str(manifest["workspace_id"])
        configure_process_environment(installation, workspace, request.workspace_name)
        launch_terminal(installation, request, workspace)

    configure_runtime_environment(installation)
    try:
        python = ensure_runtime_python(installation.package_root, required=True)
        if python is None:
            raise RuntimeEnvironmentError("managed CoRAgent Python runtime could not be selected")
        bind_runtime_process_environment(python)
    except RuntimeEnvironmentError as exc:
        raise CoRAgentHostError(str(exc)) from exc
    configure_remote(installation)
    if request.host:
        host_workspace, _state_root = _prepare_host_state(installation)
        configure_host_process_environment(installation)
        descriptors: list[int] = []
        try:
            descriptors.append(acquire_directory_guard(installation.root, installation.root))
            try:
                descriptors.append(acquire_directory_guard(installation.root, host_workspace, exclusive=True))
            except SessionGuardError as exc:
                raise CoRAgentHostError("Host is already running; manage coragent.service with systemctl --user") from exc
            exec_pi(build_host_server_command(installation, request), host_workspace)
        except SessionGuardError as exc:
            raise CoRAgentHostError(str(exc), code=exc.code) from exc
        finally:
            for descriptor in reversed(descriptors):
                os.close(descriptor)
    if request.gateway:
        workspace = resolve_existing_workspace(installation, request.workspace_name)
        configure_process_environment(installation, workspace, request.workspace_name)
        # The gateway attaches through the same native client session lookup
        # as the TUI. Bind the requested workspace explicitly so an ID shared
        # by multiple projects cannot resolve against the Host's private cwd.
        os.environ["CORAGENT_SESSION_CWD"] = str(workspace)
        socket_path = ensure_host_running(installation)
        exec_pi(build_gateway_command(installation, request, socket_path=socket_path), workspace)
    raise CoRAgentHostError(f"a research workspace is required\n{USAGE}", exit_code=2)


def main(
    argv: list[str] | None = None,
    *,
    package_root: str | Path | None = None,
    install_root: str | Path,
) -> int:
    package = Path(package_root).resolve() if package_root else package_root_from_file(__file__)
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments[:1] == ["agent"]:
        from .agent_cli import main as agent_main

        return agent_main(arguments[1:], package_root=package, install_root=install_root)
    try:
        return launch(arguments, package_root=package, install_root=install_root)
    except CoRAgentHostError as exc:
        print(f"CoRAgent: {exc}", file=sys.stderr)
        return exc.exit_code
    except (OSError, ValueError) as exc:
        print(f"CoRAgent: startup failed: {exc}", file=sys.stderr)
        return 1
