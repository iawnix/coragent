#!/usr/bin/env python3
"""Independent compute-environment provisioning and node-acceptance CLI."""
from __future__ import annotations

import sys
from pathlib import Path

if __name__ == "__main__":
    package_root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(package_root / "packaging"), str(package_root / "backend/src"), str(package_root)]

import argparse
import json
import os
import re
import subprocess
import tempfile
import tomllib

from research_agent.bootstrap.layout import (
    load_execution_dropins,
    merge_execution_config,
    parse_execution_dropin,
    paths as app_paths,
)
from research_agent.configuration.configuration import atomic_write, toml_text
from research_agent.jobs.config_contract import (
    configured_targets,
    default_target,
    load_job_config,
    target_identity,
    validate_job_config,
)
from coragent_packaging.installer import _configuration, _job_acceptance, _job_install

ROOT = Path(__file__).resolve().parents[3]
_PLUGIN_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


def _run_acceptance(layout, config_path: Path, package_root: Path, directory: Path, targets: list[str], timeout: int) -> dict:
    managed = _managed_python(layout)
    if Path(managed).resolve() != Path(sys.executable).resolve():
        report_path = directory.parent / "readiness.json"
        command = [
            managed, "-B",
            str(package_root / "packaging/coragent_packaging/installer/_job_acceptance.py"),
            "--config", str(config_path),
            "--package-root", str(package_root),
            "--directory", str(directory),
            "--report", str(report_path),
            "--targets", json.dumps(targets),
            "--timeout", str(timeout),
            "--install-root", str(layout.root),
        ]
        completed = subprocess.run(
            command,
            text=True,
            capture_output=True,
            env=_job_install.acceptance_environment(package_root, managed, install_root=layout.root),
            check=False,
        )
        if report_path.is_file():
            return json.loads(report_path.read_text(encoding="utf-8"))
        detail = (completed.stderr or completed.stdout or "").strip()
        raise RuntimeError(f"compute acceptance failed: {detail or f'exit {completed.returncode}'}")
    return _job_acceptance.accept(
        config_path, package_root, directory, targets, timeout,
        install_root=layout.root,
    )


def _active_package_root(layout) -> Path:
    installed = layout.current / "agent"
    if (installed / "package.json").is_file():
        return installed.resolve()
    return ROOT


def _managed_python(layout) -> str:
    manifest = layout.runtime_home / "env.json"
    if manifest.is_file() and not manifest.is_symlink():
        try:
            data = json.loads(manifest.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = None
        if isinstance(data, dict):
            candidate = data.get("python_executable")
            if isinstance(candidate, str) and candidate and Path(candidate).is_file():
                return str(Path(candidate))
    return sys.executable


def _validate_plugin_name(raw: str) -> str:
    name = raw[:-5] if raw.endswith(".toml") else raw
    if not _PLUGIN_NAME_RE.fullmatch(name) or ".." in name:
        raise ValueError(f"invalid compute environment name: {raw!r}")
    return name


def _read_plugin_file(path: Path) -> tuple[dict, str]:
    raw_path = path.expanduser()
    if raw_path.is_symlink():
        raise ValueError(f"compute environment file cannot be a symbolic link: {path}")
    resolved = raw_path.resolve()
    if not resolved.is_file():
        raise ValueError(f"compute environment file is missing or not a regular file: {path}")
    raw_text = resolved.read_text(encoding="utf-8")
    try:
        parsed_raw = tomllib.loads(raw_text)
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"compute environment TOML is invalid ({resolved}): {exc}") from exc
    fragment = parse_execution_dropin(parsed_raw, resolved.name)
    return fragment, raw_text


def _preview_merged_execution(layout, dropin_name: str, fragment: dict | None):
    document = layout.configuration.read(required=False)
    existing = [
        (filename, frag)
        for filename, frag in load_execution_dropins(layout.execution_dir)
        if filename != dropin_name
    ]
    if fragment is not None:
        existing.append((dropin_name, fragment))
        existing.sort(key=lambda item: item[0])
    merged = merge_execution_config(document.get("execution"), existing)
    if merged is None:
        return None, None
    resolved = layout.configuration.resolve_credentials(merged)
    validated = validate_job_config({"execution": resolved})
    return merged, validated


