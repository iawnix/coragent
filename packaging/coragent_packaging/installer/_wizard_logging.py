"""Preflight checks, installation inspection, private file I/O, and diagnostic logging."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path

from research_agent.bootstrap.layout import paths as app_paths

from coragent_packaging.installer._installation_metadata import read_installation_metadata
from coragent_packaging.installer._terminal_ui import Spinner, field, section

ROOT = Path(__file__).resolve().parents[3]
PROGRESS_PREFIX = "@@coragent-progress@@"
MINIMUM_NODE_VERSION = (22, 19, 0)


def detect_conda_root() -> str:
    for env_var in ("CORAGENT_CONDA_ROOT",):
        root = (os.environ.get(env_var) or "").strip()
        if root and Path(root).expanduser().is_dir():
            return str(Path(root).expanduser().resolve())
    for env_var in ("CORAGENT_CONDA_EXE", "CONDA_EXE"):
        configured = (os.environ.get(env_var) or "").strip()
        if configured and Path(configured).expanduser().is_file():
            return str(Path(configured).expanduser().resolve().parent.parent)
    conda = shutil.which("mamba") or shutil.which("conda")
    return str(Path(conda).resolve().parent.parent) if conda else ""


def _resolve_preflight_conda() -> str | None:
    exe = (os.environ.get("CORAGENT_CONDA_EXE") or os.environ.get("CONDA_EXE") or "").strip()
    if exe and Path(exe).expanduser().is_file():
        return str(Path(exe).expanduser().resolve())
    conda_root = (os.environ.get("CORAGENT_CONDA_ROOT") or "").strip()
    if conda_root:
        root_path = Path(conda_root).expanduser().resolve()
        for rel in ("condabin/mamba", "bin/mamba", "condabin/conda", "bin/conda"):
            candidate = root_path / rel
            if candidate.is_file():
                return str(candidate)
    return shutil.which("mamba") or shutil.which("conda")


def _command_output(command: list[str]) -> tuple[bool, str]:
    try:
        completed = subprocess.run(command, text=True, capture_output=True, timeout=10, check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        return False, str(error)
    output = (completed.stdout or completed.stderr).strip().splitlines()
    return completed.returncode == 0, output[0] if output else "unavailable"


def collect_preflight() -> list[dict[str, object]]:
    python_ok = sys.version_info >= (3, 11)
    checks: list[dict[str, object]] = [
        {
            "key": "python",
            "label": "Python",
            "ok": python_ok,
            "required": True,
            "detail": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
        }
    ]
    git = shutil.which("git")
    git_ok, git_version = _command_output([git, "--version"]) if git else (False, "not found")
    checks.append({"key": "git", "label": "Git", "ok": git_ok, "required": True, "detail": git_version})

    node = shutil.which("node")
    node_ok, node_version = _command_output([node, "-p", "process.versions.node"]) if node else (False, "not found")
    match = re.match(r"^(\d+)\.(\d+)\.(\d+)", node_version)
    if node_ok and match:
        node_ok = tuple(int(part) for part in match.groups()) >= MINIMUM_NODE_VERSION
    else:
        node_ok = False
    node_detail = node_version if node_ok else f"{node_version} (requires >=22.19.0)"
    checks.append({"key": "node", "label": "Node.js", "ok": node_ok, "required": True, "detail": node_detail})

    npm = shutil.which("npm")
    npm_ok, npm_version = _command_output([npm, "--version"]) if npm else (False, "not found")
    checks.append({"key": "npm", "label": "npm", "ok": npm_ok, "required": True, "detail": npm_version})

    for key, candidates in (("rg", ("rg",)), ("fd", ("fd", "fdfind"))):
        executable = next((path for name in candidates if (path := shutil.which(name))), None)
        ready, version = _command_output([executable, "--version"]) if executable else (False, "not found")
        checks.append(
            {
                "key": key,
                "label": key,
                "ok": ready,
                "required": True,
                "detail": f"{executable}: {version}" if executable else version,
            }
        )

    conda = _resolve_preflight_conda()
    conda_ok, conda_version = _command_output([conda, "--version"]) if conda else (False, "not found")
    if not conda_ok:
        conda_version += " (needed when the managed base runtime must be created)"
    checks.append({"key": "conda", "label": "Conda/Mamba", "ok": conda_ok, "required": True, "detail": conda_version})
    return checks


def _package_has_bundled_pi_runtime(manifest_path: str | None) -> bool:
    if not manifest_path:
        return False
    try:
        manifest = json.loads(Path(manifest_path).expanduser().read_text(encoding="utf-8"))
        return (
            isinstance(manifest, dict)
            and isinstance(manifest.get("components"), dict)
            and "pi_runtime" in manifest["components"]
        )
    except (OSError, json.JSONDecodeError):
        return False


def show_preflight(
    checks: list[dict[str, object]],
    *,
    require_conda: bool = True,
    require_git: bool = True,
    require_npm: bool = True,
) -> None:
    section("System check")
    for check in checks:
        key = check["key"]
        required = (
            bool(check["required"])
            and (require_conda or key != "conda")
            and (require_git or key != "git")
            and (require_npm or key != "npm")
        )
        tone = "success" if check["ok"] else ("danger" if required else "warning")
        state = "ready" if check["ok"] else "unavailable"
        field(str(check["label"]), f"{state} - {check['detail']}", tone=tone)


def require_preflight(
    checks: list[dict[str, object]],
    *,
    require_conda: bool = True,
    require_git: bool = True,
    require_npm: bool = True,
) -> None:
    required = {"python", "git", "node", "npm", "conda", "rg", "fd"}
    if not require_conda:
        required.remove("conda")
    if not require_git:
        required.remove("git")
    if not require_npm:
        required.remove("npm")
    failed = [str(check["label"]) for check in checks if check["key"] in required and not check["ok"]]
    if failed:
        raise RuntimeError("missing or unsupported installation prerequisites: " + ", ".join(failed))


def inspect_installation(root: Path) -> dict[str, str | None]:
    package_home = root
    state_path = app_paths(root).install_state
    try:
        metadata = read_installation_metadata(root)
    except ValueError as error:
        raise RuntimeError(str(error)) from error
    if not metadata["state_present"]:
        if metadata["owned"]:
            return {"operation": "restore", "release_id": None}
        research_agent_like = [root / "coragent", root / "current", root / "bin", root / "releases"]
        if any(path.exists() or path.is_symlink() for path in research_agent_like):
            raise RuntimeError(
                f"installation-like files exist without trusted package state in {root}; "
                "choose a dedicated empty directory or remove the stale files"
            )
        return {"operation": "install", "release_id": None}

    release_id = metadata["release_id"]
    if not isinstance(release_id, str):
        raise RuntimeError(f"installed package state is invalid: {state_path}")
    release = package_home / "releases" / release_id
    current = package_home / "current"
    if (
        not release.is_dir()
        or release.is_symlink()
        or not current.is_symlink()
        or current.resolve() != release.resolve()
    ):
        raise RuntimeError(f"installed package selection is inconsistent: {state_path}")
    return {"operation": "update", "release_id": release_id}


def _ensure_private_directory(path: Path) -> None:
    if path.exists() or path.is_symlink():
        if path.is_symlink() or not path.is_dir():
            raise ValueError(f"private directory must be a physical directory: {path}")
    else:
        path.mkdir(mode=0o700, parents=True)
    path.chmod(0o700)


def _write_private_text(path: Path, content: str) -> None:
    if path.is_symlink():
        raise ValueError(f"configuration file cannot be a symbolic link: {path}")
    _ensure_private_directory(path.parent)
    descriptor, temporary_name = tempfile.mkstemp(prefix=".configuration-", dir=path.parent)
    temporary = Path(temporary_name)
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            descriptor = -1
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        os.chmod(path, 0o600)
    finally:
        if descriptor != -1:
            os.close(descriptor)
        if temporary.exists():
            temporary.unlink()


def _write_private_config_bytes(raw: bytes, destination: Path) -> None:
    root = destination.parent
    _ensure_private_directory(root)
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{destination.name}.", dir=root)
    temporary = Path(temporary_name)
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "wb") as handle:
            descriptor = -1
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, destination)
        os.chmod(destination, 0o600)
    finally:
        if descriptor != -1:
            os.close(descriptor)
        temporary.unlink(missing_ok=True)
    return None


def _install_log_path(install_root: Path, *, now: datetime | None = None) -> Path:
    """Return the owner-only, date-addressable installer log path."""
    root = install_root.expanduser().resolve()
    log_root = app_paths(root).log
    _ensure_private_directory(app_paths(root).generated)
    _ensure_private_directory(log_root)
    current = now or datetime.now()
    return log_root / f"install.{current.strftime('%Y.%m.%d')}.log"


def _append_log_file(destination: Path, source: Path) -> None:
    """Append a temporary run log, separating repeated runs on one date."""
    if destination.is_symlink() or (destination.exists() and not destination.is_file()):
        raise RuntimeError(f"installer log path must be a physical file: {destination}")
    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    destination.parent.chmod(0o700)
    existed = destination.exists()
    with destination.open("ab" if existed else "wb") as output, source.open("rb") as input_file:
        if existed and destination.stat().st_size:
            output.write(
                f"\n===== install run {datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')} =====\n".encode()
            )
        shutil.copyfileobj(input_file, output)
        output.flush()
        os.fsync(output.fileno())
    os.chmod(destination, 0o600)


def append_install_log(install_root: Path, *lines: str) -> Path:
    """Record final installer state without writing secret values."""
    path = _install_log_path(install_root)
    descriptor, temporary_name = tempfile.mkstemp(prefix=".install-summary-", dir=path.parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            descriptor = -1
            handle.write("\n".join(lines).rstrip() + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        _append_log_file(path, temporary)
    finally:
        if descriptor != -1:
            os.close(descriptor)
        temporary.unlink(missing_ok=True)
    return path


def run_logged_install(
    command: list[str],
    install_root: Path,
    *,
    show_progress: bool = True,
) -> dict[str, object]:
    install_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    layout = app_paths(install_root)
    log_root = layout.log
    for directory in (layout.state, log_root):
        if directory.exists() or directory.is_symlink():
            if directory.is_symlink() or not directory.is_dir():
                raise RuntimeError(f"installer log path must be a physical directory: {directory}")
        else:
            directory.mkdir(mode=0o700, parents=True)
        directory.chmod(0o700)
    descriptor, temporary_name = tempfile.mkstemp(prefix=".install-", suffix=".log", dir=log_root)
    os.chmod(temporary_name, 0o600)
    temporary = Path(temporary_name)
    stderr_lines: list[str] = []
    stdout = ""
    returncode = 1
    activity = Spinner("Starting the CoRAgent package installation", stream=sys.stderr, enabled=show_progress)
    activity.start()
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as log:
            log.write("CoRAgent installation diagnostic log\n")
            log.write(f"started_at_utc={datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')}\n")
            log.write(f"command={shlex.join(command)}\n\n")
            process = subprocess.Popen(
                command,
                cwd=ROOT,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=1,
            )

            def relay_stderr() -> None:
                assert process.stderr is not None
                for line in process.stderr:
                    stderr_lines.append(line)
                    log.write(line)
                    log.flush()
                    if line.startswith(PROGRESS_PREFIX):
                        activity.update(line.removeprefix(PROGRESS_PREFIX).strip())

            relay = threading.Thread(target=relay_stderr, daemon=True)
            relay.start()
            assert process.stdout is not None
            try:
                stdout = process.stdout.read()
                returncode = process.wait()
            except BaseException:
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()
                relay.join()
                raise
            else:
                relay.join()
            if stdout:
                log.write("\nstdout:\n")
                log.write(stdout)
            log.flush()
            os.fsync(log.fileno())
        if returncode == 0:
            try:
                result = json.loads(stdout)
            except json.JSONDecodeError as error:
                stderr_lines.append(f"installer returned invalid JSON: {error}\n")
            else:
                if not isinstance(result, dict):
                    stderr_lines.append("installer returned a non-object JSON result\n")
                else:
                    _append_log_file(_install_log_path(install_root), temporary)
                    temporary.unlink(missing_ok=True)
                    activity.succeed("CoRAgent package installed")
                    return result
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
        failure_log = log_root / f"install-failure-{stamp}.log"
        _append_log_file(_install_log_path(install_root), temporary)
        os.replace(temporary, failure_log)
        details = [line.strip() for line in stderr_lines if line.strip() and not line.startswith(PROGRESS_PREFIX)]
        summary = details[-1] if details else f"installer process exited with status {returncode}"
        raise RuntimeError(f"{summary}\nDiagnostic log: {failure_log}")
    except BaseException:
        activity.fail("CoRAgent package installation failed")
        if temporary.exists():
            temporary.unlink()
        raise
