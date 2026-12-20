#!/usr/bin/env python3
"""Installed coragent terminal launcher entrypoint."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
from _bootstrap import activate_source_package


def main(argv: list[str] | None = None) -> int:
    if not (ROOT / "package.json").is_file():
        print(
            "coragent: no installed Agent component; install a validated CoRAgent package before starting",
            file=sys.stderr,
        )
        return 1
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--install-root", required=True)
    parser.add_argument("arguments", nargs=argparse.REMAINDER)
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)
    forwarded = list(args.arguments)
    if forwarded[:1] == ["--"]:
        forwarded.pop(0)
    if forwarded == ["--version"]:
        print("CoRAgent " + json.loads((ROOT / "package.json").read_text())["version"])
        return 0
    # The launcher uses only the standard library until it has selected an
    # execution mode. A thin UI must not initialize the scientific environment.
    # Native Pi, Worker, and lifecycle paths still require it inside launch().
    activate_source_package(ROOT)
    if forwarded[:1] in (["backup"], ["gc"]):
        from research_agent.bootstrap.migration import main as migration_main
        return migration_main(["--install-root", args.install_root, *forwarded])
    if forwarded[:1] == ["migrate"]:
        from research_agent.bootstrap.migration import main as migration_main
        return migration_main(["--install-root", args.install_root, *forwarded[1:]])
    if forwarded == ["reload-config"]:
        from research_agent.bootstrap.layout import paths as app_paths
        app_paths(args.install_root).materialize(strict=True)
        print(json.dumps({"ok": True, "reloaded": True}))
        return 0
    if forwarded[:1] == ["job"]:
        import os
        import runpy
        job_script = str(ROOT / "apps/cli/job.py")
        prev_install_root = os.environ.get("CORAGENT_INSTALL_ROOT")
        saved_argv = list(sys.argv)
        os.environ["CORAGENT_INSTALL_ROOT"] = str(Path(args.install_root).resolve())
        sys.argv[:] = [job_script, *forwarded[1:]]
        try:
            job_main = runpy.run_path(job_script)["main"]
            return job_main(forwarded[1:])
        finally:
            sys.argv[:] = saved_argv
            if prev_install_root is None:
                os.environ.pop("CORAGENT_INSTALL_ROOT", None)
            else:
                os.environ["CORAGENT_INSTALL_ROOT"] = prev_install_root
    from research_agent.bootstrap.launcher import main as launcher_main

    return launcher_main(forwarded, package_root=ROOT, install_root=args.install_root)


if __name__ == "__main__":
    raise SystemExit(main())
