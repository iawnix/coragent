"""Single plugin resolver consumed by Python and the Node Durable host."""
from __future__ import annotations
import hashlib
import json
from pathlib import Path
import sys
import os
import tomllib

from research_agent.foundation.path_safety import lexical_path, path_has_symlink
from research_agent.foundation.plugin_mcp import HEADER_KEY_PATTERN
from research_agent.foundation.plugins import discover_plugins, verify_plugin as _verify_plugin
import re
import copy
import time
import stat

_CONFIG_ENV_VAR_PATTERN = re.compile(r'^[A-Za-z_][A-Za-z0-9_]{0,63}$')
_FORBIDDEN_CONFIG_ENV_EXACT = frozenset({
    'PATH', 'HOME', 'USER', 'LOGNAME', 'SHELL', 'SSH_AUTH_SOCK', 'SSH_AGENT_PID',
    'PLUGIN_ROOT', 'PLUGIN_DATA', 'OPENAI_API_KEY', 'ANTHROPIC_API_KEY',
    'GEMINI_API_KEY', 'GOOGLE_API_KEY', 'AZURE_OPENAI_API_KEY',
    'AWS_SECRET_ACCESS_KEY', 'AWS_SESSION_TOKEN', 'GH_TOKEN', 'GITHUB_TOKEN',
    'CORAGENT_CONFIG', 'CORAGENT_CREDENTIALS_FILE', 'CORAGENT_INSTALL_ROOT',
    'CORAGENT_PACKAGE_ROOT', 'CORAGENT_SESSION_PLUGIN_LOCK',
})
_FORBIDDEN_CONFIG_ENV_PREFIXES = (
    'LD_', 'DYLD_', 'PYTHON', 'NODE_', 'PI_', 'SSH_', 'AWS_', 'OPENAI_',
    'ANTHROPIC_', 'GEMINI_', 'GITHUB_', 'GH_',
    'CORAGENT_PLUGIN_', 'CORAGENT_INTERNAL_', 'CORAGENT_INPUT_PRODUCER_', 'CORAGENT_WEB_',
)


def _is_restricted_config_env(name: str) -> bool:
    upper = name.upper()
    return upper in _FORBIDDEN_CONFIG_ENV_EXACT or upper.startswith(_FORBIDDEN_CONFIG_ENV_PREFIXES)


# Cache only selected immutable installation revisions, never development trees.
_VERIFIED = {}
_MAX_VERIFIED_ENTRIES = 128
_MAX_SERVE_LINE_BYTES = 16 * 1024 * 1024


def _raise_walk_error(error):
    raise error


def _tree_fingerprint(root):
    if path_has_symlink(root):
        raise ValueError('plugin root contains a symlink')
    root_info = root.lstat()
    if stat.S_ISLNK(root_info.st_mode) or not stat.S_ISDIR(root_info.st_mode):
        raise ValueError('plugin root must be a physical directory')
    rows = [(str(root), root_info.st_dev, root_info.st_ino, root_info.st_mode, root_info.st_size,
             root_info.st_mtime_ns, root_info.st_ctime_ns)]
    max_stat_ns = max(root_info.st_mtime_ns, root_info.st_ctime_ns)
    for directory, dirs, names in os.walk(root, followlinks=False, onerror=_raise_walk_error):
        current = Path(directory)
        kept_dirs = []
        for name in sorted(dirs):
            child = current / name
            info = child.lstat()
            if stat.S_ISLNK(info.st_mode):
                raise ValueError('plugin resource cannot be a symlink')
            if name == '__pycache__':
                continue
            kept_dirs.append(name)
            rows.append((str(child), info.st_dev, info.st_ino, info.st_mode, info.st_size,
                         info.st_mtime_ns, info.st_ctime_ns))
            max_stat_ns = max(max_stat_ns, info.st_mtime_ns, info.st_ctime_ns)
        dirs[:] = kept_dirs
        for name in sorted(names):
            child = current / name
            info = child.lstat()
            if stat.S_ISLNK(info.st_mode):
                raise ValueError('plugin resource cannot be a symlink')
            if name.endswith(('.pyc', '.pyo')):
                continue
            rows.append((str(child), info.st_dev, info.st_ino, info.st_mode, info.st_size,
                         info.st_mtime_ns, info.st_ctime_ns))
            max_stat_ns = max(max_stat_ns, info.st_mtime_ns, info.st_ctime_ns)
    return tuple(rows), max_stat_ns


