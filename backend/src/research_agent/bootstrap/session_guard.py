"""Pre-open guards for workspace-local Pi history, independent of research state."""

from __future__ import annotations

from research_agent.bootstrap.layout import paths as app_paths

import fcntl
import hashlib
import json
import os
import re
import stat
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path

CONTRACT = "coragent-session-guard/1"
SESSION_ID = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._-]{0,158}[A-Za-z0-9])?$")
HEADER_LIMIT = 64 * 1024
_PROC_ROOT = Path("/proc")


class SessionGuardError(RuntimeError):
    def __init__(self, message: str, *, code: str = "session_guard_invalid"):
        super().__init__(message)
        self.code = code


def installation_is_guarded(installation: Path) -> bool:
    path = app_paths(installation).install_state
    if not path.exists() and not path.is_symlink():
        return False
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise SessionGuardError("cannot read installation guard state") from exc
    try:
        with os.fdopen(descriptor, "rb") as handle:
            info = os.fstat(handle.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or info.st_mode & 0o077 or info.st_nlink != 1 or info.st_size > HEADER_LIMIT):
                raise SessionGuardError("installation guard state is not an owner-only regular file")
            value = json.loads(handle.read(HEADER_LIMIT + 1))
        if not isinstance(value, dict) or value.get("session_guard_contract") != CONTRACT:
            return False
        package_root = value.get("package_root")
        if (value.get("schema_version") != "coragent-package-install/1"
                or not isinstance(package_root, str)
                or Path(package_root).parent != installation.resolve() / "./releases"
                or Path(package_root).name != value.get("current_release_id")):
            raise SessionGuardError("installation guard state does not match this installation")
        return True
    except (OSError, ValueError) as exc:
        raise SessionGuardError("invalid installation guard state") from exc


def require_guarded_installation(installation: Path) -> None:
    if not installation_is_guarded(installation):
        raise SessionGuardError(
            "installation guard upgrade is incomplete; no selected CoRAgent Package release is safe to use; "
            "run the Package installer after closing old CoRAgent writers",
            code="session_guard_upgrade_required",
        )


@contextmanager
def guard_installation_upgrade(installation: Path) -> Iterator[None]:
    """Serialize activation against the running installation Host."""
    descriptor = acquire_directory_guard(installation, installation, exclusive=True)
    try:
        yield
    finally:
        os.close(descriptor)


def _ensure_workspace_pi_root(workspace: Path) -> Path:
    """Create the workspace Pi state directory before opening its Root lock.

    Workspaces created by older CoRAgent releases may contain research data without
    the newer ``.pi`` directory.  ``os.open(..., O_CREAT)`` cannot create the
    lock's parent, so initialize that one directory while preserving the
    symlink and type checks used by normal workspace startup.
    """

    pi_root = workspace / ".pi"
    if pi_root.is_symlink():
        raise SessionGuardError(f"workspace Pi state path cannot be a symbolic link: {pi_root}")
    try:
        pi_root.mkdir(mode=0o700, exist_ok=True)
    except OSError as exc:
        raise SessionGuardError(f"cannot create workspace Pi state directory: {pi_root}") from exc
    if not pi_root.is_dir():
        raise SessionGuardError(f"workspace Pi state path is not a directory: {pi_root}")
    try:
        pi_root.chmod(0o700)
    except OSError as exc:
        raise SessionGuardError(f"cannot secure workspace Pi state directory: {pi_root}") from exc
    return pi_root


def guard_directory(installation: Path, workspace: Path) -> Path:
    key = hashlib.sha256(os.fsencode(workspace)).hexdigest()
    from research_agent.bootstrap.layout import paths
    return paths(installation).guards / key


def session_lock_path(installation: Path, workspace: Path, session_id: str) -> Path:
    return guard_directory(installation, workspace) / (
        "session-" + hashlib.sha256(session_id.encode("utf-8")).hexdigest() + ".lock"
    )


