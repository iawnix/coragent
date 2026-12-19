"""Command and file access, independently of the task scheduler."""
from __future__ import annotations

import os
from pathlib import Path, PurePosixPath
import shlex
import shutil
import stat

from .environment import _capture, ssh_config_args
from .process_environment import supervisor_environment


def _has_symlink_below(boundary: Path, target: Path) -> bool:
    try:
        relative = target.relative_to(boundary)
    except ValueError:
        return True
    current = boundary
    for part in relative.parts:
        current = current / part
        try:
            if stat.S_ISLNK(current.lstat().st_mode):
                return True
        except FileNotFoundError:
            break
        except OSError:
            return True
    return False


def _raise_walk_error(exc):
    raise exc


class LocalTransport:
    name = "local"

    def __init__(self, config):
        self.timeout = int(config.get("command_timeout_seconds", 60))
        self.raw_root = Path(os.path.abspath(config["work_root"]))
        self.root = self.raw_root.resolve()

    def run(self, script, *, check=True):
        result = _capture(["/bin/sh", "-c", script], env=supervisor_environment(), timeout=self.timeout)
        if check:
            result.check_returncode()
        return result

    def copy(self, source: Path, destination: str):
        target = Path(destination)
        if source.is_dir():
            if target.resolve().is_relative_to(source.resolve()):
                raise ValueError("execution directory must be outside the controller job directory")
            shutil.copytree(source, target, dirs_exist_ok=True, symlinks=True)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target, follow_symlinks=False)

    def pull(self, source: str, destination: Path, *, recursive=False, root_dir: str | None = None):
        if root_dir is not None:
            raw_boundary = Path(os.path.abspath(root_dir))
            if raw_boundary.is_symlink() or not raw_boundary.resolve().is_relative_to(self.root):
                raise ValueError("local execution directory escapes execution storage or is a symlink")
            boundary = raw_boundary.resolve()
        else:
            raw_boundary = self.raw_root
            boundary = self.root
        path = Path(os.path.abspath(source))
        try:
            st = path.lstat()
        except FileNotFoundError:
            return False
        try:
            relative = path.relative_to(boundary)
        except ValueError:
            try:
                relative = path.relative_to(raw_boundary)
            except ValueError:
                relative = None
        if (relative is None or stat.S_ISLNK(st.st_mode)
                or _has_symlink_below(boundary, boundary / relative)
                or not path.resolve().is_relative_to(boundary)
                or destination.is_symlink()):
            raise ValueError("local output transfer escapes execution storage or targets a symlink")
        if recursive:
            if not stat.S_ISDIR(st.st_mode):
                raise ValueError("local recursive output is not a directory")
            for current, dirs, filenames in os.walk(path, followlinks=False, onerror=_raise_walk_error):
                current_path = Path(current)
                for name in dirs:
                    child = current_path / name
                    if child.is_symlink():
                        raise ValueError("local output directory contains a symlink")
                    target = destination / child.relative_to(path)
                    if target.is_symlink():
                        raise ValueError("local output destination contains a symlink")
                for name in filenames:
                    child = current_path / name
                    child_st = child.lstat()
                    if stat.S_ISLNK(child_st.st_mode):
                        raise ValueError("local output directory contains a symlink")
                    if not stat.S_ISREG(child_st.st_mode):
                        raise ValueError("local output directory contains a non-regular file")
                    target = destination / child.relative_to(path)
                    if target.is_symlink():
                        raise ValueError("local output destination contains a symlink")
            destination.parent.mkdir(parents=True, exist_ok=True)
            try:
                shutil.copytree(path, destination, dirs_exist_ok=True, symlinks=False)
            except shutil.Error as exc:
                if "Permission denied" in str(exc) or "Operation not permitted" in str(exc):
                    raise PermissionError(str(exc)) from exc
                raise OSError(str(exc)) from exc
            return True
        if stat.S_ISDIR(st.st_mode):
            raise ValueError("output_is_directory: declared file path is a directory, not a regular file; use recursive=true or declare a file inside it")
        if not stat.S_ISREG(st.st_mode):
            raise ValueError("local output is not a regular file")
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, destination, follow_symlinks=False)
        return True


