"""Single plugin resolver consumed by Python and the Node Durable host."""
from __future__ import annotations
import hashlib
import json
from pathlib import Path
import sys
import os
import tomllib

from research_agent.foundation.plugins import discover_plugins, verify_plugin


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
        tool = next(t for t in plugin['tools'] if t['name'] == request['tool'])
        result = {}
        for reference in tool.get('config_environment', []):
            section, field = reference.split('.')
            path = Path(request['config_dir']) / plugin['config_sections'][section]['generated_filename']
            if not path.exists():
                continue
            if path.is_symlink() or path.stat().st_mode & 0o077:
                raise ValueError('plugin configuration must be a private regular file')
            variable = tomllib.loads(path.read_text()).get(field)
            from research_agent.foundation.plugins import IDENTIFIER_PATTERN
            if variable is not None:
                if not isinstance(variable, str) or not IDENTIFIER_PATTERN.fullmatch(variable) or len(variable) > 128:
                    raise ValueError('invalid configured credential environment variable')
                if variable in os.environ:
                    result[variable] = os.environ[variable]
    elif request.get('action') == 'mcp_configuration':
        plugin = verify_plugin(request['root'])
        section = plugin['mcp_config'].get(request['server'])
        result = {}
        if section and request.get('config_dir'):
            path = Path(request['config_dir']) / plugin['config_sections'][section]['generated_filename']
            if path.exists():
                if path.is_symlink() or not path.is_file() or path.stat().st_mode & 0o077:
                    raise ValueError('MCP configuration must be a private regular file')
                result = tomllib.loads(path.read_text())
                if set(result) - {'headers'} or not isinstance(result.get('headers', {}), dict) or any(not isinstance(v, str) for v in result.get('headers', {}).values()):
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
