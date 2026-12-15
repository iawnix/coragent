#!/usr/bin/env python3
"""Build and install CoRAgent directly from an immutable GitHub revision."""

from __future__ import annotations

import sys
from pathlib import Path

if __name__ == "__main__":
    package_root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(package_root / "packaging"), str(package_root / "backend/src"), str(package_root)]


from research_agent.bootstrap.layout import paths as app_paths

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

from coragent_packaging.installer._installation_metadata import write_installation_marker


FULL_SHA = re.compile(r"^[0-9a-fA-F]{40}$")
TAG = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,127}$")
PROGRESS_PREFIX = "@@coragent-progress@@"
GIT_RETRY_ATTEMPTS = 3


def run(command: list[str], *, cwd: Path | None = None) -> str:
    result = subprocess.run(command, cwd=cwd, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or "command failed: " + " ".join(command))
    return result.stdout.strip()


def retry_git(command: list[str], *, cwd: Path | None = None) -> str:
    last_error: RuntimeError | None = None
    for attempt in range(1, GIT_RETRY_ATTEMPTS + 1):
        try:
            return run(command, cwd=cwd)
        except RuntimeError as error:
            last_error = error
            if attempt < GIT_RETRY_ATTEMPTS:
                time.sleep(attempt)
    if last_error is None:
        raise RuntimeError("git command failed without diagnostics")
    raise last_error


def validate_ref(ref: str) -> None:
    if not (FULL_SHA.fullmatch(ref) or TAG.fullmatch(ref)) or ref.startswith((".", "/")) or ".." in ref:
        raise ValueError("--ref must be a branch, tag, or full 40-character commit SHA")


def validate_commit(commit: str) -> None:
    if not FULL_SHA.fullmatch(commit):
        raise ValueError("resolved commit must be a full 40-character SHA")


def validate_repo(repo: str) -> None:
    if re.fullmatch(r"git@[A-Za-z0-9._-]+:[^\s]+", repo) and repo.split(":", 1)[1].strip("/"):
        return
    parsed = urlparse(repo)
    if parsed.scheme == "file" and parsed.path.strip("/"):
        return
    if parsed.scheme not in {"https", "ssh", "git"} or not parsed.hostname:
        raise ValueError("--repo must be a valid https://, ssh://, git://, git@host:path, or file:// Git URL")
    if not parsed.path.strip("/"):
        raise ValueError("--repo must include an owner and repository")


def tree_digest(root: Path) -> str:
    # Match release capture: private config, caches and local_debug never
    # contribute bytes to source provenance, even for a local installation.
    from coragent_packaging.build._source_capture import inspect_source
    return "sha256:" + inspect_source(root)[3]


def checkout_github(repo: str, ref: str, destination: Path) -> str:
    validate_repo(repo)
    validate_ref(ref)
    last_error: RuntimeError | ValueError | None = None
    for filtered in (True, False):
        attempts = GIT_RETRY_ATTEMPTS if filtered else 1
        for attempt in range(attempts):
            if destination.is_symlink() or destination.is_file():
                destination.unlink()
            elif destination.exists():
                shutil.rmtree(destination)
            clone = ["git", "clone"]
            if filtered:
                clone.append("--filter=blob:none")
            clone.extend(("--no-checkout", repo, str(destination)))
            try:
                run(clone)
                retry_git(["git", "fetch", "--depth", "1", "origin", ref], cwd=destination)
                run(["git", "checkout", "--detach", "FETCH_HEAD"], cwd=destination)
                commit = run(["git", "rev-parse", "HEAD"], cwd=destination)
                if not FULL_SHA.fullmatch(commit):
                    raise ValueError("GitHub checkout did not resolve to a full commit SHA")
                return commit
            except (RuntimeError, ValueError) as error:
                last_error = error
                if destination.is_symlink() or destination.is_file():
                    destination.unlink()
                elif destination.exists():
                    shutil.rmtree(destination)
                if filtered and attempt < attempts - 1:
                    time.sleep(attempt + 1)
    if last_error is not None:
        raise last_error
    raise RuntimeError("GitHub checkout failed")


