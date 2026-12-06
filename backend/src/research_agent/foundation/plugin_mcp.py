"""Validate portable MCP declarations without opening connections."""
import re
from urllib.parse import urlparse

SCHEMA = 'https://agent-plugins.org/schemas/1.0.0/mcp.schema.json'
RESERVED_SERVER_NAMES = frozenset({'process', 'tool', 'extension'})
ENV_KEY_PATTERN = re.compile(r'^[A-Z][A-Z0-9_]{0,127}$')
HEADER_KEY_PATTERN = re.compile(r'^[A-Za-z0-9!#$%&\'*+.^_`|~-]{1,128}$')
FORBIDDEN_MCP_ENV = frozenset({
    'PATH', 'PLUGIN_ROOT', 'PLUGIN_DATA', 'PYTHONSTARTUP', 'PYTHONPATH', 'PYTHONHOME',
    'PYTHONDONTWRITEBYTECODE', 'PYTHONNOUSERSITE', 'NODE_OPTIONS', 'LD_PRELOAD',
    'LD_LIBRARY_PATH', 'DYLD_INSERT_LIBRARIES', 'DYLD_LIBRARY_PATH',
})


def _is_loopback(hostname: str | None) -> bool:
    if not hostname:
        return False
    normalized = hostname.strip('[]').lower()
    return normalized in {'127.0.0.1', '::1', 'localhost'}


def _has_control_chars(value: str) -> bool:
    return any(ch in value for ch in ('\0', '\r', '\n'))


def validate_mcp(value):
    if not isinstance(value, dict) or value.get('$schema') != SCHEMA or set(value) != {'$schema', 'mcpServers'}:
        raise ValueError('invalid MCP configuration schema')
    servers = value['mcpServers']
    if not isinstance(servers, dict):
        raise ValueError('invalid MCP servers')
    for name, server in servers.items():
        if not re.fullmatch(r'[a-z][a-z0-9_]{0,23}', name) or name in RESERVED_SERVER_NAMES or not isinstance(server, dict):
            raise ValueError('invalid MCP server')
        kind = server.get('type')
        allowed = {'type', 'command', 'args', 'env', 'cwd'} if kind == 'stdio' else {'type', 'url', 'headers'}
        if kind not in {'stdio', 'streamable-http'} or set(server) - allowed:
            raise ValueError('unsupported MCP transport or field')
        field = 'command' if kind == 'stdio' else 'url'
        endpoint = server.get(field)
        if not isinstance(endpoint, str) or not endpoint or _has_control_chars(endpoint):
            raise ValueError('missing MCP endpoint')
        if kind == 'stdio':
            if (endpoint.startswith('./') or endpoint.startswith('${PLUGIN_ROOT}/')) and ('..' in endpoint.split('/') or '\\' in endpoint):
                raise ValueError('invalid MCP command path')
        else:
            parsed = urlparse(endpoint)
            if parsed.scheme not in {'https', 'http'} or not parsed.hostname:
                raise ValueError('invalid MCP URL')
            if parsed.scheme == 'http' and not _is_loopback(parsed.hostname):
                raise ValueError('MCP streamable-http requires HTTPS except on loopback')
        args = server.get('args', [])
        if not isinstance(args, list) or any(not isinstance(x, str) or '\0' in x for x in args):
            raise ValueError('invalid MCP arguments')
        env_map = server.get('env', {})
        if not isinstance(env_map, dict) or any(
            not isinstance(k, str) or not isinstance(v, str) or not ENV_KEY_PATTERN.fullmatch(k) or '\0' in v
            for k, v in env_map.items()
        ):
            raise ValueError('invalid MCP environment or headers')
        for key in env_map:
            if key in FORBIDDEN_MCP_ENV or key.startswith(('CORAGENT_', 'PI_', 'LD_', 'DYLD_')):
                raise ValueError('MCP cannot override restricted environment variable')
        headers = server.get('headers', {})
        if not isinstance(headers, dict) or any(
            not isinstance(k, str) or not isinstance(v, str)
            or not HEADER_KEY_PATTERN.fullmatch(k) or _has_control_chars(v)
            for k, v in headers.items()
        ):
            raise ValueError('invalid MCP environment or headers')
        cwd = server.get('cwd')
        if cwd is not None and (
            not isinstance(cwd, str) or _has_control_chars(cwd) or '\\' in cwd
            or not re.match(r'^(\./|\$\{PLUGIN_(ROOT|DATA)\}(/|$))', cwd) or '..' in cwd.split('/')
        ):
            raise ValueError('invalid MCP working directory')
    return servers
