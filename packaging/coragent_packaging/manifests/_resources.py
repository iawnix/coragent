"""Validate installed resources using the generated release inventory."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path


class ResourceValidationError(ValueError):
    pass


def _check_ancestors(root: Path, relative: Path) -> None:
    current = root
    for part in relative.parts:
        current = current / part
        if current.is_symlink():
            raise ResourceValidationError(f"resource path contains a symlink: {relative.as_posix()}")


def validate_resources(package_root: str | Path) -> None:
    root = Path(package_root).resolve()
    manifest = json.loads((root / "packaging/coragent_packaging/manifests/resources.json").read_text())
    if manifest["schema_version"] != "coragent-resources/1":
        raise ResourceValidationError("unsupported resource inventory")
    files = manifest["files"]
    for name, expected in files.items():
        relative = Path(name)
        if relative.is_absolute() or ".." in relative.parts:
            raise ResourceValidationError("resource path escapes package")
        _check_ancestors(root, relative)
        path = root / relative
        if not path.is_file() or path.is_symlink() or not path.resolve().is_relative_to(root):
            raise ResourceValidationError(f"invalid package resource: {name}")
        if "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest() != expected:
            raise ResourceValidationError(f"resource content changed: {name}")
    package_json = root / "package.json"
    walk_roots: list[Path] = [Path("apps/agent/prompts")]
    if package_json.is_file():
        package_meta = json.loads(package_json.read_text())
        for entry in package_meta.get("pi", {}).get("skills", []):
            rel = Path(entry)
            if not rel.is_absolute() and ".." not in rel.parts:
                walk_roots.append(rel)
    for rel_dir in walk_roots:
        target_dir = root / rel_dir
        if not target_dir.exists():
            continue
        _check_ancestors(root, rel_dir)
        if not target_dir.is_dir():
            raise ResourceValidationError(f"invalid resource directory: {rel_dir.as_posix()}")
        for directory, dirs, names in os.walk(target_dir, followlinks=False):
            current_dir = Path(directory)
            for name in sorted(dirs):
                child = current_dir / name
                if child.is_symlink():
                    raise ResourceValidationError(f"resource directory contains symlink: {child.relative_to(root).as_posix()}")
            for name in sorted(names):
                child = current_dir / name
                if child.is_symlink():
                    raise ResourceValidationError(f"resource file is a symlink: {child.relative_to(root).as_posix()}")
                key = child.relative_to(root).as_posix()
                if key not in files:
                    raise ResourceValidationError(f"unlisted package resource: {key}")
