"""Agent Plugins 1.0 manifest and CoRAgent host declarations.

The portable fields follow https://agent-plugins.org/schemas/1.0.0/plugin.schema.json.
Host-specific capabilities live exclusively under extensions.org.coragent.
"""
from __future__ import annotations

SCHEMA = 'https://agent-plugins.org/schemas/1.0.0/plugin.schema.json'
NAMESPACE = 'org.coragent'


def normalize_manifest(value):
    if not isinstance(value, dict) or value.get('$schema') != SCHEMA:
        raise ValueError('unsupported plugin schema')
    if set(value) - {'$schema', 'name', 'version', 'description', 'author', 'homepage',
                     'repository', 'license', 'keywords', 'extensions'}:
        raise ValueError('unsupported plugin manifest field')
    import re
    name = value.get('name')
    if not isinstance(name, str) or not re.fullmatch(r'(?!.*(?:--|\.\.))[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?', name) or len(name) > 64:
        raise ValueError('invalid plugin name')
    for key in ('version', 'description', 'homepage', 'repository', 'license'):
        if key in value and not isinstance(value[key], str):
            raise ValueError('invalid plugin ' + key)
    if 'keywords' in value and (not isinstance(value['keywords'], list) or any(not isinstance(x, str) for x in value['keywords'])):
        raise ValueError('invalid plugin keywords')
    author = value.get('author', {})
    if not isinstance(author, dict) or set(author) - {'name', 'email', 'url'} or any(not isinstance(x, str) for x in author.values()):
        raise ValueError('invalid plugin author')
    extensions = value.get('extensions', {})
    if not isinstance(extensions, dict) or any(not isinstance(x, dict) for x in extensions.values()):
        raise ValueError('invalid plugin extensions')
    host = extensions.get(NAMESPACE, {})
    if set(host) - {'api', 'display_name', 'skills', 'execution', 'environments', 'config_sections', 'material_extensions',
                    'tools', 'commands', 'providers', 'adapters', 'durable', 'requires', 'optional_requires', 'resources', 'mcp_policy', 'mcp_config'}:
        raise ValueError('unsupported CoRAgent capability declaration')
    if type(host.get('api', 1)) is not int or host.get('api', 1) != 1:
        raise ValueError('plugin requires an unsupported core API')
    return {'id': name, 'name': host.get('display_name', name), 'version': value.get('version', '0.0.0'),
            'description': value.get('description', ''), **{k: v for k, v in host.items() if k not in {'api', 'display_name'}}}


def portable_manifest(plugin_id, *, version='1.0.0', **capabilities):
    return {'$schema': SCHEMA, 'name': plugin_id, 'version': version,
            'extensions': {NAMESPACE: {'api': 1, **capabilities}}}