def install_uninstaller(install_root: Path, source_root: Path) -> Path:
    destination = install_root.expanduser().resolve()
    if destination.exists() or destination.is_symlink():
        if destination.is_symlink() or not destination.is_dir():
            raise ValueError(f"installation root must be a physical directory: {destination}")
    else:
        destination.mkdir(mode=0o700, parents=True)
    legacy = destination / "runtimes/maintenance"
    for directory in (legacy.parent, legacy):
        if directory.is_symlink() or (directory.exists() and not directory.is_dir()):
            raise ValueError(f"installer control path must be a physical directory: {directory}")
    private = destination / "libexec/maintenance"
    for directory in (destination / "libexec", private):
        if directory.exists() or directory.is_symlink():
            if directory.is_symlink() or not directory.is_dir():
                raise ValueError(f"installer control path must be a physical directory: {directory}")
        else:
            directory.mkdir(mode=0o700)
        directory.chmod(0o700)
    uninstaller = destination / "uninstall.sh"
    members = (
        "packaging/coragent_packaging/__init__.py",
        "packaging/coragent_packaging/installer/__init__.py",
        "packaging/coragent_packaging/installer/uninstall.py",
        "packaging/coragent_packaging/installer/installer.py",
        "packaging/coragent_packaging/installer/uninstall_link_relay.py",
        "packaging/coragent_packaging/installer/_terminal_ui.py",
        "packaging/coragent_packaging/installer/_installation_metadata.py",
        "packaging/coragent_packaging/installer/_job_install.py",
        "packaging/coragent_packaging/installer/_plugin_resources.py",
        "packaging/coragent_packaging/installer/_configuration.py",
        "backend/src/research_agent/__init__.py",
        "backend/src/research_agent/_version.py",
        "backend/src/research_agent/bootstrap/__init__.py",
        "backend/src/research_agent/bootstrap/installation_maintenance.py",
        "backend/src/research_agent/bootstrap/layout.py",
        "backend/src/research_agent/bootstrap/env.py",
        "backend/src/research_agent/foundation/__init__.py",
        "backend/src/research_agent/foundation/io.py",
        "backend/src/research_agent/foundation/secrets.py",
        "backend/src/research_agent/foundation/plugins.py",
        "backend/src/research_agent/foundation/plugin_manifest.py",
        "backend/src/research_agent/foundation/plugin_mcp.py",
        "backend/src/research_agent/foundation/plugin_sessions.py",
        "backend/src/research_agent/foundation/plugin_snapshot.py",
        "backend/src/research_agent/foundation/path_safety.py",
        "backend/src/research_agent/configuration/__init__.py",
        "backend/src/research_agent/configuration/configuration.py",
        "backend/src/research_agent/integrations/__init__.py",
    )
    copies = [(source_root / relative, private / relative, 0o600) for relative in members]
    # Resource recovery resolves each recorded immutable provider revision.
    # Its package remains installed until retirement succeeds.
    # Publish the entrypoint only after its complete recovery bundle is available.
    copies.append((source_root / "uninstall.sh", uninstaller, 0o755))
    for source, target, mode in copies:
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        descriptor, temporary_name = tempfile.mkstemp(prefix=f".{target.name}.", dir=target.parent)
        os.close(descriptor)
        temporary = Path(temporary_name)
        try:
            shutil.copyfile(source, temporary)
            temporary.chmod(mode)
            os.replace(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)
    write_installation_marker(destination)
    if legacy.exists():
        shutil.rmtree(legacy)
    return uninstaller