def _verify_ttl_seconds():
    raw = os.environ.get('CORAGENT_PLUGIN_VERIFY_TTL_MS', '60000')
    if not re.fullmatch(r'(?:0|[1-9]\d*)', raw):
        raise ValueError('invalid CORAGENT_PLUGIN_VERIFY_TTL_MS')
    ttl_ms = int(raw)
    if not 0 <= ttl_ms <= 2_147_483_647:
        raise ValueError('invalid CORAGENT_PLUGIN_VERIFY_TTL_MS')
    return ttl_ms / 1000.0


def verify_plugin(root):
    root = lexical_path(root)
    immutable = root.parent.parent.name == '.versions' and re.fullmatch(r'[a-f0-9]{64}', root.name)
    if not immutable:
        return _verify_plugin(root)
    fingerprint, max_stat_ns = _tree_fingerprint(root)
    ttl = _verify_ttl_seconds()
    key = str(root)
    previous = _VERIFIED.get(key)
    if (previous and previous[0] == fingerprint
            and time.monotonic() - previous[1] < ttl
            and max_stat_ns <= previous[2]):
        return copy.deepcopy(previous[3])
    _VERIFIED.pop(key, None)
    verified = _verify_plugin(root)
    post_fingerprint, post_max_stat_ns = _tree_fingerprint(root)
    if (verified['id'] != root.parent.name or verified['digest'] != 'sha256:' + root.name
            or post_fingerprint != fingerprint):
        raise ValueError('immutable plugin revision changed during verification')
    if len(_VERIFIED) >= _MAX_VERIFIED_ENTRIES:
        _VERIFIED.pop(next(iter(_VERIFIED)))
    _VERIFIED[key] = (fingerprint, time.monotonic(), time.time_ns(), copy.deepcopy(verified))
    return verified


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


def resolve_request(request):
    if request.get('action') == 'verify':
        result = describe(verify_plugin(request['root']))
    elif request.get('action') == 'bind_session':
        from research_agent.foundation.plugin_sessions import bind_session
        plugins, binding, path = bind_session(request['directory'], request['session_id'], request['workspace_id'], **request.get('options', {}))
        result = {'schema_version': 'coragent-capabilities/1', 'plugins': [describe(p) for p in plugins],
                  'diagnostics': binding['diagnostics'], 'digest': binding['digest'], 'binding_path': str(path)}
    elif request.get('action') == 'environment':
        plugin = verify_plugin(request['root'])
        expected_digest = request.get('expected_digest')
        if not isinstance(expected_digest, str) or not expected_digest or plugin['digest'] != expected_digest:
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
        expected_digest = request.get('expected_digest')
        if not isinstance(expected_digest, str) or not expected_digest or plugin['digest'] != expected_digest:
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
    return result


def main():
    if '--serve' not in sys.argv:
        print(json.dumps(resolve_request(json.load(sys.stdin)), default=str))
        return
    protocol_out = sys.stdout
    sys.stdout = sys.stderr
    base_env = dict(os.environ)
    base_env['PYTHONNOUSERSITE'] = '1'
    while True:
        line = sys.stdin.readline(_MAX_SERVE_LINE_BYTES + 1)
        if not line:
            break
        if len(line.encode('utf-8')) > _MAX_SERVE_LINE_BYTES:
            protocol_out.write(json.dumps({'id': None, 'error': 'plugin resolver request exceeds transport limit'}) + '\n')
            protocol_out.flush()
            break
        if not line.strip():
            continue
        identifier = None
        try:
            request = json.loads(line)
            if not isinstance(request, dict) or '_id' not in request:
                raise ValueError('invalid plugin resolver request')
            identifier = request.pop('_id')
            environment = request.pop('_environment', None)
            if environment is not None:
                if not isinstance(environment, dict) or any(
                    not isinstance(k, str) or not isinstance(v, str) for k, v in environment.items()
                ):
                    raise ValueError('invalid plugin resolver environment')
                merged = dict(environment)
                merged['PYTHONNOUSERSITE'] = '1'
                os.environ.clear()
                os.environ.update(merged)
            result = {'id': identifier, 'result': resolve_request(request)}
        except Exception as error:
            result = {'id': identifier, 'error': str(error) or error.__class__.__name__}
        finally:
            os.environ.clear()
            os.environ.update(base_env)
        protocol_out.write(json.dumps(result, default=str) + '\n')
        protocol_out.flush()


if __name__ == '__main__':
    try:
        main()
    except (ValueError, OSError, KeyError, StopIteration) as error:
        print(json.dumps({'error': str(error)}))
        raise SystemExit(2)