def acquire_directory_guard(installation: Path, workspace: Path, *, exclusive: bool = False) -> int:
    directory = guard_directory(installation, workspace)
    if not directory.is_absolute():
        raise SessionGuardError(f"session guard directory must be absolute: {directory}")
    current = Path(directory.anchor)
    for part in directory.parts[1:]:
        current = current / part
        if current.is_symlink():
            raise SessionGuardError("session guard directory cannot be a symbolic link")
        current.mkdir(mode=0o700, exist_ok=True)
        if not current.is_dir():
            raise SessionGuardError("invalid session guard directory")
    return _acquire(directory / "directory.lock", exclusive=exclusive)


def acquire_session_guard(installation: Path, workspace: Path, session_id: str, mode: str) -> int:
    if not SESSION_ID.fullmatch(session_id):
        raise SessionGuardError("invalid session ID")
    descriptor = _acquire(session_lock_path(installation, workspace, session_id), exclusive=True)
    try:
        identity = {
            "contract": CONTRACT,
            "pid": os.getpid(),
            "workspace": str(workspace),
            "sessionId": session_id,
            "accessMode": mode,
        }
        os.ftruncate(descriptor, 0)
        os.write(descriptor, json.dumps(identity).encode("ascii"))
        os.fsync(descriptor)
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


