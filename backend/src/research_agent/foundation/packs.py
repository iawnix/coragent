"""Discovery and integrity verification for optional CoRAgent Domain Packs.

Core CoRAgent runs with zero Domain Packs installed. Optional packs (such as
``chemical``) are self-contained directories declaring ``pack.json``
(``coragent-domain-pack/1``) and a SHA-256 resource manifest
(``resources.json``). Both Python and Node apply the same discovery order and
integrity rules.
"""
from __future__ import annotations

import hashlib
import importlib.util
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
SECTION_NAME_PATTERN = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
ENV_VAR_PATTERN = re.compile(r"^[A-Z][A-Z0-9_]{0,127}$")
IDENTIFIER_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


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

    raw_sections = manifest.get("config_sections", {})
    if not isinstance(raw_sections, dict):
        raise ValueError(f"domain pack {pack_id} config_sections must be an object")
    config_sections: dict[str, dict[str, Any]] = {}
    for sec_name, spec in raw_sections.items():
        if not isinstance(sec_name, str) or not SECTION_NAME_PATTERN.fullmatch(sec_name):
            raise ValueError(f"domain pack {pack_id} has invalid config section name: {sec_name!r}")
        if not isinstance(spec, dict):
            raise ValueError(f"domain pack {pack_id} config_sections.{sec_name} must be an object")
        validator_rel = spec.get("validator")
        validator_fn = spec.get("validator_function")
        if not isinstance(validator_rel, str) or not validator_rel:
            raise ValueError(f"domain pack {pack_id} config_sections.{sec_name}.validator is required")
        if not isinstance(validator_fn, str) or not IDENTIFIER_PATTERN.fullmatch(validator_fn):
            raise ValueError(f"domain pack {pack_id} config_sections.{sec_name}.validator_function is invalid")
        validator_path = _owned_relative(root, validator_rel)
        if not validator_path.is_file():
            raise ValueError(f"domain pack {pack_id} config_sections.{sec_name}.validator is missing: {validator_rel}")
        env_var = spec.get("env_var")
        if env_var is not None and (not isinstance(env_var, str) or not ENV_VAR_PATTERN.fullmatch(env_var)):
            raise ValueError(f"domain pack {pack_id} config_sections.{sec_name}.env_var is invalid: {env_var!r}")
        inject_backends = _string_list(spec, "inject_backends")
        generated_filename = spec.get("generated_filename")
        if generated_filename is not None:
            if not isinstance(generated_filename, str) or "/" in generated_filename or "\\" in generated_filename or generated_filename in {"", ".", ".."}:
                raise ValueError(f"domain pack {pack_id} config_sections.{sec_name}.generated_filename is invalid")
        remote_cache_subdir = spec.get("remote_cache_subdir")
        if remote_cache_subdir is not None:
            if not isinstance(remote_cache_subdir, str) or not remote_cache_subdir or "\\" in remote_cache_subdir:
                raise ValueError(f"domain pack {pack_id} config_sections.{sec_name}.remote_cache_subdir is invalid")
            rel_sub = PurePosixPath(remote_cache_subdir)
            if rel_sub.is_absolute() or ".." in rel_sub.parts or rel_sub.as_posix() != remote_cache_subdir:
                raise ValueError(f"domain pack {pack_id} config_sections.{sec_name}.remote_cache_subdir must be relative")
        config_sections[sec_name] = {
            "pack_id": pack_id,
            "section": sec_name,
            "validator": validator_rel,
            "validator_path": validator_path,
            "validator_function": validator_fn,
            "env_var": env_var,
            "inject_backends": inject_backends,
            "generated_filename": generated_filename,
            "remote_cache_subdir": remote_cache_subdir,
        }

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
        "config_sections": config_sections,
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


def discover_pack_config_sections(
    *,
    package_root: str | Path | None = None,
    install_root: str | Path | None = None,
    pack_dirs: Iterable[str | Path] | None = None,
    verify_resources: bool = True,
) -> dict[str, dict[str, Any]]:
    """Return declarative config section contracts owned by installed Domain Packs."""
    sections: dict[str, dict[str, Any]] = {}
    for pack in discover_packs(
        package_root=package_root,
        install_root=install_root,
        pack_dirs=pack_dirs,
        verify_resources=verify_resources,
    ):
        pack_sections = dict(pack.get("config_sections") or {})
        if "name_resolver" not in pack_sections and pack.get("name_resolver_config") is not None:
            pack_sections["name_resolver"] = {
                "pack_id": pack["id"],
                "section": "name_resolver",
                "validator_path": pack["name_resolver_config"],
                "validator_function": "parse_name_resolver_config",
                "env_var": "CORAGENT_NAME_RESOLVER_CONFIG",
                "inject_backends": ["structure"],
                "generated_filename": "name-resolver.toml",
                "remote_cache_subdir": "cache/name-resolver",
            }
        for name, spec in pack_sections.items():
            if name in sections:
                raise ValueError(
                    f"duplicate domain pack config section {name!r}: {sections[name]['pack_id']} and {pack['id']}"
                )
            sections[name] = spec
    return sections


def validate_pack_config_section(
    section_name: str,
    value: Any,
    *,
    package_root: str | Path | None = None,
    install_root: str | Path | None = None,
    pack_dirs: Iterable[str | Path] | None = None,
    verify_resources: bool = True,
) -> Any:
    """Validate a pack-owned configuration section using its declaring Domain Pack."""
    sections = discover_pack_config_sections(
        package_root=package_root,
        install_root=install_root,
        pack_dirs=pack_dirs,
        verify_resources=verify_resources,
    )
    spec = sections.get(section_name)
    if spec is None:
        if not value:
            return {}
        raise ValueError(
            f"{section_name} configuration requires an installed Domain Pack declaring config_sections.{section_name}"
        )
    source = Path(spec["validator_path"])
    module_name = f"coragent_pack_config_{spec['pack_id']}_{section_name}"
    mod_spec = importlib.util.spec_from_file_location(module_name, source)
    module = importlib.util.module_from_spec(mod_spec)
    mod_spec.loader.exec_module(module)
    validator = getattr(module, spec["validator_function"])
    return validator(value)


__all__ = [
    "INSTALL_ROOT_ENV",
    "PACK_DIRS_ENV",
    "PACK_ID_PATTERN",
    "PACK_SCHEMA",
    "RESOURCES_SCHEMA",
    "discover_pack_config_sections",
    "discover_pack_roots",
    "discover_packs",
    "validate_pack_config_section",
    "verify_pack",
]
