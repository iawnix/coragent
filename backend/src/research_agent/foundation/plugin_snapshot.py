"""Single plugin resolver consumed by Python and the Node Durable host."""
from __future__ import annotations
import hashlib
import json
from pathlib import Path
import sys
import os
import tomllib

from research_agent.foundation.path_safety import path_has_symlink
from research_agent.foundation.plugin_mcp import HEADER_KEY_PATTERN
from research_agent.foundation.plugins import discover_plugins, verify_plugin
import re

_CONFIG_ENV_VAR_PATTERN = re.compile(r'^[A-Za-z_][A-Za-z0-9_]{0,63}$')
_FORBIDDEN_CONFIG_ENV_EXACT = frozenset({
    'PATH', 'HOME', 'USER', 'LOGNAME', 'SHELL', 'PLUGIN_ROOT', 'PLUGIN_DATA',
    'CORAGENT_CONFIG', 'CORAGENT_CREDENTIALS_FILE', 'CORAGENT_INSTALL_ROOT',
    'CORAGENT_PACKAGE_ROOT', 'CORAGENT_SESSION_PLUGIN_LOCK',
})
_FORBIDDEN_CONFIG_ENV_PREFIXES = ('LD_', 'DYLD_', 'PYTHON', 'NODE_', 'PI_', 'CORAGENT_PLUGIN_', 'CORAGENT_INTERNAL_')


def _is_restricted_config_env(name: str) -> bool:
    upper = name.upper()
    return upper in _FORBIDDEN_CONFIG_ENV_EXACT or upper.startswith(_FORBIDDEN_CONFIG_ENV_PREFIXES)


def describe(plugin):
    return {**plugin, 'skillRoots': plugin['skills'],
            'resourceFiles': [plugin['root'] / name for name in plugin['resources']]}


def resolve_snapshot(**options):
    diagnostics = []
    plugins = discover_plugins(**options, diagnostics=diagnostics)
    payload = {'schema_version': 'coragent-capabilities/1',
               'plugins': [describe(p) for p in plugins], 'diagnostics': diagnostics}
    encoded = json.dumps(payload, default=str, sort_keys=True, separators=(',', ':'))
    return json.loads(encoded) | {'digest': 'sha256:' + hashlib.sha256(encoded.encode()).hexdigest()}


def main():
    request = json.load(sys.stdin)
    if request.get('action') == 'verify':
        result = describe(verify_plugin(request['root']))
    elif request.get('action') == 'bind_session':
        from research_agent.foundation.plugin_sessions import bind_session
        plugins, binding, path = bind_session(request['directory'], request['session_id'], request['workspace_id'], **request.get('options', {}))
        result = {'schema_version': 'coragent-capabilities/1', 'plugins': [describe(p) for p in plugins],
                  'diagnostics': binding['diagnostics'], 'digest': binding['digest'], 'binding_path': str(path)}
    elif request.get('action') == 'environment':
        plugin = verify_plugin(request['root'])
        if request.get('expected_digest') and plugin['digest'] != request['expected_digest']:
            raise ValueError('plugin revision changed')
        tool = next(t for t in plugin['tools'] if t['name'] == request['tool'])
        result = {}
        for reference in tool.get('config_environment', []):
            section, field = reference.split('.')
            path = Path(request['config_dir']) / plugin['config_sections'][section]['generated_filename']
            if not path.exists() and not path.is_symlink():
                continue
            if path_has_symlink(path) or not path.is_file() or path.stat().st_mode & 0o077:
                raise ValueError('plugin configuration must be a private regular file')
            variable = tomllib.loads(path.read_text()).get(field)
            if variable is not None:
                if not isinstance(variable, str) or not _CONFIG_ENV_VAR_PATTERN.fullmatch(variable) or _is_restricted_config_env(variable):
                    raise ValueError('invalid configured credential environment variable')
                if variable in os.environ:
                    result[variable] = os.environ[variable]
    elif request.get('action') == 'mcp_configuration':
        plugin = verify_plugin(request['root'])
        if request.get('expected_digest') and plugin['digest'] != request['expected_digest']:
            raise ValueError('plugin revision changed')
        section = plugin['mcp_config'].get(request['server'])
        result = {}
        if section and request.get('config_dir'):
            path = Path(request['config_dir']) / plugin['config_sections'][section]['generated_filename']
            if path.exists() or path.is_symlink():
                if path_has_symlink(path) or not path.is_file() or path.stat().st_mode & 0o077:
                    raise ValueError('MCP configuration must be a private regular file')
                result = tomllib.loads(path.read_text())
                headers = result.get('headers', {})
                if set(result) - {'headers'} or not isinstance(headers, dict) or any(
                    not isinstance(k, str) or not isinstance(v, str)
                    or not HEADER_KEY_PATTERN.fullmatch(k) or any(ch in v for ch in ('\0', '\r', '\n'))
                    for k, v in headers.items()
                ):
                    raise ValueError('invalid MCP configuration')
    elif request.get('action') == 'resolve':
        result = resolve_snapshot(**request.get('options', {}))
    else:
        raise ValueError('unsupported plugin resolver action')
    print(json.dumps(result, default=str))


if __name__ == '__main__':
    try:
        main()
    except (ValueError, OSError, KeyError, StopIteration) as error:
        print(json.dumps({'error': str(error)}))
        raise SystemExit(2)
