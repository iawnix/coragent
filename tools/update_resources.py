#!/usr/bin/env python3
"""Generate one release resource inventory and scientific script identities."""
from __future__ import annotations

import argparse
import hashlib
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_MATERIAL_EXTENSION = re.compile(r"\.[a-z0-9]{1,16}\Z")


def validate_material_extensions(value, plugin_id):
    if value is None:
        return []
    if (not isinstance(value, list) or len(value) > 64
            or any(not isinstance(item, str) or not _MATERIAL_EXTENSION.fullmatch(item) for item in value)
            or len(value) != len(set(value))):
        raise ValueError(f"plugin {plugin_id} has invalid material_extensions")
    return list(value)


def digest(path: Path) -> str:
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


def _update_declarations(base: Path, environments: list[str], executions: list[str], output: dict[Path, str]) -> None:
    for name in environments:
        path = base / name
        value = json.loads(path.read_text())
        for profile in value['profiles'].values():
            profile['resources'] = {key: digest(path.parent / key) for key in sorted(profile['resources'])}
        output[path] = json.dumps(value, indent=2) + '\n'
    for name in executions:
        path = base / name
        value = json.loads(path.read_text())
        for entry in value["executors"]:
            # The declared staging closure belongs to the executor, not a Skill loader.
            entry["resources"] = {key: digest(path.parent / key) for key in sorted(entry["resources"])}
        for entry in value["validators"]:
            entry["sha256"] = digest(path.parent / entry["entry"])
            for resource in entry.get("resources", {}).values():
                resource["sha256"] = digest(path.parent / resource["path"])
        output[path] = json.dumps(value, indent=2) + "\n"


def generated(root: Path) -> dict[Path, str]:
    output: dict[Path, str] = {}
    package = json.loads((root / "package.json").read_text())
    _update_declarations(
        root,
        package.get("coragent", {}).get("environments", []),
        package.get("coragent", {}).get("execution", []),
        output,
    )
    files = {}
    core_dirs = [*(entry.removeprefix("./") for entry in package["pi"]["skills"]), "apps/agent/prompts"]
    for directory in core_dirs:
        if not (root / directory).is_dir():
            raise ValueError(f"required resource directory is missing: {directory}")
        for path in sorted((root / directory).rglob("*")):
            if not path.is_file() or "__pycache__" in path.parts or path.suffix in {".pyc", ".pyo"}:
                continue
            if path.is_symlink():
                raise ValueError(f"resource symlink: {path.relative_to(root)}")
            content = output[path].encode() if path in output else path.read_bytes()
            files[path.relative_to(root).as_posix()] = "sha256:" + hashlib.sha256(content).hexdigest()
    output[root / "packaging/coragent_packaging/manifests/resources.json"] = json.dumps({"schema_version": "coragent-resources/1", "files": files}, indent=2) + "\n"

    # Only reviewed, bundled declarations set the release ceiling for phone reads.
    material_extensions = {}
    for packs_root in (root / "packs", root / "examples/plugins"):
        if not packs_root.is_dir():
            continue
        for pack_dir in sorted(p for p in packs_root.iterdir() if p.is_dir() and (p / "plugin.json").is_file()):
            plugin = json.loads((pack_dir / "plugin.json").read_text())
            manifest = plugin["extensions"]["org.coragent"]
            if packs_root == root / "packs":
                declared = validate_material_extensions(manifest.get("material_extensions"), plugin["name"])
                if declared:
                    material_extensions[plugin["name"]] = sorted(declared)
            _update_declarations(
                pack_dir,
                manifest.get("environments", []),
                manifest.get("execution", []),
                output,
            )
            resources_rel = manifest.get("resources", "resources.json")
            pack_files = {}
            for path in sorted(pack_dir.rglob("*")):
                if not path.is_file() or "__pycache__" in path.parts or path.suffix in {".pyc", ".pyo"}:
                    continue
                if path.is_symlink():
                    raise ValueError(f"resource symlink: {path.relative_to(root)}")
                rel = path.relative_to(pack_dir).as_posix()
                if rel == resources_rel:
                    continue
                content = output[path].encode() if path in output else path.read_bytes()
                pack_files[rel] = "sha256:" + hashlib.sha256(content).hexdigest()
            output[pack_dir / resources_rel] = json.dumps({"schema_version": "coragent-resources/1", "files": pack_files}, indent=2) + "\n"
    output[root / "backend/src/research_agent/application/material_extensions.json"] = json.dumps(
        material_extensions, indent=2, sort_keys=True) + "\n"
    return output


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    for path, text in generated(ROOT).items():
        if args.check:
            if not path.is_file() or path.read_text() != text:
                raise SystemExit(f"resource inventory is stale: {path.relative_to(ROOT)}")
        else:
            path.write_text(text)


if __name__ == "__main__":
    main()
