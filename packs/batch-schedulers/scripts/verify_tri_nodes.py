#!/usr/bin/env python3
"""Explicit TRI node/backend acceptance using ordinary, bounded CoRAgent Jobs."""
from __future__ import annotations

from pathlib import Path

import argparse
import os
import json


def settings_from_config(config):
    from research_agent.public.execution import settings_from_config as load
    return load(config)


def verify(config, package, directory, target, nodes, timeout, *, workers=4):
    from research_agent.public.execution import verify_nodes
    return verify_nodes(
        config,
        package,
        directory,
        target,
        nodes,
        timeout,
        node_env_var="CORAGENT_TRI_NODE",
        schema_version="coragent-tri-node-readiness/1",
        expected_executor="tri",
        workers=workers,
    )


def main(argv: list[str] | None = None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, required=True)
    parser.add_argument('--package-root', type=Path, default=os.environ.get('CORAGENT_PACKAGE_ROOT'), required=not bool(os.environ.get('CORAGENT_PACKAGE_ROOT')))
    parser.add_argument('--directory', type=Path, required=True, help='New private acceptance directory')
    parser.add_argument('--platform', required=True)
    parser.add_argument('--scheduler-entry', help='TRI scheduler entry in the selected platform')
    parser.add_argument('--nodes', type=json.loads, required=True, help='JSON array of exact TRI node names')
    parser.add_argument('--timeout', type=int, default=180)
    parser.add_argument('--workers', type=int, default=4, help='Concurrent node verification workers')
    parser.add_argument('--allow-untested-backends', action='store_true',
                        help='Do not fail when custom backends without built-in profile checks are present')
    args = parser.parse_args(argv)
    package = args.package_root.expanduser().resolve(strict=True)
    from research_agent.public.execution import resolve_target
    selected = resolve_target(settings_from_config(args.config), {"platform": args.platform,
        **({"scheduler_entry": args.scheduler_entry} if args.scheduler_entry else {})}, scheduler="tri")
    report = verify(args.config.resolve(), package, args.directory.resolve(),
                    selected, args.nodes, args.timeout, workers=args.workers)
    return int(any(row['status'] != 'execution_verified' or (not args.allow_untested_backends and row['untested_backends'])
                   for row in report['nodes'].values()))


if __name__ == '__main__':
    raise SystemExit(main())