def parse_args(argv: list[str] | None = None) -> tuple[argparse.Namespace, list[str]]:
    parser = argparse.ArgumentParser(
        prog="install.sh compute",
        description="Attach, detach, list, prepare, and verify compute environments independently of CoRAgent Core.",
    )
    sub = parser.add_subparsers(dest="action", required=True)

    attach = sub.add_parser(
        "attach",
        help="Attach a pluggable compute-environment TOML under config/execution.d/ and hot-reload generated/job.toml.",
    )
    attach.add_argument("source", help="Path to a compute-environment TOML file ([execution] or [platforms.*]).")
    attach.add_argument("--name", help="Plugin name inside execution.d/ (defaults to source filename stem).")
    attach.add_argument("--install-root", default=os.environ.get("CORAGENT_INSTALL_ROOT"))
    attach.add_argument("--config", help="CoRAgent config.toml.")
    attach.add_argument("--replace", action="store_true", help="Replace an existing attached compute environment of the same name.")
    attach.add_argument("--verify", action="store_true", help="Run offline acceptance Jobs on newly attached targets; roll back on failure.")
    attach.add_argument("--timeout", type=int, default=180, help="Timeout in seconds when --verify is used.")
    attach.add_argument("--dry-run", action="store_true")
    attach.add_argument("--json", action="store_true")

    detach = sub.add_parser(
        "detach",
        help="Detach a compute-environment plugin from config/execution.d/ and hot-reload generated/job.toml.",
    )
    detach.add_argument("name", help="Attached compute environment name (with or without .toml).")
    detach.add_argument("--install-root", default=os.environ.get("CORAGENT_INSTALL_ROOT"))
    detach.add_argument("--config", help="CoRAgent config.toml.")
    detach.add_argument("--dry-run", action="store_true")
    detach.add_argument("--json", action="store_true")

    listing = sub.add_parser(
        "list",
        help="List attached compute-environment plugins and active execution targets.",
    )
    listing.add_argument("--install-root", default=os.environ.get("CORAGENT_INSTALL_ROOT"))
    listing.add_argument("--config", help="CoRAgent config.toml.")
    listing.add_argument("--json", action="store_true")

    prep = sub.add_parser("prepare", help="Prepare compute target Conda environments and update execution bindings.")
    prep.add_argument("--install-root", default=os.environ.get("CORAGENT_INSTALL_ROOT"))
    prep.add_argument("--config", help="CoRAgent config.toml.")
    prep.add_argument("--job-config", help="Execution platform TOML to import/update.")
    prep.add_argument("--plugin", action="append", default=None, help="Plugin ID/path supplying environment profiles.")
    prep.add_argument("--job-profile", action="append", default=None, metavar="PLATFORM/ENTRY:PROFILE")
    prep.add_argument("--job-conda", action="append", default=None, metavar="PLATFORM/ENTRY=/abs/conda")
    prep.add_argument("--job-software-root", action="append", default=None, metavar="PLATFORM/ENTRY=/abs/store")
    prep.add_argument("--verify-job-target", action="append", default=None, metavar="PLATFORM/ENTRY")
    prep.add_argument("--job-offline", action="store_true", help="Provision Conda environments strictly offline using local caches.")
    prep.add_argument("--job-check-timeout", type=int, default=180, help="Acceptance check timeout in seconds.")
    prep.add_argument("--source-root", help="Source checkout root containing packs/ (defaults to current checkout).")
    prep.add_argument("--conda-root", help="Optional local Conda root.")
    prep.add_argument("--dry-run", action="store_true")
    prep.add_argument("--json", action="store_true")

    ver = sub.add_parser("verify", help="Run bounded offline acceptance Jobs against configured execution targets.")
    ver.add_argument("--install-root", default=os.environ.get("CORAGENT_INSTALL_ROOT"))
    ver.add_argument("--config", help="CoRAgent config.toml.")
    ver.add_argument("--job-config", help="Explicit job.toml path (defaults to installation generated job.toml).")
    ver.add_argument("--target", action="append", default=None, metavar="PLATFORM/ENTRY", help="Target(s) to verify; defaults to all configured targets.")
    ver.add_argument("--timeout", type=int, default=180)
    ver.add_argument("--json", action="store_true")

    if argv is None:
        argv = sys.argv[1:]
    return parser.parse_args(argv), []


def _failed_targets(report: dict, expected_targets: list[str]) -> list[str]:
    rows = report.get("targets", {})
    return [
        name
        for name in expected_targets
        if rows.get(name, {}).get("status") != "execution_verified"
    ]


