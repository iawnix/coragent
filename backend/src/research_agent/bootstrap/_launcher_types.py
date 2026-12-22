"""Constants, errors, data types, usage text, and CLI parsing for the launcher."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

PACKAGE_NAME = "@iawnix/coragent"
SUITE_PACKAGE_NAME = "@iawnix/coragent"
SUITE_SCHEMA_VERSIONS = ("coragent-package-release/4",)
SESSION_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,159}$")
APP_SERVER_ID = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
)
WORKSPACE_ROOT_SCHEMA = "coragent-workspace-root/1"
SERVICE_CONFIG_SCHEMA = "coragent-service/1"
REMOTE_HOST_CONFIG_SCHEMA = "coragent-remote-host/1"
REMOTE_ENVIRONMENT_ENV = "CORAGENT_REMOTE_ENVIRONMENT"
PROXY_VARIABLES = (
    "http_proxy",
    "HTTP_PROXY",
    "https_proxy",
    "HTTPS_PROXY",
    "all_proxy",
    "ALL_PROXY",
)
PROXY_SCHEMES = {"http", "https", "socks", "socks5"}
APP_SERVER_SERVICE = "coragent.service"
HOST_START_TIMEOUT_SECONDS = 15
HOST_READY_TIMEOUT_SECONDS = 10.0
HOST_READY_POLL_SECONDS = 0.1
HOST_IDENTITY_TIMEOUT_SECONDS = 0.75


class CoRAgentHostError(RuntimeError):
    def __init__(self, message: str, *, exit_code: int = 1, code: str | None = None):
        super().__init__(message)
        self.exit_code = exit_code
        self.code = code


class CoRAgentHostUnavailableError(CoRAgentHostError):
    """The installation Host has not created a usable endpoint yet."""


@dataclass(frozen=True)
class LaunchRequest:
    workspace_name: str | None
    workspace_mode: str | None
    session_id: str | None
    continue_latest: bool
    show_help: bool
    pi_args: tuple[str, ...]
    gateway: bool = False
    host: bool = False
    phone_action: str | None = None
    phone_device_id: str | None = None
    remote_host: str | None = None
    remote_host_socket: str | None = None
    remote_proxy_path: str | None = None
    ssh_config: str | None = None
    ssh_options: tuple[str, ...] = ()
    show_all_help: bool = False


@dataclass(frozen=True)
class Installation:
    root: Path
    package_root: Path
    workspaces_root: Path
    runtime_home: Path
    runtime_manifest: Path
    env_root: Path
    process_cache_root: Path
    job_config_default: Path | None = None
    service_scope: str = "user"
    host_runtime_dir: Path | None = None
    remote_host_config: Path | None = None


USAGE = """Usage:
  coragent --workspace <name> [--session-id <id> | -c] [Pi arguments...]
  coragent agent <submit|status|reply|result|cancel|list> --help
  coragent session <status|send|receipt|interrupt> --help
  coragent job settle-orphan (--workspace-id <id> | --workspace-root <path>) --job-id <id> --reason <text> --request-id <id>
  coragent phone pair
  coragent phone devices
  coragent phone revoke <device-id>

Options:
  --workspace <name>  Open a research workspace.
  -c, --continue      Continue the latest conversation.
  --session-id <id>   Continue a specific conversation.
  --version          Show the installed version.
  -h, --help          Show this help.
  --help-all          Include SSH options and service details.

Examples:
  coragent --workspace reaction-a
  coragent --workspace reaction-a -c

For job settle-orphan, use --workspace-id <id> through the Host or
--workspace-root <path> for local recovery (--workspace is its legacy alias).

Inside the terminal, use /resume to switch conversations.
"""


EXTENDED_USAGE = """
Remote connection (SSH):
  --remote-host <host>          Connect to a remote Host.
  --remote-host-socket <path>  Remote Host Unix socket path.
  --remote-proxy-path <path>   Remote apps/agent/transport/ssh.mjs path.
  --ssh-config <path>          SSH config file.
  --ssh-option <value>         Additional SSH option (repeatable).

