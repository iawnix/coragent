"""Public execution configuration and per-node acceptance API, version 1."""
from __future__ import annotations
from concurrent.futures import ThreadPoolExecutor
import copy
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import tomllib

from research_agent.foundation.path_safety import path_has_symlink

__all__ = ("settings_from_config", "resolve_target", "accept", "verify_nodes")


def _write_private(path, content):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix='.' + path.name)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _toml_scalar(value):
    if value is None:
        raise ValueError('TOML does not support null values')
    if isinstance(value, bool):
        return 'true' if value else 'false'
    if isinstance(value, (int, float, str)):
        return json.dumps(value)
    if isinstance(value, list):
        return '[' + ', '.join(_toml_scalar(item) for item in value) + ']'
    raise ValueError(f'unsupported TOML value type: {type(value).__name__}')


def _toml_bytes(document):
    lines = []

    def table(path, values):
        if path:
            lines.append('[' + '.'.join(json.dumps(key) for key in path) + ']')
        for key, value in values.items():
            if value is None or isinstance(value, dict):
                continue
            if isinstance(value, list) and any(isinstance(item, dict) for item in value):
                continue
            lines.append(json.dumps(key) + ' = ' + _toml_scalar(value))
        for key, value in values.items():
            if isinstance(value, dict):
                table((*path, key), value)
            elif isinstance(value, list) and any(isinstance(item, dict) for item in value):
                for item in value:
                    if not isinstance(item, dict):
                        raise ValueError('mixed array-of-tables entries are not supported in TOML')
                    lines.append('[[' + '.'.join(json.dumps(part) for part in (*path, key)) + ']]')
                    for subkey, subval in item.items():
                        if subval is None or isinstance(subval, dict):
                            continue
                        lines.append(json.dumps(subkey) + ' = ' + _toml_scalar(subval))
                    for subkey, subval in item.items():
                        if isinstance(subval, dict):
                            table((*path, key, subkey), subval)

    table((), document)
    return ('\n'.join(lines) + '\n').encode('utf-8')


def accept(config, package, directory, targets, timeout, *, expected_node=None):
    # Invoke the package-owned public adapter; the installed wheel never imports
    # installer implementation modules or changes its module search path.
    config = Path(config)
    package = Path(package)
    directory = Path(directory)
    script = package / 'packaging/coragent_packaging/installer/acceptance.py'
    if path_has_symlink(script) or not script.is_file():
        raise RuntimeError(f'Installation acceptance adapter is missing or invalid: {script}')
    request = dict(config=str(config), package=str(package), directory=str(directory),
                   targets=targets, timeout=timeout, expected_node=expected_node)
    process_timeout = max(30, int(timeout) * max(1, len(targets)) + 60)
    child = subprocess.Popen(
        [sys.executable, '-B', str(script)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        stdout, stderr = child.communicate(json.dumps(request), timeout=process_timeout)
    except subprocess.TimeoutExpired as exc:
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        child.wait()
        raise RuntimeError(f'Installation acceptance timed out after {process_timeout}s; inspect the retained acceptance directory') from exc
    if child.returncode:
        detail = (stderr or '').strip().splitlines()
        summary = detail[-1][:240] if detail else f'exit status {child.returncode}'
        raise RuntimeError(f'Installation acceptance failed ({summary}); inspect the retained acceptance directory')
    return json.loads(stdout)


def resolve_target(settings, selection, *, scheduler=None):
    from research_agent.jobs.config_contract import resolve_target as resolve
    return resolve(settings, selection, scheduler=scheduler)


def settings_from_config(config):
    from research_agent.jobs.config_contract import validate_job_config
    config = Path(config)
    document = tomllib.loads(config.read_text(encoding='utf-8'))
    if 'schema_version' in document:
        from research_agent.bootstrap.layout import paths as app_paths
        effective = app_paths(config_file=config).effective_execution(resolve_credentials=True)
        if effective is None:
            raise ValueError('execution configuration is not configured in config.toml or execution.d/')
        document = {'execution': effective}
    return validate_job_config(document)


def verify_nodes(
    config,
    package,
    directory,
    target,
    nodes,
    timeout,
    *,
    node_env_var,
    schema_version="coragent-node-readiness/1",
    expected_executor=None,
    workers=4,
):
    """Verify explicitly named compute nodes for a target using isolated ephemeral configs."""
    from research_agent.jobs.config_contract import configuration_document, binding_digest

    config = Path(config)
    package = Path(package)
    directory = Path(directory)
    settings = settings_from_config(config)
    selected = settings['targets'].get(target)
    if not selected:
        raise ValueError(f'unknown execution target: {target}')
    if expected_executor and selected.get('executor') != expected_executor:
        raise ValueError(f'node acceptance requires executor={expected_executor}')
    if not isinstance(node_env_var, str) or not re.fullmatch(r'[A-Z][A-Z0-9_]*', node_env_var):
        raise ValueError('node_env_var must be a valid uppercase environment variable name')
    if (not isinstance(nodes, list) or not nodes
            or any(not isinstance(node, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', node) for node in nodes)
            or len(set(nodes)) != len(nodes)):
        raise ValueError('nodes must be a nonempty list of unique node names')
    if timeout <= 0:
        raise ValueError('timeout must be positive')
    # Never edit the active installation or mix acceptance with a research run.
    directory.mkdir(parents=True, mode=0o700, exist_ok=False)
    report = {'schema_version': schema_version, 'target': target,
              'configuration_sha256': binding_digest(settings), 'coverage': 'selected_nodes_only',
              'unselected_nodes': 'not_verified', 'nodes': {}}

    # Stage resolved credentials in an ephemeral private directory outside
    # the retained acceptance tree so even SIGKILL leaves no secrets in directory.
    with tempfile.TemporaryDirectory(prefix='coragent-node-cfg-') as ephemeral_root:
        os.chmod(ephemeral_root, 0o700)
        ephemeral = Path(ephemeral_root)

        def verify_one(node):
            node_dir = directory / node
            pinned = copy.deepcopy(selected)
            pinned['handler_environment'] = {**pinned.get('handler_environment', {}), node_env_var: node}
            candidate_settings = copy.deepcopy(settings)
            candidate_settings['targets'][target] = pinned
            document = configuration_document(candidate_settings)
            candidate = ephemeral / f'{node}.config.toml'
            _write_private(candidate, _toml_bytes(document))
            try:
                result = accept(candidate, package, node_dir / 'jobs', [target], timeout, expected_node=node)
            finally:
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
    _write_private(directory / 'report.json', (json.dumps(report, indent=2) + '\n').encode('utf-8'))
    return report