def _acquire(path: Path, *, exclusive: bool) -> int:
    flags = os.O_RDWR | os.O_CREAT | os.O_NONBLOCK | os.O_NOFOLLOW
    try:
        descriptor = os.open(path, flags, 0o600)
    except OSError as exc:
        raise SessionGuardError(f"cannot open session guard: {path.name}") from exc
    try:
        opened = os.fstat(descriptor)
        current = path.lstat()
        if (not stat.S_ISREG(opened.st_mode) or opened.st_uid != os.getuid()
                or opened.st_mode & 0o077 or opened.st_nlink != 1
                or (opened.st_dev, opened.st_ino) != (current.st_dev, current.st_ino)):
            raise SessionGuardError("session guard is not an owner-only regular file")
        try:
            fcntl.flock(descriptor, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise SessionGuardError(
                "session writer or lifecycle operation is active; close its runtime before reopening",
                code="session_writer_active",
            ) from exc
        os.set_inheritable(descriptor, True)
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


def assert_no_unguarded_writers(workspace: Path) -> None:
    """Installer-only process inspection; never used for normal session startup."""
    try:
        processes = list(_PROC_ROOT.iterdir())
    except OSError as exc:
        raise SessionGuardError(
            "session writer inspection requires readable Linux /proc", code="session_writer_inspection_failed"
        ) from exc
    for process in processes:
        if not process.name.isdecimal() or int(process.name) == os.getpid():
            continue
        try:
            if process.stat().st_uid != os.getuid():
                continue
            arguments = (process / "cmdline").read_bytes().split(b"\0")
            bound_to_workspace = _uses_workspace_sessions(process, workspace, arguments)
            # Pi replaces its original argv with this process title after startup.
            if not bound_to_workspace and arguments[0] != b"pi":
                continue
            environment = (process / "environ").read_bytes().split(b"\0")
            values = dict(item.split(b"=", 1) for item in environment if b"=" in item)
            if not bound_to_workspace and values.get(b"CORAGENT_WORKSPACE_ROOT") != os.fsencode(workspace):
                continue
            if (values.get(b"CORAGENT_WORKSPACE_ROOT") == os.fsencode(workspace)
                    and values.get(b"CORAGENT_SESSION_GUARD") == CONTRACT.encode()):
                continue
            raise SessionGuardError(
                f"unguarded CoRAgent writer pid {process.name} is still open; exit it before upgrading",
                code="session_writer_active",
            )
        except (FileNotFoundError, ProcessLookupError):
            continue
        except SessionGuardError:
            raise
        except (OSError, ValueError, RuntimeError) as exc:
            raise SessionGuardError(
                f"cannot verify existing workspace writers (pid {process.name})",
                code="session_writer_inspection_failed",
            ) from exc


def _uses_workspace_sessions(process: Path, workspace: Path, arguments: list[bytes]) -> bool:
    # CoRAgent always binds Pi with --session-dir. Inspect that public binding before
    # cwd/environ: unrelated privileged user services may deny those reads.
    expected = workspace / ".pi" / "sessions"
    for index, argument in enumerate(arguments):
        if argument == b"--session-dir":
            value = arguments[index + 1] if index + 1 < len(arguments) else b""
        elif argument.startswith(b"--session-dir="):
            value = argument.removeprefix(b"--session-dir=")
        else:
            continue
        if not value:
            raise SessionGuardError(
                f"cannot verify session directory of pid {process.name}",
                code="session_writer_inspection_failed",
            )
        directory = Path(os.fsdecode(value))
        if not directory.is_absolute():
            directory = (process / "cwd").resolve(strict=True) / directory
        if directory.resolve() == expected:
            return True
    return False


def select_session(
    workspace: Path,
    arguments: list[str],
    *,
    default_continue: bool = False,
) -> tuple[str | None, list[str]]:
    """Resolve persisted sessions before Pi opens them; leave new IDs to Pi."""
    selectors: list[tuple[str, str | None]] = []
    remaining: list[str] = []
    index = 0
    while index < len(arguments):
        argument = arguments[index]
        option, _, inline = argument.partition("=")
        if option in {"--resume", "-r", "--fork", "--session-dir", "--no-session"}:
            raise SessionGuardError(f"{option} is not supported by guarded CoRAgent; reopen with --session-id <id>")
        if option in {"--session-id", "--session"}:
            if not inline:
                index += 1
                if index >= len(arguments):
                    raise SessionGuardError(f"{option} requires a value")
                inline = arguments[index]
            selectors.append((option, inline))
        elif option in {"--continue", "-c"}:
            selectors.append(("--continue", None))
        else:
            remaining.append(argument)
        index += 1
    if len(selectors) > 1:
        raise SessionGuardError("choose exactly one session selector")
    if not selectors and default_continue:
        selectors.append(("--continue", None))
    sessions = _session_headers(workspace)
    selected_id: str | None
    if not selectors:
        selected_id = None
    else:
        option, value = selectors[0]
        if option == "--continue":
            selected_id = max(sessions, key=lambda row: row[2])[0] if sessions else None
            if selected_id is None:
                remaining.append("--continue")
        elif option == "--session":
            candidate = Path(value or "").expanduser()
            if not candidate.is_absolute():
                candidate = workspace / candidate
            matches = [row for row in sessions if row[1] == candidate.absolute() or row[0] == value]
            if len(matches) != 1:
                raise SessionGuardError("--session requires one existing workspace-local file or exact ID")
            selected_id = matches[0][0]
        else:
            selected_id = value or ""
    if selected_id is not None and not SESSION_ID.fullmatch(selected_id):
        raise SessionGuardError("invalid session ID")
    if selected_id is None:
        return None, remaining
    return selected_id, [*remaining, "--session-id", selected_id]


def _session_headers(workspace: Path) -> list[tuple[str, Path, int]]:
    directory = workspace / ".pi" / "sessions"
    if directory.is_symlink() or directory.parent.is_symlink():
        raise SessionGuardError("Pi history directory cannot be a symbolic link")
    if not directory.exists():
        return []
    sessions: list[tuple[str, Path, int]] = []
    ids: set[str] = set()
    for path in directory.glob("*.jsonl"):
        try:
            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError as exc:
            raise SessionGuardError(f"cannot safely read Pi history: {path.name}") from exc
        with os.fdopen(descriptor, "rb") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise SessionGuardError("invalid Pi history file")
            try:
                header = json.loads(handle.readline(HEADER_LIMIT + 1))
            except (ValueError, UnicodeError) as exc:
                raise SessionGuardError(f"invalid Pi session header: {path.name}") from exc
        if not isinstance(header, dict) or header.get("type") != "session":
            raise SessionGuardError(f"invalid Pi session header: {path.name}")
        session_id = header.get("id")
        if not isinstance(session_id, str) or not SESSION_ID.fullmatch(session_id):
            raise SessionGuardError("invalid persisted session ID")
        if not isinstance(header.get("cwd"), str) or Path(header["cwd"]).resolve() != workspace:
            raise SessionGuardError("Pi session belongs to a different workspace")
        if session_id in ids:
            raise SessionGuardError("duplicate Pi session ID; inspect history before reopening")
        ids.add(session_id)
        sessions.append((session_id, path, info.st_mtime_ns))
    return sessions