def _attach_compute(args: argparse.Namespace) -> int:
    layout = app_paths(args.install_root, config_file=args.config)
    source = Path(args.source)
    plugin_name = _validate_plugin_name(args.name or source.stem)
    dropin_filename = f"{plugin_name}.toml"
    destination = layout.execution_dir / dropin_filename
    fragment, _ = _read_plugin_file(source)
    if destination.exists() and not args.replace:
        raise ValueError(f"compute environment {plugin_name!r} is already attached at {destination}; pass --replace to update it")
    if destination.is_symlink():
        raise ValueError(f"compute environment destination cannot be a symlink: {destination}")

    _, validated = _preview_merged_execution(layout, dropin_filename, fragment)
    attached_platforms = sorted(fragment["platforms"])
    all_targets = configured_targets(validated)
    attached_targets = sorted(
        target_name
        for target_name in all_targets
        if target_identity(target_name)["platform"] in attached_platforms
    )

    if args.dry_run:
        payload = {
            "dry_run": True,
            "action": "compute_attach",
            "install_root": str(layout.root),
            "name": plugin_name,
            "destination": str(destination),
            "platforms": attached_platforms,
            "targets": attached_targets,
            "default_target": default_target(validated),
        }
        print(json.dumps(payload, indent=2))
        return 0

    normalized_content = toml_text({"execution": fragment})
    verification_report = None
    with _configuration.locked_publication(layout.root) as locked:
        previous_bytes = destination.read_bytes() if destination.is_file() else None
        locked.execution_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(locked.execution_dir, 0o700)
        try:
            atomic_write(destination, normalized_content)
            locked.materialize(strict=True)
            if args.verify:
                package_root = _active_package_root(locked)
                with tempfile.TemporaryDirectory(prefix="coragent-compute-attach-verify-") as tmpdir:
                    verification_report = _run_acceptance(
                        locked, locked.job_config, package_root, Path(tmpdir) / "jobs", attached_targets, args.timeout,
                    )
                failed = _failed_targets(verification_report, attached_targets)
                if failed:
                    raise ValueError(f"compute environment verification failed for targets: {', '.join(failed)}")
        except BaseException:
            if previous_bytes is not None:
                atomic_write(destination, previous_bytes.decode("utf-8"))
            else:
                destination.unlink(missing_ok=True)
            raise

    payload = {
        "ok": True,
        "action": "compute_attach",
        "install_root": str(layout.root),
        "name": plugin_name,
        "destination": str(destination),
        "job_config": str(layout.job_config),
        "platforms": attached_platforms,
        "targets": attached_targets,
        "default_target": default_target(validated),
        "hot_reloaded": True,
        **({"verification": verification_report} if verification_report is not None else {}),
    }
    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        print(
            f"Attached compute environment '{plugin_name}' ({', '.join(attached_targets)}) -> {destination}\n"
            f"Hot-reloaded {layout.job_config} (no CoRAgent restart required)."
        )
    return 0


def _detach_compute(args: argparse.Namespace) -> int:
    layout = app_paths(args.install_root, config_file=args.config)
    plugin_name = _validate_plugin_name(args.name)
    dropin_filename = f"{plugin_name}.toml"
    destination = layout.execution_dir / dropin_filename
    if destination.is_symlink() or not destination.is_file():
        raise ValueError(f"attached compute environment not found: {plugin_name!r} ({destination})")

    _, remaining_validated = _preview_merged_execution(layout, dropin_filename, None)
    remaining_targets = sorted(configured_targets(remaining_validated)) if remaining_validated else []

    if args.dry_run:
        payload = {
            "dry_run": True,
            "action": "compute_detach",
            "install_root": str(layout.root),
            "name": plugin_name,
            "destination": str(destination),
            "remaining_targets": remaining_targets,
        }
        print(json.dumps(payload, indent=2))
        return 0

    with _configuration.locked_publication(layout.root) as locked:
        previous_bytes = destination.read_bytes()
        try:
            destination.unlink()
            locked.materialize(strict=True)
        except BaseException:
            atomic_write(destination, previous_bytes.decode("utf-8"))
            raise

    payload = {
        "ok": True,
        "action": "compute_detach",
        "install_root": str(layout.root),
        "name": plugin_name,
        "removed": str(destination),
        "job_config_active": layout.job_config.is_file(),
        "remaining_targets": remaining_targets,
        "hot_reloaded": True,
    }
    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        state_msg = f"remaining targets: {', '.join(remaining_targets)}" if remaining_targets else "no active compute targets"
        print(f"Detached compute environment '{plugin_name}' ({state_msg}; no CoRAgent restart required).")
    return 0