Provide both the remote socket and proxy paths when using --remote-host.

Service and sessions:
  The terminal connects to the background service coragent.service.
  Conversations are stored by that installation and shared with Phone and Monitor.
  Startup -r/--resume is unsupported; use /resume inside the terminal.

See docs/TERMINAL.md for remote setup and runtime architecture.
"""


SERVER_USAGE = """Internal CoRAgent Host entrypoint.
Usage: host [--help]
Managed service: coragent.service
Use systemctl --user start|stop|restart|status coragent.service.
This process owns the Host, Pi Workers and Monitor; it accepts no workspace selection.
"""


def _has_cli_option(arguments: tuple[str, ...], option: str) -> bool:
    return any(value == option or value.startswith(f"{option}=") for value in arguments)


def _validate_remote_terminal_request(request: LaunchRequest) -> None:
    fields = {
        "--remote-host-socket": request.remote_host_socket,
        "--remote-proxy-path": request.remote_proxy_path,
    }
    missing = [name for name, value in fields.items() if not isinstance(value, str) or not value]
    if missing:
        raise CoRAgentHostError(
            "SSH terminal requires " + ", ".join(missing) + " when --remote-host is used",
            exit_code=2,
        )
    if any(
        "\x00" in value or "\n" in value or "\r" in value
        for value in (
            request.remote_host or "",
            request.remote_host_socket or "",
            request.remote_proxy_path or "",
            request.ssh_config or "",
            *request.ssh_options,
        )
    ):
        raise CoRAgentHostError("SSH terminal options must not contain control characters", exit_code=2)
    if not request.remote_host_socket.startswith("/") or not request.remote_proxy_path.startswith("/"):
        raise CoRAgentHostError("SSH terminal socket and proxy paths must be absolute", exit_code=2)
    if request.ssh_config is not None and not request.ssh_config.startswith("/"):
        raise CoRAgentHostError("--ssh-config must be an absolute path", exit_code=2)


def parse_launch_request(argv: list[str]) -> LaunchRequest:
    if argv[:1] == ["phone"]:
        if len(argv) == 2 and argv[1] in {"pair", "devices"}:
            return LaunchRequest(None, "research", None, False, False, (), phone_action=argv[1])
        if len(argv) == 3 and argv[1] == "revoke":
            return LaunchRequest(
                None,
                "research",
                None,
                False,
                False,
                (),
                phone_action="revoke",
                phone_device_id=argv[2],
            )
        raise CoRAgentHostError("usage: coragent phone pair|devices|revoke <device-id>", exit_code=2)
    show_help = False
    show_all_help = False
    workspace_name: str | None = None
    session_id: str | None = None
    continue_latest = False
    pi_args: list[str] = []
    gateway = False
    host = False
    remote_host: str | None = None
    remote_host_socket: str | None = None
    remote_proxy_path: str | None = None
    ssh_config: str | None = None
    ssh_options: list[str] = []
    index = 0
    while index < len(argv):
        value = argv[index]
        if value == "--":
            pi_args.extend(argv[index + 1 :])
            break
        if value == "--standalone":
            raise CoRAgentHostError(
                "--standalone was removed; use CoRAgent --workspace <name> to connect to the installation Host",
                exit_code=2,
            )
        elif value in {"--app-server", "--app-client"}:
            raise CoRAgentHostError(
                f"{value} was removed; use CoRAgent --workspace <name> to connect to the installation Host",
                exit_code=2,
            )
        elif value == "--gateway":
            gateway = True
        elif value in {"--host", "--service-host"}:
            host = True
        elif value == "--native-runtime":
            raise CoRAgentHostError(
                "--native-runtime was removed; CoRAgent always runs through the Native Pi Harness",
                exit_code=2,
            )
        elif (
            value == "--mode"
            or value.startswith("--mode=")
            or value == "--workspace-mode"
            or value.startswith("--workspace-mode=")
        ):
            raise CoRAgentHostError(
                "workspace mode selection was removed; CoRAgent always uses research", exit_code=2
            )
        elif value == "--allow-writes":
            raise CoRAgentHostError(
                "--allow-writes was removed; App Server is the guarded writable Root Agent", exit_code=2
            )
        elif value in {"--phone", "--phone-worker", "--phone-access"} or value.startswith("--phone-access="):
            raise CoRAgentHostError(
                f"{value.split('=', 1)[0]} was removed; configure CoRAgent Link during installation",
                exit_code=2,
            )
        elif value in {
            "--lifecycle-preflight",
            "--lifecycle-guard",
            "--session-host-capabilities",
            "--session-writer-check",
            "--phone-models",
        }:
            raise CoRAgentHostError(f"{value} was removed with the shared Session Host", exit_code=2)
        elif value == "--workspace":
            index += 1
            if index >= len(argv) or not argv[index]:
                raise CoRAgentHostError("--workspace requires a name", exit_code=2)
            workspace_name = argv[index]
        elif value.startswith("--workspace="):
            workspace_name = value.removeprefix("--workspace=")
        elif value in {"--remote-host", "--remote-host-socket", "--remote-proxy-path", "--ssh-config", "--ssh-option"}:
            index += 1
            if index >= len(argv) or not argv[index]:
                raise CoRAgentHostError(f"{value} requires a value", exit_code=2)
            if value == "--remote-host":
                remote_host = argv[index]
            elif value == "--remote-host-socket":
                remote_host_socket = argv[index]
            elif value == "--remote-proxy-path":
                remote_proxy_path = argv[index]
            elif value == "--ssh-config":
                ssh_config = argv[index]
            else:
                ssh_options.append(argv[index])
        elif value.startswith("--remote-host="):
            remote_host = value.removeprefix("--remote-host=")
        elif value.startswith("--remote-host-socket="):
            remote_host_socket = value.removeprefix("--remote-host-socket=")
        elif value.startswith("--remote-proxy-path="):
            remote_proxy_path = value.removeprefix("--remote-proxy-path=")
        elif value.startswith("--ssh-config="):
            ssh_config = value.removeprefix("--ssh-config=")
        elif value.startswith("--ssh-option="):
            ssh_options.append(value.removeprefix("--ssh-option="))
        elif value == "--session-id":
            index += 1
            if index >= len(argv) or not argv[index]:
                raise CoRAgentHostError(f"{value} requires a value", exit_code=2)
            session_id = argv[index]
        elif value.startswith("--session-id="):
            session_id = value.removeprefix("--session-id=")
        elif value in {"-c", "--continue"}:
            continue_latest = True
        elif value in {"-r", "--resume"}:
            raise CoRAgentHostError(
                "startup -r/--resume is not supported by the Host-mediated client; "
                "open the workspace and use /resume inside the terminal",
                exit_code=2,
            )
        elif value in {"-h", "--help"}:
            show_help = True
        elif value == "--help-all":
            show_help = True
            show_all_help = True
        else:
            pi_args.append(value)
        index += 1
    if session_id and continue_latest:
        raise CoRAgentHostError("--session-id and --continue cannot be combined", exit_code=2)
    remote_values = (remote_host_socket, remote_proxy_path, ssh_config, *ssh_options)
    if remote_host is None and any(value is not None and value != "" for value in remote_values):
        raise CoRAgentHostError("--remote-host is required when SSH terminal options are supplied", exit_code=2)
    return LaunchRequest(
        workspace_name=workspace_name,
        workspace_mode="research",
        session_id=session_id,
        continue_latest=continue_latest,
        show_help=show_help,
        show_all_help=show_all_help,
        pi_args=tuple(pi_args),
        gateway=gateway,
        host=host,
        remote_host=remote_host,
        remote_host_socket=remote_host_socket,
        remote_proxy_path=remote_proxy_path,
        ssh_config=ssh_config,
        ssh_options=tuple(ssh_options),
    )
