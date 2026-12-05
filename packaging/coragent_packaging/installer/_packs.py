"""Install, list, and remove optional CoRAgent Domain Packs."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import sys
import tarfile
import tempfile

from research_agent.bootstrap.layout import paths as app_paths
from research_agent.foundation.packs import PACK_ID_PATTERN, discover_packs, verify_pack
from research_agent.foundation.path_safety import path_has_symlink
from coragent_packaging.installer import _configuration

ROOT = Path(__file__).resolve().parents[3]


def _safe_extract_archive(archive: Path, destination: Path) -> Path:
    with tarfile.open(archive, "r:*") as tar:
        members = tar.getmembers()
        if not members:
            raise ValueError(f"domain pack archive is empty: {archive}")
        for member in members:
            if member.issym() or member.islnk() or member.isdev():
                raise ValueError(f"domain pack archive cannot contain links or devices: {member.name}")
            rel = PurePosixPath(member.name)
            if rel.is_absolute() or ".." in rel.parts:
                raise ValueError(f"domain pack archive path escapes target: {member.name}")
            target = (destination / rel).resolve()
            if not target.is_relative_to(destination.resolve()):
                raise ValueError(f"domain pack archive path escapes target: {member.name}")
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            elif member.isfile():
                target.parent.mkdir(parents=True, exist_ok=True)
                extracted = tar.extractfile(member)
                if extracted is None:
                    raise ValueError(f"unreadable archive member: {member.name}")
                with extracted, target.open("wb") as out:
                    shutil.copyfileobj(extracted, out)
    if (destination / "pack.json").is_file():
        return destination
    top_dirs = [child for child in destination.iterdir() if child.is_dir() and not child.name.startswith(".")]
    if len(top_dirs) == 1 and (top_dirs[0] / "pack.json").is_file():
        return top_dirs[0]
    raise ValueError(f"domain pack archive is missing pack.json: {archive}")


def resolve_pack_source(spec: str, *, source_root: Path | None = None) -> tuple[Path, tempfile.TemporaryDirectory | None]:
    """Resolve a pack ID (from source_root/packs/<id>), directory path, or .tar.gz archive."""
    if not isinstance(spec, str) or not spec.strip():
        raise ValueError("pack specifier must be a non-empty pack id or path")
    value = spec.strip()
    if PACK_ID_PATTERN.fullmatch(value) and not Path(value).exists():
        search_roots = [r for r in (source_root, ROOT) if r is not None]
        for base in search_roots:
            candidate = Path(base).expanduser().resolve() / "packs" / value
            if candidate.is_dir() and (candidate / "pack.json").is_file():
                return candidate, None
        raise ValueError(f"unknown domain pack {value!r}: supply a pack directory/archive or --source-root containing packs/{value}")
    raw = Path(value).expanduser()
    if path_has_symlink(raw):
        raise ValueError(f"domain pack source cannot contain symlinks: {raw}")
    resolved = raw.resolve()
    if resolved.is_dir():
        return resolved, None
    if resolved.is_file() and (resolved.name.endswith((".tar.gz", ".tgz", ".tar"))):
        tmp = tempfile.TemporaryDirectory(prefix="coragent-pack-extract-")
        try:
            extracted_root = _safe_extract_archive(resolved, Path(tmp.name))
            return extracted_root, tmp
        except BaseException:
            tmp.cleanup()
            raise
    raise ValueError(f"domain pack source does not exist or is unsupported: {spec}")


def resolve_preview_pack_dirs(
    specs: list[str] | None,
    *,
    install_root: Path | None = None,
    source_root: Path | None = None,
) -> list[Path] | None:
    """Collect physical pack directories for pre-install planning (dry-run / job profiles)."""
    has_explicit = bool(specs)
    installed_dir = app_paths(install_root).packs if install_root is not None else None
    installed_exists = bool(installed_dir is not None and installed_dir.is_dir())
    install_initialized = bool(
        install_root is not None
        and (
            (Path(install_root) / "installation.json").exists()
            or (Path(install_root) / "current").exists()
            or installed_exists
        )
    )
    if not has_explicit and not install_initialized:
        # Allow source-checkout development/unit-test fallback unless CORAGENT_PACK_DIRS is set.
        return None
    dirs: list[Path] = []
    seen_ids: set[str] = set()
    for spec in specs or []:
        pack_dir, tmp = resolve_pack_source(spec, source_root=source_root)
        try:
            pack = verify_pack(pack_dir)
            if pack["id"] in seen_ids:
                raise ValueError(f"duplicate domain pack requested: {pack['id']}")
            seen_ids.add(pack["id"])
            if tmp is None:
                dirs.append(pack["root"])
        finally:
            if tmp is not None:
                tmp.cleanup()
    if installed_exists and installed_dir is not None:
        for existing in discover_packs(pack_dirs=[installed_dir]):
            if existing["id"] not in seen_ids:
                seen_ids.add(existing["id"])
                dirs.append(existing["root"])
    return dirs


def install_pack(install_root: str | Path, spec: str, *, source_root: Path | None = None) -> dict[str, object]:
    """Validate and atomically install one Domain Pack under <install_root>/packs/<id>."""
    layout = app_paths(install_root)
    packs_dir = layout.packs
    if packs_dir.is_symlink():
        raise ValueError(f"packs directory cannot be a symlink: {packs_dir}")
    packs_dir.mkdir(parents=True, exist_ok=True, mode=0o755)
    pack_source, tmp = resolve_pack_source(spec, source_root=source_root)
    try:
        verified = verify_pack(pack_source, verify_resources=True)
        pack_id = verified["id"]
        target = packs_dir / pack_id
        if target.is_symlink():
            raise ValueError(f"pack target cannot be a symlink: {target}")
        staging = Path(tempfile.mkdtemp(prefix=f".{pack_id}.stage.", dir=packs_dir))
        backup: Path | None = None
        try:
            shutil.copytree(verified["root"], staging, dirs_exist_ok=True, symlinks=False,
                            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"))
            verify_pack(staging, verify_resources=True)
            if target.exists():
                backup = Path(tempfile.mkdtemp(prefix=f".{pack_id}.old.", dir=packs_dir))
                backup.rmdir()
                target.rename(backup)
            staging.rename(target)
            if backup is not None and backup.exists():
                shutil.rmtree(backup)
        except BaseException:
            if not target.exists() and backup is not None and backup.exists():
                backup.rename(target)
            if staging.exists():
                shutil.rmtree(staging, ignore_errors=True)
            raise
        installed = verify_pack(target, verify_resources=True)
        return {
            "id": installed["id"],
            "name": installed["name"],
            "version": installed["version"],
            "path": str(installed["root"]),
            "execution_count": len(installed["execution"]),
            "environment_count": len(installed["environments"]),
        }
    finally:
        if tmp is not None:
            tmp.cleanup()


def remove_pack(install_root: str | Path, pack_id: str) -> dict[str, object]:
    if not isinstance(pack_id, str) or not PACK_ID_PATTERN.fullmatch(pack_id):
        raise ValueError(f"invalid domain pack id: {pack_id!r}")
    layout = app_paths(install_root)
    target = layout.packs / pack_id
    if target.is_symlink():
        raise ValueError(f"pack target cannot be a symlink: {target}")
    existed = target.is_dir()
    if existed:
        shutil.rmtree(target)
    return {"id": pack_id, "removed": existed, "path": str(target)}


def list_packs(install_root: str | Path) -> list[dict[str, object]]:
    layout = app_paths(install_root)
    if not layout.packs.exists():
        return []
    return [
        {
            "id": pack["id"],
            "name": pack["name"],
            "version": pack["version"],
            "path": str(pack["root"]),
            "execution_count": len(pack["execution"]),
            "environment_count": len(pack["environments"]),
        }
        for pack in discover_packs(pack_dirs=[layout.packs], verify_resources=True)
    ]


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="install.sh pack", description="Manage optional CoRAgent Domain Packs.")
    sub = parser.add_subparsers(dest="action", required=True)
    for name in ("list", "install", "remove"):
        cmd = sub.add_parser(name)
        cmd.add_argument("--install-root", default=os.environ.get("CORAGENT_INSTALL_ROOT"))
        cmd.add_argument("--config", help="CoRAgent config.toml.")
        cmd.add_argument("--json", action="store_true")
        if name == "install":
            cmd.add_argument("pack", help="Pack ID (e.g. chemical), local directory, or .tar.gz archive.")
            cmd.add_argument("--source-root", help="Optional CoRAgent source checkout containing packs/<id>.")
            cmd.add_argument("--dry-run", action="store_true")
        elif name == "remove":
            cmd.add_argument("pack", help="Installed pack ID to remove.")
            cmd.add_argument("--dry-run", action="store_true")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    layout = app_paths(args.install_root, config_file=args.config)
    install_root = layout.root
    if args.action == "list":
        packs = list_packs(install_root)
        if args.json:
            print(json.dumps({"install_root": str(install_root), "packs": packs}, indent=2))
        elif not packs:
            print(f"No Domain Packs installed under {layout.packs}")
        else:
            for item in packs:
                print(f"{item['id']} ({item['version']}) - {item['name']} [{item['path']}]")
        return 0
    if args.action == "install":
        source_root = Path(args.source_root).expanduser().resolve() if args.source_root else ROOT
        if args.dry_run:
            pack_dir, tmp = resolve_pack_source(args.pack, source_root=source_root)
            try:
                verified = verify_pack(pack_dir, verify_resources=True)
                payload = {
                    "dry_run": True,
                    "action": "install",
                    "install_root": str(install_root),
                    "id": verified["id"],
                    "version": verified["version"],
                    "target": str(layout.packs / verified["id"]),
                }
            finally:
                if tmp is not None:
                    tmp.cleanup()
            print(json.dumps(payload, indent=2))
            return 0
        with _configuration.locked_publication(install_root) as locked:
            installed = install_pack(install_root, args.pack, source_root=source_root)
            # Project the new pack's config sections (non-strict: an unconfigured section is fine).
            locked.materialize()
        if args.json:
            print(json.dumps({"ok": True, "installed": installed}, indent=2))
        else:
            print(f"Installed Domain Pack {installed['id']} ({installed['version']}) -> {installed['path']}")
        return 0
    if args.action == "remove":
        if args.dry_run:
            payload = {
                "dry_run": True,
                "action": "remove",
                "install_root": str(install_root),
                "id": args.pack,
                "target": str(layout.packs / args.pack),
            }
            print(json.dumps(payload, indent=2))
            return 0
        with _configuration.locked_publication(install_root) as locked:
            removed = remove_pack(install_root, args.pack)
            # Drop generated/packs/<id>, which may hold resolved secrets of the removed pack.
            locked.materialize()
        if args.json:
            print(json.dumps({"ok": True, **removed}, indent=2))
        else:
            status = "Removed" if removed["removed"] else "Not installed:"
            print(f"{status} Domain Pack {removed['id']}")
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