def _list_compute(args: argparse.Namespace) -> int:
    layout = app_paths(args.install_root, config_file=args.config)
    document = layout.configuration.read(required=False)
    dropins = []
    if layout.execution_dir.exists():
        for filename, fragment in load_execution_dropins(layout.execution_dir):
            dropins.append({
                "name": filename[:-5],
                "path": str(layout.execution_dir / filename),
                "platforms": sorted(fragment["platforms"]),
            })
    active_targets = []
    active_default = None
    if layout.job_config.is_file():
        settings = load_job_config(layout.job_config)
        active_default = default_target(settings)
        for name, target in sorted(configured_targets(settings).items()):
            active_targets.append({
                "target": name,
                "transport": target.get("transport"),
                "executor": target.get("executor"),
                "default": name == active_default,
            })
    payload = {
        "install_root": str(layout.root),
        "execution_dir": str(layout.execution_dir),
        "config_toml_has_execution": "execution" in document,
        "job_config": str(layout.job_config),
        "job_config_active": layout.job_config.is_file(),
        "default_target": active_default,
        "plugins": dropins,
        "targets": active_targets,
    }
    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        print(f"Install root: {layout.root}")
        print(f"Attached compute plugins ({len(dropins)}):")
        for plugin in dropins:
            print(f"  - {plugin['name']}: platforms={', '.join(plugin['platforms'])} ({plugin['path']})")
        if not dropins:
            print("  (none)")
        print(f"Active execution targets ({len(active_targets)}):")
        for item in active_targets:
            marker = " [default]" if item["default"] else ""
            print(f"  - {item['target']} ({item['transport']}/{item['executor']}){marker}")
        if not active_targets:
            print("  (none)")
    return 0


def main(argv: list[str] | None = None) -> int:
    args, remainder = parse_args(argv)
    if args.action == "attach":
        return _attach_compute(args)

    if args.action == "detach":
        return _detach_compute(args)

    if args.action == "list":
        return _list_compute(args)

    if args.action == "prepare":
        layout = app_paths(args.install_root, config_file=args.config)
        args.install_root = str(layout.root)
        package = Path(args.source_root).expanduser().resolve() if args.source_root else _active_package_root(layout)
        python = _managed_python(layout)
        plan = _job_install.plan(args, package)
        if args.dry_run:
            print(json.dumps({
                "dry_run": True,
                "action": "compute_prepare",
                "install_root": str(layout.root),
                "scientific_execution": _job_install.preview(plan),
            }, indent=2))
            return 0
        with _configuration.locked_publication(layout.root):
            prepared = _job_install.prepare(plan, args, package, python)
            _job_install.assert_inputs_unchanged(prepared)
            published = _job_install.publish(prepared)
            _job_install.verify_publication(prepared, python, timeout=args.job_check_timeout)
        payload = {
            "ok": True,
            "install_root": str(layout.root),
            "published": published,
            "readiness": prepared.get("readiness"),
        }
        if args.json:
            print(json.dumps(payload, indent=2))
        else:
            print(f"Prepared compute configuration for {layout.root} (status: {published['job']['status']})")
        return 0

    if args.action == "verify":
        layout = app_paths(args.install_root, config_file=args.config)
        config_path = Path(args.job_config).expanduser().resolve() if args.job_config else layout.job_config
        if not config_path.is_file():
            raise ValueError(f"execution job configuration not found: {config_path}")
        settings = load_job_config(config_path)
        configured = configured_targets(settings)
        if args.target:
            unknown = [name for name in args.target if name not in configured]
            if unknown:
                raise ValueError(
                    f"unknown execution target(s): {', '.join(unknown)}; "
                    f"configured: {', '.join(sorted(configured))}"
                )
            targets = list(dict.fromkeys(args.target))
        else:
            targets = sorted(configured)
        if not targets:
            raise ValueError("no execution targets configured to verify")
        package_root = _active_package_root(layout)
        with tempfile.TemporaryDirectory(prefix="coragent-compute-verify-") as tmpdir:
            report = _run_acceptance(
                layout, config_path, package_root, Path(tmpdir) / "jobs", targets, args.timeout,
            )
        if args.json:
            print(json.dumps(report, indent=2))
        else:
            rows = report.get("targets", {})
            for name in targets:
                print(f"{name}: {rows.get(name, {}).get('status', 'missing')}")
        return 1 if _failed_targets(report, targets) else 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
