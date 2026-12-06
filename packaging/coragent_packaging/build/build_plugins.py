#!/usr/bin/env python3
"""Build reproducible, verified archives for all official plugins under packs/."""
from __future__ import annotations

import sys
from pathlib import Path

if __name__ == "__main__":
    package_root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(package_root / "packaging"), str(package_root / "backend/src"), str(package_root)]

import argparse
import hashlib
import json

from coragent_packaging.installer._plugins import pack_plugin
from research_agent.foundation.plugins import verify_plugin

ROOT = Path(__file__).resolve().parents[3]
PLUGINS_RELEASE_SCHEMA = "coragent-plugins-release/1"
MANIFEST_FILENAME = "coragent-plugins-manifest.json"


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def build_official_plugins(
    *,
    output_dir: Path,
    packs_root: Path | None = None,
    require_version: str | None = None,
) -> dict[str, object]:
    packs_dir = (packs_root or (ROOT / "packs")).resolve()
    if not packs_dir.is_dir():
        raise ValueError(f"official packs directory not found: {packs_dir}")
    output_dir.mkdir(parents=True, exist_ok=True)
    package_version = json.loads((ROOT / "package.json").read_text(encoding="utf-8"))["version"]
    expected_version = require_version or package_version

    entries: dict[str, dict[str, object]] = {}
    archives: list[str] = []
    for candidate in sorted(packs_dir.iterdir()):
        if not candidate.is_dir() or candidate.is_symlink() or candidate.name.startswith("."):
            continue
        if not (candidate / "plugin.json").is_file():
            continue
        plugin = verify_plugin(candidate)
        if require_version is not None and plugin["version"] != require_version:
            raise ValueError(
                f"official plugin {plugin['id']} version {plugin['version']!r} does not match required {require_version!r}"
            )
        filename = f"coragent-plugin-{plugin['id']}-{plugin['version']}.tar.gz"
        archive_path = output_dir / filename
        if archive_path.exists():
            archive_path.unlink()
        packed = pack_plugin(candidate, archive_path)
        sha256 = _sha256_file(archive_path)
        entries[plugin["id"]] = {
            "id": plugin["id"],
            "name": plugin["name"],
            "version": plugin["version"],
            "digest": packed["digest"],
            "filename": filename,
            "sha256": sha256,
            "size_bytes": archive_path.stat().st_size,
        }
        archives.append(str(archive_path))

    if not entries:
        raise ValueError(f"no official plugins found under {packs_dir}")

    manifest = {
        "schema_version": PLUGINS_RELEASE_SCHEMA,
        "version": expected_version,
        "plugins": entries,
    }
    manifest_path = output_dir / MANIFEST_FILENAME
    manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return {
        "schema_version": PLUGINS_RELEASE_SCHEMA,
        "version": expected_version,
        "manifest": str(manifest_path),
        "archives": archives,
        "plugins": entries,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, required=True, help="Directory for built plugin archives and manifest.")
    parser.add_argument("--packs-root", type=Path, help="Optional packs/ directory (defaults to repository packs/).")
    parser.add_argument("--require-version", help="Fail if any official plugin version differs from this version.")
    parser.add_argument("--json", action="store_true", help="Print machine-readable build output.")
    args = parser.parse_args(argv)
    result = build_official_plugins(
        output_dir=args.output_dir.expanduser().resolve(),
        packs_root=args.packs_root.expanduser().resolve() if args.packs_root else None,
        require_version=args.require_version,
    )
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(f"manifest: {result['manifest']}")
        for archive in result["archives"]:
            print(f"archive: {archive}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