class SSHTransport:
    name = "ssh"

    def __init__(self, config, *, capture=_capture):
        self.capture = capture
        self.host = config["ssh_host"]
        self.ssh_config = config.get("ssh_config")
        self.connect_timeout = int(config.get("connect_timeout_seconds", 15))
        self.timeout = int(config.get("command_timeout_seconds", 60))
        self.transfer_timeout = int(config.get("transfer_timeout_seconds", 3600))

    def argv(self):
        command = ["ssh", "-o", f"ConnectTimeout={self.connect_timeout}", "-o", "BatchMode=yes"]
        command.extend(ssh_config_args(self.ssh_config))
        return [*command, self.host]

    def run(self, script, *, check=True):
        result = self.capture([*self.argv(), f"sh -lc {shlex.quote(script)}"], timeout=self.timeout)
        if check:
            result.check_returncode()
        return result

    def copy(self, source: Path, destination: str):
        command = ["rsync", "-a", "--checksum", "--partial-dir=.coragent-transfer", "--delay-updates", "--protect-args", "-e", shlex.join(self.argv()[:-1])]
        target = f"{self.host}:{destination}" + ("/" if source.is_dir() else "")
        command.extend([str(source) + ("/" if source.is_dir() else ""), target])
        self.capture(command, timeout=self.transfer_timeout).check_returncode()

    def pull(self, source: str, destination: Path, *, recursive=False, root_dir: str | None = None):
        if destination.is_symlink():
            raise ValueError("remote output destination is a symlink")
        src_path = PurePosixPath(source)
        if ".." in src_path.parts:
            raise ValueError("remote output path escapes execution storage")
        parent_dir = str(src_path.parent)
        checks = [
            f"src={shlex.quote(source)}",
            f"parent={shlex.quote(parent_dir)}",
            'if [ -d "$parent" ] && { [ ! -r "$parent" ] || [ ! -x "$parent" ]; }; then exit 6; fi',
            'if [ ! -e "$src" ] && [ ! -L "$src" ]; then exit 3; fi',
        ]
        if root_dir is not None:
            base_path = PurePosixPath(root_dir.rstrip("/") or "/")
            try:
                rel_parts = src_path.relative_to(base_path).parts
            except ValueError as exc:
                raise ValueError("remote output path escapes execution directory") from exc
            checks.append(f"cur={shlex.quote(str(base_path))}")
            checks.append('if [ -L "$cur" ]; then exit 4; fi')
            for part in rel_parts:
                checks.append(f"cur=\"$cur/\"$(printf %s {shlex.quote(part)})")
                checks.append('if [ -L "$cur" ]; then exit 4; fi')
        else:
            checks.append('if [ -L "$src" ]; then exit 4; fi')
        if recursive:
            checks.append('[ -d "$src" ] && [ ! -L "$src" ] || exit 4')
            checks.append('[ -r "$src" ] && [ -x "$src" ] || exit 6')
            checks.append('bad=$(find "$src" \\( -type l -o \\( ! -type f -a ! -type d \\) \\) -print -quit)')
            checks.append('[ -z "$bad" ] || exit 4')
        else:
            checks.append('if [ -d "$src" ] && [ ! -L "$src" ]; then exit 5; fi')
            checks.append('[ -f "$src" ] && [ ! -L "$src" ] || exit 4')
            checks.append('[ -r "$src" ] || exit 6')
        probe = self.run("; ".join(checks), check=False)
        if probe.returncode == 3:
            return False
        if probe.returncode == 5:
            raise ValueError("output_is_directory: declared file path is a directory, not a regular file; use recursive=true or declare a file inside it")
        if probe.returncode == 6:
            raise PermissionError(f"remote output is not readable: {source}")
        if probe.returncode == 4:
            raise ValueError("remote output transfer escapes execution storage, contains a symlink, or is not a regular file")
        if probe.returncode != 0:
            probe.check_returncode()
        destination.parent.mkdir(parents=True, exist_ok=True)
        flags = ["-r", "-t"] if recursive else ["-t"]
        command = ["rsync", *flags, "--checksum", "--partial-dir=.coragent-transfer", "--delay-updates", "--protect-args", "-e", shlex.join(self.argv()[:-1]),
                   f"{self.host}:{source}" + ("/" if recursive else ""),
                   str(destination) + ("/" if recursive else "")]
        self.capture(command, timeout=self.transfer_timeout).check_returncode()
        return True
