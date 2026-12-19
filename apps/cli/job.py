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


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="coragent job")
    sub = parser.add_subparsers(dest="command", required=True)
    settle = sub.add_parser("settle-orphan", help="audit and settle an intent with no receipt")
    settle.add_argument("--workspace", required=True, help="absolute workspace root")
    settle.add_argument("--job-id", required=True)
    settle.add_argument("--reason", required=True)
    settle.add_argument("--request-id", required=True)
    args = parser.parse_args(argv)
    if args.command != "settle-orphan":
        parser.error("unsupported Job command")
    try:
        result = dispatch("settle_orphan", {
            "workspace_root": args.workspace,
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