def emit_progress(enabled: bool, message: str) -> None:
    if enabled:
        print(f"{PROGRESS_PREFIX}{message}", file=sys.stderr, flush=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, help="GitHub repository URL")
    parser.add_argument("--ref", required=True, help="Branch, tag, or full commit SHA")
    parser.add_argument("--resolved-commit", help=argparse.SUPPRESS)
    parser.add_argument("--source-root", help=argparse.SUPPRESS)
    parser.add_argument("--install-root", required=True)
    parser.add_argument("--without-web", action="store_true", help="Omit the coragent-web component")
    parser.add_argument("--conda")
    parser.add_argument("--conda-root")
    parser.add_argument("--allow-dirty", action="store_true", help="Allow a dirty local source checkout for validation installs.")
    parser.add_argument("--progress", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--prepare-only", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    try:
        validate_ref(args.ref)
        if args.resolved_commit:
            validate_commit(args.resolved_commit)
        validate_repo(args.repo)
        with tempfile.TemporaryDirectory(prefix="coragent-github-") as temp:
            if args.source_root:
                source_root = Path(args.source_root).expanduser()
                if source_root.is_symlink() or not source_root.is_dir():
                    raise ValueError("--source-root must be a physical source directory")
                checkout = source_root.resolve()
                top_level = Path(run(["git", "rev-parse", "--show-toplevel"], cwd=checkout)).resolve()
                if top_level != checkout:
                    raise ValueError("--source-root must be the top level of its Git checkout")
                commit = run(["git", "rev-parse", "--verify", "HEAD"], cwd=checkout)
                validate_commit(commit)
                emit_progress(args.progress, "Using the locked CoRAgent source checkout")
            else:
                checkout = Path(temp) / "coragent"
                progress_message = (
                    "Checking out the locked CoRAgent revision"
                    if args.resolved_commit
                    else "Resolving the selected CoRAgent revision"
                )
                emit_progress(args.progress, progress_message)
                checkout_ref = args.resolved_commit or args.ref
                commit = checkout_github(args.repo, checkout_ref, checkout)
            if args.resolved_commit and commit.lower() != args.resolved_commit.lower():
                raise ValueError(
                    f"locked CoRAgent commit mismatch: expected {args.resolved_commit}, checked out {commit}"
                )
            digest = tree_digest(checkout)
            output = Path(temp) / "package"
            build = [sys.executable, "packaging/coragent_packaging/build/build_package.py", "--output-dir", str(output), "--json"]
            if args.without_web:
                build.append("--without-web")
            if args.allow_dirty:
                build.append("--allow-dirty")
            emit_progress(args.progress, "Building the validated CoRAgent package")
            built = json.loads(run(build, cwd=checkout))
            install = [sys.executable, "packaging/coragent_packaging/installer/install_package.py", "--manifest", built["manifest"], "--archive", built["archive"], "--install-root", args.install_root, "--json"]
            if args.prepare_only:
                install.append('--prepare-only')
            if args.allow_dirty:
                install.append("--allow-dirty")
            if args.conda:
                install.extend(["--conda", args.conda])
            if args.conda_root:
                install.extend(["--conda-root", args.conda_root])
            emit_progress(args.progress, "Installing the local recovery uninstaller")
            uninstaller = (Path(args.install_root) / 'uninstall.sh' if args.prepare_only
                           else install_uninstaller(Path(args.install_root), checkout))
            emit_progress(args.progress, "Preparing the managed runtime and release")
            installed = json.loads(run(install, cwd=checkout))
            provenance = app_paths(Path(args.install_root).expanduser().resolve()).state / 'installation/source-provenance.json'
            provenance.parent.mkdir(parents=True, exist_ok=True)
            provenance_data = {"schema_version": "coragent-source-provenance/1", "repo": args.repo, "ref": args.ref, "commit": commit, "tree_digest": digest, "installed_at_utc": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")}
            if not args.prepare_only:
                provenance.write_text(json.dumps(provenance_data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            result = {
                "commit": commit,
                "tree_digest": digest,
                "manifest": built["manifest"],
                "release_id": installed.get("release_id"),
                "package_root": installed.get("package_root"),
                "launchers": installed.get("launchers"),
                "runtime": installed.get("runtime"),
                "provenance": str(provenance),
                "uninstaller": str(uninstaller),
                **({'prepared': installed['prepared'], 'provenance_data': provenance_data} if args.prepare_only else {}),
            }
            emit_progress(args.progress, "Installation artifacts verified")
        if args.json:
            print(json.dumps(result, indent=2, sort_keys=True))
        else:
            print(f"installed: {result['release_id'] or 'package'}")
            print(f"commit: {result['commit']}")
        return 0
    except (OSError, RuntimeError, ValueError, json.JSONDecodeError) as error:
        print(f"GitHub source install failed: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
