#!/usr/bin/env python3
"""Explicit TRI node/backend acceptance using ordinary, bounded CoRAgent Jobs."""
from __future__ import annotations

import sys
from pathlib import Path

import argparse
import os
from concurrent.futures import ThreadPoolExecutor
import copy
import json
import re
import tomllib


def settings_from_config(config):
    from research_agent.jobs.config_contract import validate_job_config
    document = tomllib.loads(config.read_text())
    if 'schema_version' in document:
        from research_agent.bootstrap.layout import paths as app_paths
        effective = app_paths(config_file=config).effective_execution(resolve_credentials=True)
        if effective is None:
            raise ValueError('execution configuration is not configured in config.toml or execution.d/')
        document = {'execution': effective}
    return validate_job_config(document)


def verify(config, package, directory, target, nodes, timeout, *, workers=4):
    from coragent_packaging.installer._job_acceptance import accept
    from coragent_packaging.installer._job_install import toml_bytes, write_private
    from research_agent.jobs.config_contract import configuration_document, binding_digest

    settings = settings_from_config(config)
    selected = settings['targets'].get(target)
    if not selected or selected.get('executor') != 'tri':
        raise ValueError('TRI acceptance requires executor=tri')
    if (not isinstance(nodes, list) or not nodes
            or any(not isinstance(node, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', node) for node in nodes)
            or len(set(nodes)) != len(nodes)):
        raise ValueError('nodes must be a nonempty list of unique node names')
    if timeout <= 0:
        raise ValueError('timeout must be positive')
    # Never edit the active installation or mix acceptance with a research run.
    directory.mkdir(parents=True, mode=0o700, exist_ok=False)
    report = {'schema_version': 'coragent-tri-node-readiness/1', 'target': target,
              'configuration_sha256': binding_digest(settings), 'coverage': 'selected_nodes_only',
              'unselected_nodes': 'not_verified', 'nodes': {}}

    def verify_one(node):
        node_dir = directory / node
        pinned = copy.deepcopy(selected)
        pinned['handler_environment'] = {**pinned.get('handler_environment', {}), 'CORAGENT_TRI_NODE': node}
        candidate_settings = copy.deepcopy(settings)
        candidate_settings['targets'][target] = pinned
        document = configuration_document(candidate_settings)
        candidate = node_dir / 'config.toml'
        write_private(candidate, toml_bytes(document))
        try:
            result = accept(candidate, package, node_dir / 'jobs', [target], timeout, expected_node=node)
        finally:
            # Never leave resolved TRI credentials on disk in the acceptance directory.
            candidate.unlink(missing_ok=True)
        row = result['targets'][target]
        row['configuration_sha256'] = result['configuration_sha256']
        return node, row

    max_workers = max(1, min(int(workers), len(nodes)))
    if max_workers == 1:
        results = [verify_one(node) for node in nodes]
    else:
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            results = list(pool.map(verify_one, nodes))
    for node, row in results:
        report['nodes'][node] = row
    write_private(directory / 'report.json', (json.dumps(report, indent=2) + '\n').encode())
    return report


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
    # The plugin is independent of the Core package layout. Import only the
    # explicitly selected installed packaging helpers; business code comes from
    # the installed runtime Python, never a guessed checkout backend/src.
    package = args.package_root.expanduser().resolve(strict=True)
    sys.path.insert(0, str(package / "packaging"))
    from research_agent.jobs.config_contract import resolve_target
    selected = resolve_target(settings_from_config(args.config), {"platform": args.platform,
        **({"scheduler_entry": args.scheduler_entry} if args.scheduler_entry else {})}, scheduler="tri")
    report = verify(args.config.resolve(), package, args.directory.resolve(),
                    selected, args.nodes, args.timeout, workers=args.workers)
    return int(any(row['status'] != 'execution_verified' or (not args.allow_untested_backends and row['untested_backends'])
                   for row in report['nodes'].values()))


if __name__ == '__main__':
    raise SystemExit(main())
