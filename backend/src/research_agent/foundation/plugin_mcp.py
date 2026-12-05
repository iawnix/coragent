"""Validate portable MCP declarations without opening connections."""
import re

SCHEMA = 'https://agent-plugins.org/schemas/1.0.0/mcp.schema.json'


def validate_mcp(value):
    if not isinstance(value, dict) or value.get('$schema') != SCHEMA or set(value) != {'$schema', 'mcpServers'}:
        raise ValueError('invalid MCP configuration schema')
    servers = value['mcpServers']
    if not isinstance(servers, dict):
        raise ValueError('invalid MCP servers')
    for name, server in servers.items():
        if not re.fullmatch(r'[a-z][a-z0-9_]{0,23}', name) or not isinstance(server, dict):
            raise ValueError('invalid MCP server')
        kind = server.get('type')
        allowed = {'type', 'command', 'args', 'env', 'cwd'} if kind == 'stdio' else {'type', 'url', 'headers'}
        if kind not in {'stdio', 'streamable-http'} or set(server) - allowed:
            raise ValueError('unsupported MCP transport or field')
        field = 'command' if kind == 'stdio' else 'url'
        if not isinstance(server.get(field), str) or not server[field] or '\0' in server[field]:
            raise ValueError('missing MCP endpoint')
        if kind != 'stdio' and not server[field].startswith(('https://', 'http://')):
            raise ValueError('invalid MCP URL')
        args = server.get('args', [])
        if not isinstance(args, list) or any(not isinstance(x, str) or '\0' in x for x in args):
            raise ValueError('invalid MCP arguments')
        for field in ('env', 'headers'):
            mapping = server.get(field, {})
            if not isinstance(mapping, dict) or any(not isinstance(k, str) or not isinstance(v, str) for k, v in mapping.items()):
                raise ValueError('invalid MCP environment or headers')
        if {'PLUGIN_ROOT', 'PLUGIN_DATA'} & server.get('env', {}).keys():
            raise ValueError('MCP cannot override host paths')
        cwd = server.get('cwd')
        if cwd is not None and (not isinstance(cwd, str) or not re.match(r'^(\./|\$\{PLUGIN_(ROOT|DATA)\}(/|$))', cwd) or '..' in cwd.split('/')):
            raise ValueError('invalid MCP working directory')
    return servers
