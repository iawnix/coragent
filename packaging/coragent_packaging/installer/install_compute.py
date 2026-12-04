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
import tempfile

from research_agent.bootstrap.layout import paths as app_paths
from research_agent.jobs.config_contract import configured_targets, load_job_config
from coragent_packaging.installer import _job_acceptance, _job_install, verify_tri_nodes

ROOT = Path(__file__).resolve().parents[3]


def parse_args(argv: list[str] | None = None) -> tuple[argparse.Namespace, list[str]]:
    parser = argparse.ArgumentParser(
        prog="install.sh compute",
        description="Prepare scientific compute environments and verify execution targets independently of CoRAgent Core.",
    )
    sub = parser.add_subparsers(dest="action", required=True)

    prep = sub.add_parser("prepare", help="Prepare compute target Conda environments and update execution bindings.")
    prep.add_argument("--install-root", default=os.environ.get("CORAGENT_INSTALL_ROOT"))
    prep.add_argument("--config", help="CoRAgent config.toml.")
    prep.add_argument("--job-config", help="Execution platform TOML to import/update.")
    prep.add_argument("--name-resolver-config", help="Optional chemical name-resolver TOML to bind.")
    prep.add_argument("--pack", action="append", default=None, help="Domain Pack ID/path supplying environment profiles.")
    prep.add_argument("--job-profile", action="append", default=None, metavar="PLATFORM/ENTRY:PROFILE")
    prep.add_argument("--job-conda", action="append", default=None, metavar="PLATFORM/ENTRY=/abs/conda")
    prep.add_argument("--job-software-root", action="append", default=None, metavar="PLATFORM/ENTRY=/abs/store")
    prep.add_argument("--verify-job-target", action="append", default=None, metavar="PLATFORM/ENTRY")
    prep.add_argument("--offline-job-cache", help="Offline Conda/pip package cache directory.")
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

    sub.add_parser("verify-tri", help="Run explicit per-node TRI acceptance (forwards to verify_tri_nodes.py).", add_help=False)

    if argv is None:
        argv = sys.argv[1:]
    if argv[:1] == ["verify-tri"]:
        return argparse.Namespace(action="verify-tri"), argv[1:]
    return parser.parse_args(argv), []


def main(argv: list[str] | None = None) -> int:
    args, remainder = parse_args(argv)
    if args.action == "verify-tri":
        forwarded = list(remainder)
        if "--package-root" not in forwarded and not any(a.startswith("--package-root=") for a in forwarded):
            if "-h" not in forwarded and "--help" not in forwarded:
                forwarded = ["--package-root", str(ROOT), *forwarded]
        old_argv = sys.argv
        try:
            sys.argv = ["verify_tri_nodes.py", *forwarded]
            return int(verify_tri_nodes.main())
        finally:
            sys.argv = old_argv

    if args.action == "prepare":
        layout = app_paths(args.install_root, config_file=args.config)
        args.install_root = str(layout.root)
        # Compute preparation never mutates Qrun daemons; use `install.sh qrun` for Qrun lifecycle.
        args.without_managed_qrun = True
        package = Path(args.source_root).expanduser().resolve() if args.source_root else ROOT
        plan = _job_install.plan(args, package)
        if args.dry_run:
            print(json.dumps({
                "dry_run": True,
                "action": "compute_prepare",
                "install_root": str(layout.root),
                "scientific_execution": _job_install.preview(plan),
            }, indent=2))
            return 0
        layout.initialize()
        prepared = _job_install.prepare(plan, args, package, sys.executable)
        _job_install.assert_inputs_unchanged(prepared)
        published = _job_install.publish(prepared)
        _job_install.verify_publication(prepared, sys.executable, package)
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
        targets = list(args.target or sorted(configured_targets(settings)))
        if not targets:
            raise ValueError("no execution targets configured to verify")
        with tempfile.TemporaryDirectory(prefix="coragent-compute-verify-") as tmpdir:
            report = _job_acceptance.accept(config_path, ROOT, Path(tmpdir) / "jobs", targets, args.timeout)
        if args.json:
            print(json.dumps(report, indent=2))
        else:
            for name, row in report.get("targets", {}).items():
                print(f"{name}: {row.get('status')}")
        failed = any(row.get("status") != "execution_verified" for row in report.get("targets", {}).values())
        return 1 if failed else 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
