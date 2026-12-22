"""Installed, noninteractive Host clients; execution remains in Host/Pi."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re

from . import launcher
from .session_guard import SessionGuardError, require_guarded_installation

_OPERATIONS = ("submit", "status", "reply", "result", "cancel", "list")
_FLEET_TASK_STATES = ("none", "active", "waiting", "completing", "paused", "blocked", "completed", "partial", "cancelled", "attention_required")
_WORKSPACE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_HOST_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$")
_COMMON_VALUE_FLAGS = {
    "--workspace": "workspace",
    "--request-id": "request_id",
    "--timeout-ms": "timeout_ms",
    "--remote-host": "remote_host",
    "--remote-host-socket": "remote_host_socket",
    "--remote-proxy-path": "remote_proxy_path",
    "--ssh-config": "ssh_config",
    "--ssh-option": "ssh_option",
}
_OPERATION_VALUE_FLAGS = {
    "submit": {"--text": "text"},
    "reply": {"--text": "text", "--message-id": "message_id"},
    "status": {"--message-id": "message_id", "--limit": "limit", "--cursor": "cursor"},
    "result": {"--message-id": "message_id", "--task-id": "task_id", "--limit": "limit", "--after-entry": "after_entry", "--cursor": "cursor"},
    "cancel": {"--message-id": "message_id", "--task-id": "task_id", "--expected-revision": "expected_revision", "--jobs": "jobs"},
    "list": {"--workspace": "workspace", "--states": "states", "--limit": "limit", "--cursor": "cursor"},
}
_SESSION_FLAGS = {
    "receipt": {"--message-id": "message_id"},
    "status": {},
    "send": {"--text": "text", "--message-id": "message_id"},
    "interrupt": {"--turn-id": "turn_id", "--request-id": "request_id"},
}
_INT_FIELDS = {"timeout_ms", "limit", "after_entry", "expected_revision"}


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise launcher.CoRAgentHostError(message, code="invalid_request", exit_code=2)


def _help_parser(group: str) -> Parser:
    parser = Parser(
        prog=f"coragent {group}",
        description=("Operate on an existing Host session." if group == "session" else
                     "Delegate work through the CoRAgent Host. Commands emit one JSON object; "
                     "submit returns without waiting for research completion."),
        allow_abbrev=False,
    )
    subparsers = parser.add_subparsers(dest="operation", required=True, parser_class=Parser)
    for operation in (_SESSION_FLAGS if group == "session" else _OPERATIONS):
        command = subparsers.add_parser(operation, allow_abbrev=False)
        if operation == "list": command.add_argument("--workspace", action="append")
        else: command.add_argument("--workspace", required=True)
        if group == "agent" and operation != "list": command.add_argument("--request-id", required=True, help="Stable delegation key; reuse it for every operation and retry.")
        command.add_argument("--timeout-ms", type=int, default=30000, help="Timeout per Host RPC, not a task time limit.")
        for option in ("--remote-host", "--remote-host-socket", "--remote-proxy-path", "--ssh-config"):
            command.add_argument(option)
        command.add_argument("--ssh-option", action="append", default=[], help="OpenSSH argv token (repeatable; e.g. --ssh-option -i --ssh-option /path/key).")
        if operation in {"submit", "reply", "send"}:
            text = command.add_mutually_exclusive_group(required=True)
            text.add_argument("--text")
            text.add_argument("--stdin", action="store_true", help="Read the prompt from standard input.")
        if group == "session":
            command.add_argument("--session-id", required=True, help="Existing session ID from coragent agent list.")
            if operation in {"send", "receipt"}:
                command.add_argument("--message-id", required=True, help="Stable identity for this message and its retries.")
            if operation == "interrupt":
                command.add_argument("--turn-id", required=True, help="Active turn ID from session status.")
                command.add_argument("--request-id", required=True, help="Stable identity for this interrupt.")
            continue
        if operation not in {"submit", "list"}:
            command.add_argument("--message-id", required=operation in {"reply", "cancel"}, help="Stable reply/control key; on reads selects a reply receipt.")
        if operation in {"result", "cancel"}:
            command.add_argument("--task-id", required=operation == "cancel")
        if operation in {"status", "result"}:
            command.add_argument("--limit", type=int)
        if operation in {"status", "result"}:
            command.add_argument("--cursor")
        if operation == "list":
            command.add_argument("--limit", type=int)
            command.add_argument("--cursor")
        if operation == "result":
            command.add_argument("--after-entry", type=int)
        if operation == "cancel":
            command.add_argument("--expected-revision", type=int, required=True)
            command.add_argument("--jobs", choices=("keep", "cancel"), required=True)
        if operation == "list":
            command.add_argument("--states", action="append", choices=_FLEET_TASK_STATES)
            command.add_argument("--include-usage", action="store_true")
    return parser


def _invalid(message: str) -> launcher.CoRAgentHostError:
    return launcher.CoRAgentHostError(message, code="invalid_request", exit_code=2)


def _validate_arguments(args: argparse.Namespace) -> None:
    if args.operation == "list":
        for workspace in args.workspace or []:
            if not isinstance(workspace, str) or not _WORKSPACE_ID_RE.fullmatch(workspace):
                raise _invalid("workspace must be 1–80 ASCII letters, digits, dots, underscores or hyphens, starting with a letter or digit")
        if args.states is not None:
            if not args.states or any(not isinstance(state, str) or state not in _FLEET_TASK_STATES for state in args.states):
                raise _invalid(f"--states must contain values from {', '.join(_FLEET_TASK_STATES)}")
        if args.limit is not None and not (1 <= args.limit <= 100):
            raise _invalid("--limit must be 1–100")
        if args.cursor is not None and not args.cursor:
            raise _invalid("--cursor must be nonempty text")
    else:
        if not isinstance(args.workspace, str) or not _WORKSPACE_ID_RE.fullmatch(args.workspace):
            raise _invalid("workspace must be 1–80 ASCII letters, digits, dots, underscores or hyphens, starting with a letter or digit")
        if args.group == "session":
            for field in ("session_id", *_SESSION_FLAGS[args.operation].values()):
                if field != "text" and not _HOST_ID_RE.fullmatch(getattr(args, field) or ""):
                    raise _invalid(f"--{field.replace('_', '-')} requires a valid Host identifier")
        elif not isinstance(args.request_id, str) or not _ID_RE.fullmatch(args.request_id):
            raise _invalid("request_id must be 1–128 ASCII letters, digits, dots, underscores or hyphens, starting with a letter or digit")
    if not (1 <= args.timeout_ms <= 2_147_483_647):
        raise _invalid("--timeout-ms must be 1–2147483647")
    if args.operation in {"submit", "reply", "send"}:
        if args.stdin and args.text is not None:
            raise _invalid("--stdin cannot be combined with --text")
        if not args.stdin and args.text is None:
            raise _invalid("one of --text or --stdin is required")
        if args.text is not None and (not args.text.strip() or len(args.text) > 1_000_000):
            raise _invalid("--text must contain 1–1,000,000 non-whitespace characters")
    message_id = getattr(args, "message_id", None)
    if args.group == "agent" and (args.operation in {"reply", "cancel"} or message_id is not None):
        if not isinstance(message_id, str) or not _ID_RE.fullmatch(message_id):
            raise _invalid("message_id must be 1–128 ASCII letters, digits, dots, underscores or hyphens, starting with a letter or digit")
    task_id = getattr(args, "task_id", None)
    if args.operation == "cancel" or task_id is not None:
        if not isinstance(task_id, str) or not _HOST_ID_RE.fullmatch(task_id):
            raise _invalid("task_id is invalid")
    limit = getattr(args, "limit", None)
    if limit is not None and not (1 <= limit <= 100):
        raise _invalid("--limit must be 1–100")
    cursor = getattr(args, "cursor", None)
    if cursor is not None and not cursor:
        raise _invalid("--cursor must be nonempty text")
    after_entry = getattr(args, "after_entry", None)
    if after_entry is not None and after_entry < 0:
        raise _invalid("--after-entry must be a nonnegative integer")
    if args.operation == "cancel":
        if args.expected_revision is None or args.expected_revision < 1:
            raise _invalid("--expected-revision must be a positive integer")
        if args.jobs not in {"keep", "cancel"}:
            raise _invalid("--jobs must explicitly be keep or cancel")
    if args.remote_host is not None:
        if not args.remote_host or args.remote_host.startswith("-") or any(ch.isspace() or ch in "\0\r\n" for ch in args.remote_host):
            raise _invalid("--remote-host must not start with '-' or contain whitespace")
    for flag, attr in (
        ("--remote-host-socket", "remote_host_socket"),
        ("--remote-proxy-path", "remote_proxy_path"),
        ("--ssh-config", "ssh_config"),
    ):
        val = getattr(args, attr)
        if val is not None and (not val.startswith("/") or any(ch in val for ch in "\0\r\n")):
            raise _invalid(f"{flag} must be an absolute path without control characters")


def parse_arguments(argv: list[str], group: str = "agent") -> argparse.Namespace:
    operations = _SESSION_FLAGS if group == "session" else _OPERATION_VALUE_FLAGS
    if not argv or argv[0] in {"-h", "--help"}:
        return _help_parser(group).parse_args(argv)
    operation = argv[0]
    if operation not in operations:
        raise _invalid(f"invalid operation: {operation!r}; expected one of {', '.join(operations)}")
    allowed_values = dict(_COMMON_VALUE_FLAGS)
    if operation == "list" or group == "session":
        allowed_values.pop("--request-id")
    if group == "session":
        allowed_values["--session-id"] = "session_id"
    allowed_values.update(operations[operation])
    ns = argparse.Namespace(
        group=group,
        session_id=None,
        turn_id=None,
        operation=operation,
        workspace=None,
        request_id=None,
        timeout_ms=30000,
        remote_host=None,
        remote_host_socket=None,
        remote_proxy_path=None,
        ssh_config=None,
        ssh_option=[],
        text=None,
        stdin=False,
        message_id=None,
        task_id=None,
        limit=None,
        cursor=None,
        after_entry=None,
        expected_revision=None,
        jobs=None,
        states=None,
        include_usage=False,
    )
    seen: set[str] = set()
    index = 1
    while index < len(argv):
        token = argv[index]
        if token in {"-h", "--help"}:
            return _help_parser(group).parse_args([operation, "--help"])
        if token == "--stdin":
            if operation not in {"submit", "reply", "send"}:
                raise _invalid(f"unrecognized arguments: {token}")
            if "stdin" in seen:
                raise _invalid("repeated option: --stdin")
            seen.add("stdin")
            ns.stdin = True
            index += 1
            continue
        if token == "--include-usage":
            if operation != "list":
                raise _invalid(f"unrecognized arguments: {token}")
            if "include_usage" in seen:
                raise _invalid("repeated option: --include-usage")
            seen.add("include_usage")
            ns.include_usage = True
            index += 1
            continue
        if "=" in token and token.startswith("--"):
            flag, raw_value = token.split("=", 1)
            if flag not in allowed_values:
                raise _invalid(f"unrecognized arguments: {token}")
            value = raw_value
            index += 1
        elif token in allowed_values:
            flag = token
            if index + 1 >= len(argv):
                raise _invalid(f"argument {flag}: expected one argument")
            value = argv[index + 1]
            index += 2
        else:
            raise _invalid(f"unrecognized arguments: {token}")
        field = allowed_values[flag]
        if field == "ssh_option":
            ns.ssh_option.append(value)
            continue
        if field in seen and not (operation == "list" and field in {"workspace", "states"}):
            raise _invalid(f"repeated option: {flag}")
        seen.add(field)
        if operation == "list" and field in {"workspace", "states"}:
            current = getattr(ns, field) or []
            current.append(value)
            setattr(ns, field, current)
            continue
        if field in _INT_FIELDS:
            if not re.fullmatch(r"-?\d+", value):
                raise _invalid(f"argument {flag}: invalid int value: {value!r}")
            setattr(ns, field, int(value))
        else:
            setattr(ns, field, value)
    if group == "agent" and operation != "list" and (ns.workspace is None or ns.request_id is None):
        raise _invalid("the following arguments are required: --workspace, --request-id")
    _validate_arguments(ns)
    return ns


def connection_request(args: argparse.Namespace) -> launcher.LaunchRequest:
    values = [] if args.operation == "list" else ["--workspace", args.workspace]
    for name in ("remote_host", "remote_host_socket", "remote_proxy_path", "ssh_config"):
        value = getattr(args, name)
        if value is not None:
            values.extend(["--" + name.replace("_", "-"), value])
    for value in args.ssh_option:
        values.extend(["--ssh-option", value])
    return launcher.parse_launch_request(values)


def build_agent_command(installation, request, args, *, socket_path=None) -> list[str]:
    command = [launcher._node_binary(), str(installation.package_root / "apps/agent/delegation/main.mjs")]
    if args.group == "session":
        command.append("session")
    command.append(args.operation)
    if args.group == "session":
        command.extend(["--workspace", args.workspace, "--session-id", args.session_id])
        if args.operation == "interrupt":
            command.extend(["--turn-id", args.turn_id, "--request-id", args.request_id])
    elif args.operation == "list":
        for workspace in args.workspace or []: command.extend(["--workspace", workspace])
        for state in args.states or []: command.extend(["--states", state])
        if args.include_usage: command.append("--include-usage")
        for name in ("limit", "cursor"):
            value = getattr(args, name, None)
            if value is not None: command.extend([f"--{name.replace('_', '-')}", str(value)])
    else:
        command.extend(["--workspace", args.workspace, "--request-id", args.request_id])
    command.extend(["--timeout-ms", str(args.timeout_ms)])
    for name in ("text", "message_id", "task_id", "expected_revision", "jobs", "limit", "cursor", "after_entry"):
        if args.operation == "list" and name in {"limit", "cursor"}: continue
        value = getattr(args, name, None)
        if value is not None:
            command.extend(["--" + name.replace("_", "-"), str(value)])
    if getattr(args, "stdin", False):
        command.append("--stdin")
    if request.remote_host is not None:
        launcher._validate_remote_terminal_request(request)
        for name in ("remote_host", "remote_host_socket", "remote_proxy_path", "ssh_config"):
            value = getattr(request, name)
            if value is not None:
                command.extend(["--" + name.replace("_", "-"), value])
        for value in request.ssh_options:
            command.extend(["--ssh-option", value])
    else:
        command.extend(["--socket-path", str(socket_path)])
        parent = installation.package_root.parent
        if parent.name == "releases":
            command.extend(["--expected-release-id", installation.package_root.name])
        elif parent.parent.name == "releases":
            command.extend(["--expected-release-id", parent.name])
    return command


def main(argv: list[str], *, package_root: Path, install_root: str | Path, group: str = "agent") -> int:
    args = None
    try:
        args = parse_arguments(argv, group)
        request = connection_request(args)
        if request.remote_host is not None:
            launcher._validate_remote_terminal_request(request)
        from .installation_maintenance import assert_installation_available
        try:
            assert_installation_available(install_root)
        except RuntimeError as error:
            raise launcher.CoRAgentHostError(str(error), code="installation_maintenance_required", exit_code=1) from error
        installation = launcher.resolve_installation(package_root, install_root)
        require_guarded_installation(installation.root)
        request = launcher.resolve_remote_terminal_request(installation, request)
        # No Pi imports, workspace initialization, session selection or local
        # registry: even status/result use only the selected Host's API.
        socket_path = None if request.remote_host else launcher.ensure_host_running(installation)
        launcher.exec_pi(build_agent_command(installation, request, args, socket_path=socket_path), installation.root)
        return 0
    except (launcher.CoRAgentHostError, SessionGuardError, OSError, ValueError, RuntimeError) as exc:
        raw_exit = getattr(exc, "exit_code", 1)
        code = getattr(exc, "code", None) or ("invalid_request" if raw_exit == 2 else "startup_failed")
        exit_code = 2 if (code == "invalid_request" or raw_exit == 2) else 1
        retryable = bool(getattr(exc, "retryable", False)) or code == "host_release_mismatch"
        print(json.dumps({"schema_version": "coragent-session-cli/1" if group == "session" else "coragent-delegation/1", "ok": False,
                          "operation": argv[0] if argv else None,
                          **({"workspace_id": args.workspace, "session_id": args.session_id}
                             if group == "session" and args else {}),
                          "error": {"code": code,
                                    "message": str(exc), "retryable": retryable}}, ensure_ascii=False))
        return exit_code
