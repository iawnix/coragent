#!/usr/bin/env python3
"""Operator Job commands exposed by the installed ``coragent`` launcher."""

import argparse
import json
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
from _bootstrap import bootstrap_python_package

bootstrap_python_package(
    ROOT,
    install_root=os.environ.get("CORAGENT_INSTALL_ROOT"),
    workspace_from_argv=True,
)

from research_agent.application.execution import dispatch


def _expected_release_id(package_root: Path) -> str:
    parent = package_root.parent
    if parent.name == "releases":
        return package_root.name
    if parent.parent.name == "releases":
        return parent.name
    return ""


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="coragent job")
    sub = parser.add_subparsers(dest="command", required=True)
    settle = sub.add_parser("settle-orphan", help="audit and settle an intent with no receipt")
    target = settle.add_mutually_exclusive_group(required=True)
    target.add_argument("--workspace-id", help="registered workspace ID on the installation Host")
    target.add_argument("--workspace-root", "--workspace", dest="workspace_root",
                        help="local workspace root for offline settlement")
    settle.add_argument("--job-id", required=True)
    settle.add_argument("--reason", required=True)
    settle.add_argument("--request-id", required=True)
    args = parser.parse_args(argv)
    if args.command != "settle-orphan":
        parser.error("unsupported Job command")
    try:
        if args.workspace_id is not None:
            from research_agent.bootstrap import launcher
            from research_agent.bootstrap.installation_maintenance import assert_installation_available
            from research_agent.bootstrap.session_guard import require_guarded_installation

            install_root = os.environ.get("CORAGENT_INSTALL_ROOT")
            if not install_root:
                raise ValueError("--workspace-id requires an installation Host")
            assert_installation_available(install_root)
            installation = launcher.resolve_installation(ROOT, install_root)
            require_guarded_installation(installation.root)
            socket_path = launcher.ensure_host_running(installation)
            return launcher.exec_pi([
                launcher._node_binary(), str(ROOT / "apps/agent/host/jobs/settle-orphan.mjs"),
                str(socket_path), _expected_release_id(installation.package_root), args.workspace_id,
                args.job_id, args.reason, args.request_id,
            ], installation.root)
        result = dispatch("settle_orphan", {
            "workspace_root": args.workspace_root,
            "job_id": args.job_id,
            "reason": args.reason,
            "request_id": args.request_id,
        })
    except Exception as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
