"""Discovery and integrity verification for optional CoRAgent Domain Packs.

Core CoRAgent runs with zero Domain Packs installed. Optional packs (such as
``chemical``) are self-contained directories declaring ``pack.json``
(``coragent-domain-pack/1``) and a SHA-256 resource manifest
(``resources.json``). Both Python and Node apply the same discovery order and
integrity rules.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path, PurePosixPath
from typing import Any, Iterable

from research_agent.foundation.path_safety import path_has_symlink, resolve_package_root

PACK_SCHEMA = "coragent-domain-pack/1"
RESOURCES_SCHEMA = "coragent-resources/1"
PACK_DIRS_ENV = "CORAGENT_PACK_DIRS"
INSTALL_ROOT_ENV = "CORAGENT_INSTALL_ROOT"
PACK_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


def _owned_relative(root: Path, value: str, *, allow_dot: bool = False) -> Path:
    if not isinstance(value, str) or not value or "\\" in value:
        raise ValueError(f"domain pack path is invalid: {value!r}")
    rel = PurePosixPath(value)
    if rel.is_absolute() or ".." in rel.parts:
        raise ValueError(f"domain pack path escapes pack root: {value}")
    if value == ".":
        if not allow_dot:
            raise ValueError("domain pack file path cannot be '.'")
        return root
    if rel.as_posix() != value:
        raise ValueError(f"domain pack path must be normalized POSIX relative: {value}")
    target = root / rel
    current = target
    while current != root:
        if current.is_symlink():
            raise ValueError(f"domain pack resource cannot be a symlink: {value}")
        current = current.parent
    if not target.resolve().is_relative_to(root.resolve()):
        raise ValueError(f"domain pack path escapes pack root: {value}")
    return target


def _string_list(manifest: dict[str, Any], field: str) -> list[str]:
    raw = manifest.get(field, [])
    if not isinstance(raw, list) or any(not isinstance(item, str) or not item for item in raw):
        raise ValueError(f"domain pack field {field!r} must be a list of non-empty strings")
    if len(set(raw)) != len(raw):
        raise ValueError(f"domain pack field {field!r} contains duplicate entries")
    return list(raw)


def _walk_regular_files(root: Path) -> list[Path]:
    files: list[Path] = []
    if root.is_symlink() or not root.is_dir():
        raise ValueError(f"domain pack root must be a physical directory: {root}")
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        current = Path(dirpath)
        kept_dirs: list[str] = []
        for name in sorted(dirnames):
            if name == "__pycache__":
                continue
            child = current / name
            if child.is_symlink():
                raise ValueError(f"domain pack cannot contain symlink directory: {child.relative_to(root).as_posix()}")
            kept_dirs.append(name)
        dirnames[:] = kept_dirs
        for name in sorted(filenames):
            if name.endswith((".pyc", ".pyo")):
                continue
            child = current / name
            if child.is_symlink():
                raise ValueError(f"domain pack cannot contain symlink file: {child.relative_to(root).as_posix()}")
            if not child.is_file():
                raise ValueError(f"domain pack entry is not a regular file: {child.relative_to(root).as_posix()}")
            files.append(child)
    return files


def verify_pack(pack_root: str | Path, *, verify_resources: bool = True) -> dict[str, Any]:
    """Validate one Domain Pack directory and verify its SHA-256 resource manifest."""
    raw = Path(pack_root).expanduser()
    if path_has_symlink(raw):
        raise ValueError(f"domain pack path cannot contain symlinks: {raw}")
    root = raw.resolve()
    if not root.is_dir():
        raise ValueError(f"domain pack directory does not exist: {root}")
    manifest_path = root / "pack.json"
    if manifest_path.is_symlink() or not manifest_path.is_file():
        raise ValueError(f"domain pack is missing pack.json: {root}")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"invalid domain pack manifest: {manifest_path}") from exc
    if not isinstance(manifest, dict) or manifest.get("schema_version") != PACK_SCHEMA:
        raise ValueError(f"unsupported domain pack schema in {manifest_path}")
    pack_id = manifest.get("id")
    if not isinstance(pack_id, str) or not PACK_ID_PATTERN.fullmatch(pack_id):
        raise ValueError(f"invalid domain pack id: {pack_id!r}")
    name = manifest.get("name")
    version = manifest.get("version")
    if not isinstance(name, str) or not name.strip():
        raise ValueError(f"domain pack {pack_id} requires a non-empty name")
    if not isinstance(version, str) or not version.strip():
        raise ValueError(f"domain pack {pack_id} requires a non-empty version")

    skills = _string_list(manifest, "skills")
    execution = _string_list(manifest, "execution")
    environments = _string_list(manifest, "environments")
    skill_paths = []
    for item in skills:
        target = _owned_relative(root, item, allow_dot=True)
        if not target.is_dir():
            raise ValueError(f"domain pack {pack_id} skill directory is missing: {item}")
        skill_paths.append(target)
    execution_paths = []
    for item in execution:
        target = _owned_relative(root, item)
        if not target.is_file():
            raise ValueError(f"domain pack {pack_id} execution catalog is missing: {item}")
        execution_paths.append(target)
    environment_paths = []
    for item in environments:
        target = _owned_relative(root, item)
        if not target.is_file():
            raise ValueError(f"domain pack {pack_id} environment manifest is missing: {item}")
        environment_paths.append(target)

    name_resolver_rel = manifest.get("name_resolver_config")
    name_resolver_path: Path | None = None
    if name_resolver_rel is not None:
        if not isinstance(name_resolver_rel, str) or not name_resolver_rel:
            raise ValueError(f"domain pack {pack_id} name_resolver_config must be a relative path string")
        name_resolver_path = _owned_relative(root, name_resolver_rel)
        if not name_resolver_path.is_file():
            raise ValueError(f"domain pack {pack_id} name_resolver_config is missing: {name_resolver_rel}")

    resources_rel = manifest.get("resources", "resources.json")
    if not isinstance(resources_rel, str) or not resources_rel:
        raise ValueError(f"domain pack {pack_id} resources manifest path is invalid")
    resources_path = _owned_relative(root, resources_rel)
    resources_files: dict[str, str] = {}
    if verify_resources:
        if not resources_path.is_file():
            raise ValueError(f"domain pack {pack_id} is missing resource inventory: {resources_rel}")
        try:
            inventory = json.loads(resources_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"invalid domain pack resource inventory: {resources_path}") from exc
        if not isinstance(inventory, dict) or inventory.get("schema_version") != RESOURCES_SCHEMA or not isinstance(inventory.get("files"), dict):
            raise ValueError(f"unsupported domain pack resource inventory schema: {resources_path}")
        resources_files = dict(inventory["files"])
        observed: set[str] = set()
        for file_path in _walk_regular_files(root):
            key = file_path.relative_to(root).as_posix()
            if key == resources_rel:
                continue
            observed.add(key)
            digest = "sha256:" + hashlib.sha256(file_path.read_bytes()).hexdigest()
            if resources_files.get(key) != digest:
                raise ValueError(f"domain pack {pack_id} resource digest mismatch: {key}")
        missing = sorted(set(resources_files) - observed)
        if missing:
            raise ValueError(f"domain pack {pack_id} resource is missing: {missing[0]}")

    return {
        "schema_version": PACK_SCHEMA,
        "id": pack_id,
        "name": name,
        "version": version,
        "description": manifest.get("description", ""),
        "root": root,
        "manifest_path": manifest_path,
        "resources_path": resources_path,
        "resources": resources_files,
        "skills": skill_paths,
        "execution": execution_paths,
        "environments": environment_paths,
        "name_resolver_config": name_resolver_path,
    }


def _expand_pack_entry(entry: Path) -> list[Path]:
    if not entry.exists():
        return []
    if path_has_symlink(entry):
        raise ValueError(f"domain pack search directory cannot contain symlinks: {entry}")
    resolved = entry.resolve()
    if not resolved.is_dir():
        raise ValueError(f"domain pack search path must be a directory: {entry}")
    if (resolved / "pack.json").exists():
        return [resolved]
    children: list[Path] = []
    for child in sorted(resolved.iterdir(), key=lambda p: p.name):
        if child.name.startswith(".") or child.name == "__pycache__":
            continue
        if child.is_symlink():
            raise ValueError(f"domain pack directory cannot be a symlink: {child}")
        if child.is_dir() and (child / "pack.json").exists():
            children.append(child)
    return children


def discover_pack_roots(
    *,
    package_root: str | Path | None = None,
    install_root: str | Path | None = None,
    pack_dirs: Iterable[str | Path] | None = None,
) -> list[Path]:
    """Return physical Domain Pack roots in deterministic discovery order."""
    candidates: list[Path] = []
    if pack_dirs is not None:
        for item in pack_dirs:
            text = str(item).strip()
            if text:
                candidates.extend(_expand_pack_entry(Path(text).expanduser()))
        return candidates

    env_dirs = os.environ.get(PACK_DIRS_ENV)
    if env_dirs is not None:
        if not env_dirs.strip():
            return []
        for raw in env_dirs.split(os.pathsep):
            text = raw.strip()
            if text:
                candidates.extend(_expand_pack_entry(Path(text).expanduser()))
        return candidates

    resolved_install = install_root or os.environ.get(INSTALL_ROOT_ENV)
    if resolved_install:
        packs_dir = Path(resolved_install).expanduser() / "packs"
        if packs_dir.exists():
            candidates.extend(_expand_pack_entry(packs_dir))
        return candidates

    # Development source checkout fallback when neither CORAGENT_PACK_DIRS nor
    # CORAGENT_INSTALL_ROOT is set. Core release tarballs do not ship packs/.
    pkg = resolve_package_root(package_root)
    bundled = pkg / "packs"
    if bundled.exists():
        candidates.extend(_expand_pack_entry(bundled))
    return candidates


def discover_packs(
    *,
    package_root: str | Path | None = None,
    install_root: str | Path | None = None,
    pack_dirs: Iterable[str | Path] | None = None,
    verify_resources: bool = True,
) -> list[dict[str, Any]]:
    """Discover and validate all active Domain Packs, rejecting duplicate IDs."""
    packs: list[dict[str, Any]] = []
    seen_ids: dict[str, Path] = {}
    for root in discover_pack_roots(package_root=package_root, install_root=install_root, pack_dirs=pack_dirs):
        pack = verify_pack(root, verify_resources=verify_resources)
        pack_id = pack["id"]
        if pack_id in seen_ids:
            raise ValueError(f"duplicate domain pack id {pack_id!r}: {seen_ids[pack_id]} and {root}")
        seen_ids[pack_id] = root
        packs.append(pack)
    return packs


__all__ = [
    "INSTALL_ROOT_ENV",
    "PACK_DIRS_ENV",
    "PACK_ID_PATTERN",
    "PACK_SCHEMA",
    "RESOURCES_SCHEMA",
    "discover_pack_roots",
    "discover_packs",
    "verify_pack",
]
