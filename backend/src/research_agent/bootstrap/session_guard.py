"""Pre-open guards for workspace-local Pi history, independent of research state."""

from __future__ import annotations

from research_agent.bootstrap.layout import paths as app_paths

import fcntl
import hashlib
import json
import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

CONTRACT = "coragent-session-guard/1"
HEADER_LIMIT = 64 * 1024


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


def guard_directory(installation: Path, workspace: Path) -> Path:
    key = hashlib.sha256(os.fsencode(workspace)).hexdigest()
    from research_agent.bootstrap.layout import paths
    return paths(installation).guards / key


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
