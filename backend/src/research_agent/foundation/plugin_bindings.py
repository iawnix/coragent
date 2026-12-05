"""Resolve generic capability references and retain their immutable identity."""
import sys
from research_agent.foundation.plugins import discover_plugins, verify_plugin


def bind_adapter(config):
    identity = config.get('adapter')
    if not identity:
        return config
    plugin_id, _, name = identity.rpartition('.')
    pin = config.get('adapter_pin')
    if pin:
        plugin = verify_plugin(pin['root'])
        if plugin['id'] != plugin_id or plugin['digest'] != pin['digest']:
            raise ValueError('recorded adapter revision changed')
    else:
        plugin = next((p for p in discover_plugins(strict=False) if p['id'] == plugin_id), None)
        if plugin is None:
            raise ValueError('adapter plugin is not enabled: ' + plugin_id)
    if name not in plugin['adapters']:
        raise ValueError('adapter capability is missing')
    result = {**config, 'adapter_pin': {'root': str(plugin['root']), 'digest': plugin['digest']}}
    if config['transport'] == 'local':
        result['handler'] = [sys.executable if arg == '{python}' else str(plugin['root'] / arg[9:]) if arg.startswith('{plugin}/') else arg
                             for arg in plugin['adapters'][name]['command']]
    elif not config.get('handler') or config['handler'] == ['plugin-adapter']:
        raise ValueError('remote adapter needs an explicit handler on the submission host')
    return result


def require_enabled_adapter(config):
    if not config.get('adapter'):
        return
    plugin_id = config['adapter'].rpartition('.')[0]
    if not any(p['id'] == plugin_id and p['digest'] == config['adapter_pin']['digest'] for p in discover_plugins(strict=False, use_session=False)):
        raise ValueError('adapter revision is no longer enabled for new submissions')
