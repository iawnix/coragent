"""Host state, Unix socket identity, systemd startup, and Node command builders."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import socket
import stat
import subprocess
import tempfile
import time
import uuid
from pathlib import Path

from research_agent.bootstrap.layout import paths
from research_agent.foundation.protocol import HOST_PROTOCOL

from ._launcher_types import (
    APP_SERVER_ID,
    APP_SERVER_SERVICE,
    CoRAgentHostError,
    CoRAgentHostUnavailableError,
    HOST_IDENTITY_TIMEOUT_SECONDS,
    HOST_READY_POLL_SECONDS,
    HOST_READY_TIMEOUT_SECONDS,
    HOST_START_TIMEOUT_SECONDS,
    Installation,
    LaunchRequest,
    _has_cli_option,
    _validate_remote_terminal_request,
)

app_paths = paths


def _node_binary() -> str:
    node = shutil.which("node")
    if not node:
        raise CoRAgentHostError("Node.js executable not found", exit_code=127)
    return node


def _app_server_entry(installation: Installation) -> Path:
    entry = installation.package_root / "apps/agent/main.mjs"
    if entry.is_symlink() or not entry.is_file():
        raise CoRAgentHostError("selected Package has no native Pi App Server entrypoint")
    return entry


def _prepare_host_state(installation: Installation) -> tuple[Path, Path]:
    state_root = app_paths(installation.root).state / "host"
    host_workspace = state_root / "workspace"
    # The native Host uses its private workspace as a real Pi workspace.  Keep
    # its local `.pi` directory present before acquiring the Root Agent lock;
    # otherwise a fresh installation fails before the App Server can start.
    installation_pi = app_paths(installation.root).state
    # The installation's .pi directory is part of the immutable package
    # surface under the systemd Host sandbox.  Installation already creates
    # it with owner-only permissions, so only validate it here; attempting
    # mkdir/chmod on an existing directory fails with EROFS when ProtectSystem
    # is strict.  Runtime-owned children remain mutable below.
    if installation_pi.is_symlink():
        raise CoRAgentHostError(f"Host state path cannot be a symbolic link: {installation_pi}")
    if not installation_pi.exists():
        try:
            installation_pi.mkdir(mode=0o700, parents=True)
        except OSError as exc:
            raise CoRAgentHostError(f"Host state path is not a directory: {installation_pi}") from exc
    if not installation_pi.is_dir():
        raise CoRAgentHostError(f"Host state path is not a directory: {installation_pi}")
    if stat.S_IMODE(installation_pi.stat().st_mode) != 0o700:
        raise CoRAgentHostError(f"Host state path must be owner-only: {installation_pi}")
    for path in (
        state_root,
        host_workspace,
        host_workspace / ".pi",
        paths(installation.root).sessions,
    ):
        if path.is_symlink():
            raise CoRAgentHostError(f"Host state path cannot be a symbolic link: {path}")
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not path.is_dir():
            raise CoRAgentHostError(f"Host state path is not a directory: {path}")
        path.chmod(0o700)
    workspaces_root = installation.workspaces_root
    if workspaces_root.is_symlink():
        raise CoRAgentHostError(f"workspace container cannot be a symbolic link: {workspaces_root}")
    workspaces_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not workspaces_root.is_dir():
        raise CoRAgentHostError(f"workspace container is not a directory: {workspaces_root}")
    workspaces_root.chmod(0o700)
    return host_workspace, state_root


def _host_server_id(installation: Installation, *, create: bool) -> str:
    _host_workspace, state_root = _prepare_host_state(installation)
    path = state_root / "server-id"
    if create and not path.exists() and not path.is_symlink():
        value = str(uuid.uuid4())
        try:
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        except FileExistsError:
            pass
        else:
            with os.fdopen(descriptor, "w", encoding="ascii") as handle:
                handle.write(value + "\n")
                handle.flush()
                os.fsync(handle.fileno())
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError as exc:
        raise CoRAgentHostUnavailableError("CoRAgent Host is not initialized") from exc
    except OSError as exc:
        raise CoRAgentHostError(f"cannot read CoRAgent Host identity: {path}: {exc}") from exc
    with os.fdopen(descriptor, "r", encoding="ascii") as handle:
        info = os.fstat(handle.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_nlink != 1
            or info.st_size > 64
        ):
            raise CoRAgentHostError(f"Host identity must be an owner-only regular file: {path}")
        server_id = handle.read(65).strip()
    if not APP_SERVER_ID.fullmatch(server_id):
        raise CoRAgentHostError(f"invalid Host identity: {path}")
    return server_id


def _private_socket_directory(
    identity_root: Path,
    *,
    create: bool,
    configured_runtime_dir: Path | None = None,
) -> Path:
    configured = os.environ.get("CORAGENT_APP_SERVER_RUNTIME_DIR", "").strip()
    if not configured and configured_runtime_dir is not None:
        configured = str(configured_runtime_dir)
    if configured:
        base = Path(configured).expanduser()
        if not base.is_absolute():
            raise CoRAgentHostError("CORAGENT_APP_SERVER_RUNTIME_DIR must be absolute")
        bases = [base]
    else:
        xdg = os.environ.get("XDG_RUNTIME_DIR", "").strip()
        candidate = Path(xdg) if xdg else Path(f"/run/user/{os.getuid()}")
        bases = []
        if candidate.is_dir():
            bases.append(candidate / "coragent")
        state_run = identity_root.resolve().parent / "run"
        if state_run.parent.is_dir():
            bases.append(state_run)
        bases.append(Path(tempfile.gettempdir()) / f"coragent-{os.getuid()}")
    key = hashlib.sha256(os.fsencode(identity_root.resolve())).hexdigest()[:12]
    last_error: OSError | None = None
    for base in bases:
        directory = base / key
        longest_socket = directory / "pi" / f"server-{'0' * 36}-{'0' * 12}.sock"
        if len(os.fsencode(longest_socket)) >= 108:
            if configured:
                raise CoRAgentHostError(
                    f"App Server runtime directory is too long for Unix sockets: {directory}; "
                    "set CORAGENT_APP_SERVER_RUNTIME_DIR to a shorter private directory"
                )
            continue
        try:
            for path in (base, directory):
                if path.is_symlink():
                    raise CoRAgentHostError(f"App Server runtime directory cannot be a symbolic link: {path}")
                if create:
                    path.mkdir(mode=0o700, parents=True, exist_ok=True)
                if path.exists():
                    info = path.stat()
                    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
                        raise CoRAgentHostError(
                            f"App Server runtime directory must be owned by the current user: {path}"
                        )
                    if create:
                        path.chmod(0o700)
            return directory
        except OSError as exc:
            if configured:
                raise CoRAgentHostError(f"cannot prepare App Server runtime directory: {base}: {exc}") from exc
            last_error = exc
    detail = f": {last_error}" if last_error else ""
    raise CoRAgentHostError(f"cannot prepare a private App Server runtime directory{detail}")


def _host_socket_directory(installation: Installation, *, create: bool) -> Path:
    host_workspace, _state_root = _prepare_host_state(installation)
    return _private_socket_directory(
        host_workspace,
        create=create,
        configured_runtime_dir=installation.host_runtime_dir,
    )


def _selected_release_id(installation: Installation) -> str | None:
    """Return the immutable release directory selected by this launcher."""
    release_root = installation.package_root.parent
    if release_root.name == "releases":
        return installation.package_root.name
    if release_root.parent.name == "releases":
        return release_root.name
    return None


def _validate_host_release(installation: Installation, socket_path: Path) -> None:
    """Reject a live Host that belongs to a different package release.

    Socket liveness alone is insufficient during atomic package upgrades: an
    old Host can continue serving while ``current`` points at a new release.
    The small initialize RPC is intentionally independent of the Node client
    so every launcher path gets the same diagnostic.
    """
    expected = _selected_release_id(installation)
    if expected is None:
        return
    try:
        socket_info = socket_path.stat()
    except FileNotFoundError as exc:
        raise CoRAgentHostUnavailableError("CoRAgent Host socket disappeared during identity check") from exc
    except OSError as exc:
        raise CoRAgentHostError(f"cannot inspect CoRAgent Host endpoint: {socket_path}: {exc}") from exc
    if not stat.S_ISSOCK(socket_info.st_mode):
        return
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    probe.settimeout(HOST_IDENTITY_TIMEOUT_SECONDS)
    try:
        probe.connect(str(socket_path))
        request = {"id": "launcher-identity", "method": "initialize", "params": {"protocol": HOST_PROTOCOL}}
        probe.sendall((json.dumps(request, separators=(",", ":")) + "\n").encode("utf-8"))
        data = bytearray()
        while len(data) < 64 * 1024 and b"\n" not in data:
            chunk = probe.recv(min(4096, 64 * 1024 - len(data)))
            if not chunk:
                break
            data.extend(chunk)
        frame = bytes(data).split(b"\n", 1)[0]
        response = json.loads(frame.decode("utf-8")) if frame else {}
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, socket.timeout) as exc:
        raise CoRAgentHostError(f"cannot verify CoRAgent Host release identity: {exc}") from exc
    finally:
        probe.close()
    actual = response.get("result", {}).get("release_id") if isinstance(response, dict) else None
    if actual != expected:
        shown = actual if isinstance(actual, str) and actual else "unknown"
        raise CoRAgentHostError(
            f"CoRAgent Host release mismatch: selected {expected}, running {shown}; "
            "restart coragent.service and retry",
            code="host_release_mismatch",
        )


def resolve_host_socket(
    installation: Installation,
    *,
    host_server_id=_host_server_id,
    host_socket_directory=_host_socket_directory,
) -> Path:
    """Resolve the one installation Host endpoint and reject stale sockets."""
    server_id = host_server_id(installation, create=False)
    socket_path = host_socket_directory(installation, create=False) / f"{server_id}.sock"
    try:
        socket_mode = socket_path.stat().st_mode
    except FileNotFoundError as exc:
        raise CoRAgentHostUnavailableError("CoRAgent Host is not running") from exc
    except OSError as exc:
        raise CoRAgentHostError(f"cannot inspect CoRAgent Host endpoint: {socket_path}: {exc}") from exc
    if not stat.S_ISSOCK(socket_mode):
        raise CoRAgentHostError(f"CoRAgent Host endpoint is not a Unix socket: {socket_path}")
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    probe.settimeout(0.25)
    try:
        probe.connect(str(socket_path))
    except (ConnectionRefusedError, FileNotFoundError) as exc:
        # A crashed Host can leave its filesystem socket behind. Remove only
        # a socket that is proven not to have a listener so systemd can bind
        # the endpoint again on the next startup attempt.
        try:
            socket_path.unlink()
        except FileNotFoundError:
            pass
        except OSError as unlink_error:
            raise CoRAgentHostError(
                f"stale CoRAgent Host socket cannot be removed: {socket_path}: {unlink_error}"
            ) from unlink_error
        raise CoRAgentHostUnavailableError("CoRAgent Host socket is stale") from exc
    except OSError as exc:
        raise CoRAgentHostError(f"cannot connect to CoRAgent Host endpoint: {socket_path}: {exc}") from exc
    finally:
        probe.close()
    return socket_path


def ensure_host_running(
    installation: Installation,
    *,
    resolve_socket=resolve_host_socket,
    validate_release=_validate_host_release,
) -> Path:
    """Return the Host socket, starting the configured service when absent."""
    try:
        endpoint = resolve_socket(installation)
        validate_release(installation, endpoint)
        return endpoint
    except CoRAgentHostUnavailableError:
        pass

    if installation.service_scope == "none":
        raise CoRAgentHostError(
            "CoRAgent Host is not running (service.scope = none); start it in the foreground with:\n"
            f"  {installation.root / 'coragent'} --host"
        )

    systemctl = shutil.which("systemctl")
    if systemctl is None:
        raise CoRAgentHostError(
            f"CoRAgent Host is not running and systemctl is unavailable; start {APP_SERVER_SERVICE}"
        )
    scope = [] if installation.service_scope == "system" else ["--user"]
    command = [systemctl, *scope, "start", APP_SERVER_SERVICE]
    try:
        completed = subprocess.run(
            command,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
            timeout=HOST_START_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as exc:
        raise CoRAgentHostError(f"timed out starting {APP_SERVER_SERVICE}") from exc
    if completed.returncode != 0:
        detail = completed.stderr.strip() or completed.stdout.strip() or "systemctl returned no diagnostic"
        raise CoRAgentHostError(f"could not start {APP_SERVER_SERVICE}: {detail}")

    deadline = time.monotonic() + HOST_READY_TIMEOUT_SECONDS
    while True:
        try:
            endpoint = resolve_socket(installation)
            validate_release(installation, endpoint)
            return endpoint
        except CoRAgentHostUnavailableError:
            if time.monotonic() >= deadline:
                break
            time.sleep(HOST_READY_POLL_SECONDS)
    raise CoRAgentHostError(
        f"{APP_SERVER_SERVICE} started but the Host did not become ready within "
        f"{HOST_READY_TIMEOUT_SECONDS:g} seconds; inspect it with systemctl {' '.join(scope + ['status', APP_SERVER_SERVICE])}"
    )


def build_host_server_command(
    installation: Installation,
    request: LaunchRequest,
    *,
    node_binary=_node_binary,
    host_server_id=_host_server_id,
    host_socket_directory=_host_socket_directory,
) -> list[str]:
    """Build the installation Host; its registry scans actual workspaces."""
    for option in ("--directory", "--server-id", "--session-dir", "--workspace"):
        if _has_cli_option(request.pi_args, option):
            raise CoRAgentHostError(f"{option} is managed by the CoRAgent Host launcher", exit_code=2)
    if request.pi_args:
        raise CoRAgentHostError("Pi arguments belong to CoRAgent --workspace, not the Host service", exit_code=2)
    _host_workspace, state_root = _prepare_host_state(installation)
    server_id = host_server_id(installation, create=True)
    socket_directory = host_socket_directory(installation, create=True)
    return [
        node_binary(),
        str(_app_server_entry(installation)),
        "server",
        "--workspace",
        str(installation.workspaces_root),
        "--directory",
        str(socket_directory),
        "--server-id",
        server_id,
        "--state-root",
        str(state_root),
    ]


def build_host_client_command(
    installation: Installation,
    request: LaunchRequest,
    *,
    socket_path: Path | None = None,
    workspace_path: Path | None = None,
    node_binary=_node_binary,
    resolve_socket=resolve_host_socket,
) -> list[str]:
    """Attach a real Pi terminal, without introducing another TUI renderer."""
    command = [
        node_binary(),
        str(installation.package_root / "apps/agent/terminal/main.mjs"),
        "--workspace-id",
        str(request.workspace_name),
        "--workspace-root",
        str(workspace_path or (installation.workspaces_root / str(request.workspace_name))),
        "--state-root",
        str(app_paths(installation.root).state / "host"),
        "--diagnostic-file",
        str(app_paths(installation.root).log / "worker-diagnostics.log"),
        "--install-root",
        str(installation.root),
        "--package-root",
        str(installation.package_root),
    ]
    if request.remote_host is None:
        endpoint = socket_path or resolve_socket(installation)
        command[2:2] = ["--socket-path", str(endpoint)]
    if request.remote_host is not None:
        _validate_remote_terminal_request(request)
        command.extend(
            [
                "--ssh-host",
                request.remote_host,
                "--remote-host-socket",
                request.remote_host_socket,
                "--remote-proxy-path",
                request.remote_proxy_path,
            ]
        )
        if request.ssh_config is not None:
            command.extend(["--ssh-config", request.ssh_config])
        for option in request.ssh_options:
            command.extend(["--ssh-option", option])
    # Bind the terminal to the release selected by this launcher.  A stale
    # terminal/Host pair must fail with an actionable mismatch instead of
    # attaching to a process left behind by a package upgrade.
    release_root = installation.package_root.parent
    if release_root.name == "releases":
        # Standalone CoRAgent layout:
        #   ./releases/<release-id>
        command.extend(["--expected-release-id", installation.package_root.name])
    elif release_root.parent.name == "releases":
        # Complete package layout:
        #   ./releases/<release-id>/agent
        command.extend(["--expected-release-id", release_root.name])
    if request.session_id:
        command.extend(["--session-id", request.session_id])
    elif request.continue_latest:
        command.append("--continue")
    command.extend(["--", *request.pi_args])
    return command


def build_gateway_command(
    installation: Installation,
    request: LaunchRequest,
    *,
    socket_path: Path | None = None,
    node_binary=_node_binary,
    resolve_socket=resolve_host_socket,
) -> list[str]:
    """Build a browser adapter attached to an existing installation Host session."""
    if not request.session_id:
        raise CoRAgentHostError("--gateway requires --session-id", exit_code=2)
    endpoint = socket_path or resolve_socket(installation)
    command = [
        node_binary(),
        str(installation.package_root / "apps/agent/transport/browser.mjs"),
        "--workspace",
        str(installation.workspaces_root / request.workspace_name),
        "--connect",
        f"unix://{endpoint}",
        "--session-id",
        request.session_id,
    ]
    command.extend(request.pi_args)
    return command
