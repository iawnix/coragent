"""Shared Conda package cache repair helpers for production and test installers."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys


def conda_cache_dirs(env: dict[str, str] | None = None) -> list[Path]:
    source = env if env is not None else os.environ
    raw = source.get("CONDA_PKGS_DIRS", "")
    dirs = [Path(item).expanduser() for item in raw.split(os.pathsep) if item.strip()]
    return [path for path in dirs if path.is_dir()]


def repair_conda_pycache_entries(cache: Path) -> int:
    """Restore omitted bytecode placeholders in extracted Conda packages.

    Recent conda-forge archives can list generated ``__pycache__`` files in
    ``info/paths.json`` while omitting those files from the archive. Conda
    then refuses to link an otherwise valid package because the manifest and
    extracted tree disagree. Empty placeholders are safe: Python compiles
    source files on demand and these files are never imported as bytecode.
    """
    repaired = 0
    if not cache.is_dir():
        return 0
    for metadata in cache.glob("*/info/paths.json"):
        try:
            paths = json.loads(metadata.read_text(encoding="utf-8")).get("paths", [])
        except (OSError, ValueError, TypeError):
            continue
        package = metadata.parent.parent
        for entry in paths:
            relative = entry.get("_path") if isinstance(entry, dict) else None
            if not relative or "__pycache__" not in relative or not relative.endswith(".pyc"):
                continue
            destination = package / relative
            if destination.exists():
                continue
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(b"")
            repaired += 1
    return repaired


def repair_all_conda_caches(conda_executable: str | Path | None = None, env: dict[str, str] | None = None) -> int:
    candidates = list(conda_cache_dirs(env))
    if conda_executable is not None:
        exe = Path(conda_executable).resolve()
        for parent in exe.parents:
            pkgs = parent / "pkgs"
            if pkgs.is_dir() and pkgs not in candidates:
                candidates.append(pkgs)
                break
    home_pkgs = Path.home() / ".conda/pkgs"
    if home_pkgs.is_dir() and home_pkgs not in candidates:
        candidates.append(home_pkgs)
    total = 0
    for cache in candidates:
        total += repair_conda_pycache_entries(cache)
    return total


def run_conda_with_pycache_repair(
    command: list[str],
    *,
    conda_executable: str | Path,
    offline: bool = False,
    env: dict[str, str] | None = None,
    stdout=None,
    stderr=None,
) -> subprocess.CompletedProcess[str]:
    """Execute Conda create/install with automatic __pycache__ placeholder repair."""
    stdout = sys.stderr if stdout is None else stdout
    stderr = sys.stderr if stderr is None else stderr
    if offline:
        repair_all_conda_caches(conda_executable, env)
        cmd = command if "--offline" in command else [*command, "--offline"]
        return subprocess.run(cmd, env=env, text=True, stdout=stdout, stderr=stderr, check=False)
    download = subprocess.run([*command, "--download-only"], env=env, text=True, stdout=stdout, stderr=stderr, check=False)
    if download.returncode == 0:
        repair_all_conda_caches(conda_executable, env)
        return subprocess.run([*command, "--offline"], env=env, text=True, stdout=stdout, stderr=stderr, check=False)
    # Fallback for conda/mamba wrappers that do not support --download-only.
    repair_all_conda_caches(conda_executable, env)
    return subprocess.run(command, env=env, text=True, stdout=stdout, stderr=stderr, check=False)
