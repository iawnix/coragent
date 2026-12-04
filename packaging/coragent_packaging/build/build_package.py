#!/usr/bin/env python3
"""Build one content-addressed CoRAgent Package from validated component releases."""

from __future__ import annotations

import sys
from pathlib import Path

if __name__ == "__main__":
    package_root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(package_root / "packaging"), str(package_root / "backend/src"), str(package_root)]


import argparse
import json
import os
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from coragent_packaging.manifests._suite import (
    SUITE_MANIFEST_NAME,
    SUITE_PACKAGE_NAME,
    SUITE_SCHEMA_VERSION,
    SuiteReleaseError,
    atomic_write_json,
    load_agent_manifest,
    load_web_manifest,
    sha256_file,
    suite_components,
    validate_suite_manifest,
    verify_archive_descriptor,
    write_suite_archive,
)


ROOT = Path(__file__).resolve().parents[3]
BUILD_AGENT = ROOT / "packaging/coragent_packaging/build/build_release.py"
BUILD_WEB = ROOT / "packaging/coragent_packaging/build/build_web.py"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build a CoRAgent Core Package with optional CoRAgent Web.")
    parser.add_argument("--without-web", action="store_true", help="Omit the optional CoRAgent Web component.")
    parser.add_argument("--web-manifest", help="Existing validated coragent-web-component-release.json.")
    parser.add_argument("--agent-manifest", help="Existing Agent component manifest; otherwise build from this checkout.")
    parser.add_argument("--pi-runtime", help="Prepared Pi 1.4 runtime directory to embed directly into the suite package.")
    parser.add_argument("--output-dir", default="dist/package", help="Directory for the suite archive and manifest.")
    parser.add_argument("--allow-dirty", action="store_true", help="Allow dirty component sources for local validation only.")
    parser.add_argument("--json", action="store_true", help="Print machine-readable output.")
    args = parser.parse_args(argv)
    output_dir = Path(args.output_dir).expanduser()
    if not output_dir.is_absolute():
        output_dir = ROOT / output_dir
    pi_source = args.pi_runtime or (os.environ.get("CORAGENT_PI_RUNTIME_SOURCE") or "").strip() or None
    try:
        result = build_package(
            output_dir=output_dir.resolve(),
            agent_manifest_path=(Path(args.agent_manifest).expanduser().resolve() if args.agent_manifest else None),
            web_manifest_path=(Path(args.web_manifest).expanduser().resolve() if args.web_manifest else None),
            pi_runtime_path=(Path(pi_source).expanduser().resolve() if pi_source else None),
            allow_dirty=args.allow_dirty,
            include_web=not args.without_web,
        )
    except (SuiteReleaseError, json.JSONDecodeError, OSError, ValueError) as error:
        print(f"CoRAgent Package build failed: {error}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(f"release: {result['release_id']}")
        print(f"archive: {result['archive']}")
        print(f"manifest: {result['manifest']}")
    return 0


def build_package(
    *,
    output_dir: Path,
    agent_manifest_path: Path | None,
    web_manifest_path: Path | None = None,
    pi_runtime_path: Path | None = None,
    allow_dirty: bool,
    include_web: bool = True,
) -> dict[str, object]:
    with tempfile.TemporaryDirectory(prefix="coragent-package-build-") as temporary:
        temporary_root = Path(temporary)
        if agent_manifest_path is None:
            agent_output = temporary_root / "agent"
            command = [
                sys.executable,
                str(BUILD_AGENT),
                "--output-dir",
                str(agent_output),
                "--json",
            ]
            if allow_dirty:
                command.append("--allow-dirty")
            completed = subprocess.run(
                command,
                cwd=ROOT,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
            )
            if completed.returncode != 0:
                raise SuiteReleaseError(completed.stderr.strip() or "Agent component build failed")
            built = json.loads(completed.stdout)
            agent_manifest_path = Path(built["manifest"])

        agent_manifest = load_agent_manifest(agent_manifest_path)
        if include_web:
            if web_manifest_path is None:
                web_output = temporary_root / "web"
                command = [sys.executable, str(BUILD_WEB), "--output-dir", str(web_output), "--json"]
                if allow_dirty:
                    command.append("--allow-dirty")
                completed = subprocess.run(
                    command,
                    cwd=ROOT,
                    text=True,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    check=False,
                )
                if completed.returncode != 0:
                    raise SuiteReleaseError(completed.stderr.strip() or "Web component build failed")
                web_manifest_path = Path(json.loads(completed.stdout)["manifest"])
            web_manifest = load_web_manifest(web_manifest_path)
        else:
            web_manifest = None
        sources = [("Agent", agent_manifest["source"])]
        if web_manifest is not None:
            sources.append(("Web", web_manifest["source"]))
        for label, source in sources:
            if source["dirty"] and not allow_dirty:
                raise SuiteReleaseError(f"{label} component was built from a dirty source checkout")

        agent_archive = verify_archive_descriptor(
            agent_manifest_path.parent / agent_manifest["archive"]["filename"],
            agent_manifest["archive"],
            "Agent component archive",
        )
        web_archive = None
        if web_manifest is not None:
            web_archive = verify_archive_descriptor(
                web_manifest_path.parent / web_manifest["archive"]["filename"],
                web_manifest["archive"],
                "CoRAgent Web component archive",
            )
            if web_manifest["component"]["version"] != agent_manifest["package"]["version"]:
                raise SuiteReleaseError("Web component version must match the Agent component version")
        pi_runtime_descriptor = None
        pi_runtime_archive = None
        if pi_runtime_path is not None:
            from coragent_packaging.pi import prepare as pi_prepare
            pi_archive_target = temporary_root / "pi-runtime.tgz"
            pi_runtime_descriptor = pi_prepare.pack_runtime_archive(pi_runtime_path, pi_archive_target)
            pi_runtime_archive = pi_archive_target
        components = suite_components(
            agent_manifest,
            include_web=include_web,
            web=web_manifest,
            pi_runtime=pi_runtime_descriptor,
        )
        output_dir.mkdir(parents=True, exist_ok=True)
        temporary_archive = temporary_root / "coragent-package.tgz"
        write_suite_archive(temporary_archive, components, agent_archive, web_archive, pi_runtime_archive)
        archive_sha256 = sha256_file(temporary_archive)
        version = agent_manifest["package"]["version"]
        release_id = f"{version}-sha256-{archive_sha256[:16]}"
        archive_name = f"coragent-package-{release_id}.tgz"
        archive_path = output_dir / archive_name
        if archive_path.exists():
            if not archive_path.is_file() or archive_path.is_symlink():
                raise SuiteReleaseError(f"existing CoRAgent Package archive is unsafe: {archive_path}")
            if sha256_file(archive_path) != archive_sha256:
                raise SuiteReleaseError(f"existing CoRAgent Package archive has different content: {archive_path}")
        else:
            atomic_copy(temporary_archive, archive_path)
        manifest = {
            "schema_version": SUITE_SCHEMA_VERSION,
            "release_id": release_id,
            "package": {"name": SUITE_PACKAGE_NAME, "version": version},
            "components": components,
            "archive": {
                "filename": archive_name,
                "sha256": archive_sha256,
                "size_bytes": archive_path.stat().st_size,
            },
            "created_at_utc": datetime.now(timezone.utc).isoformat(),
        }
        validate_suite_manifest(manifest)
        manifest_path = output_dir / SUITE_MANIFEST_NAME
        atomic_write_json(manifest_path, manifest)
        return {
            "ok": True,
            "archive": str(archive_path),
            "manifest": str(manifest_path),
            "release_id": release_id,
            "sha256": archive_sha256,
            "size_bytes": archive_path.stat().st_size,
            "components": components,
        }


def atomic_copy(source: Path, destination: Path) -> None:
    descriptor, temporary = tempfile.mkstemp(prefix=f".{destination.name}.", suffix=".tmp", dir=destination.parent)
    try:
        with os.fdopen(descriptor, "wb") as target, source.open("rb") as origin:
            while chunk := origin.read(1024 * 1024):
                target.write(chunk)
            target.flush()
            os.fsync(target.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, destination)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


if __name__ == "__main__":
    raise SystemExit(main())
