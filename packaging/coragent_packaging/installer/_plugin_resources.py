"""Durable ownership of external resources, independent of provider identity."""
from __future__ import annotations
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import uuid

from research_agent.bootstrap.layout import paths as app_paths
from research_agent.configuration.configuration import atomic_write
from research_agent.foundation.plugins import discover_plugins, verify_plugin
from coragent_packaging.installer import _configuration

SCHEMA = 'coragent-managed-resources/1'


def owner(root, identity='default'):
    return 'coragent-' + hashlib.sha256((str(Path(root).resolve()) + '/' + identity).encode()).hexdigest()


def registry(root):
    path = app_paths(root).state / 'installation/resources.json'
    if path.is_symlink():
        raise ValueError('resource registry cannot be a symlink')
    value = json.loads(path.read_text()) if path.exists() else {'schema_version': SCHEMA, 'instances': {}}
    if value.get('schema_version') != SCHEMA or not isinstance(value.get('instances'), dict):
        raise ValueError('invalid managed resource registry')
    return value


def save(root, value):
    atomic_write(app_paths(root).state / 'installation/resources.json', json.dumps(value, indent=2) + '\n')


def provider(root, identity):
    if not isinstance(identity, str) or '.' not in identity:
        raise ValueError('resource provider must be a plugin capability reference')
    plugin_id, _, name = identity.rpartition('.')
    for plugin in discover_plugins(install_root=root, strict=False):
        if plugin['id'] == plugin_id and name in plugin['providers']:
            return plugin, name
    raise ValueError('resource provider is not enabled: ' + identity)


def pinned(root, row):
    plugin_id, _, name = row['provider'].rpartition('.')
    digest = row['plugin_digest']
    if not re.fullmatch(r'sha256:[0-9a-f]{64}', digest):
        raise ValueError('invalid pinned provider digest')
    from research_agent.foundation.plugins import PLUGIN_ID_PATTERN
    if not PLUGIN_ID_PATTERN.fullmatch(plugin_id):
        raise ValueError('invalid provider identity')
    plugin = verify_plugin(app_paths(root).plugins / '.versions' / plugin_id / digest[7:])
    if plugin['id'] != plugin_id or plugin['digest'] != digest or name not in plugin['providers']:
        raise ValueError('pinned provider identity mismatch')
    return plugin, name


_PROVIDER_ENV_KEYS = (
    'PATH', 'HOME', 'USER', 'LOGNAME', 'LANG', 'LC_ALL', 'LC_CTYPE', 'TMPDIR',
    'TERM', 'NO_COLOR', 'SSH_AUTH_SOCK', 'XDG_RUNTIME_DIR', 'XDG_CONFIG_HOME',
    'DBUS_SESSION_BUS_ADDRESS',
)


def _provider_environment(root, plugin, entry) -> dict[str, str]:
    from research_agent.foundation.plugins import resolve_plugin_env_additions

    install_root = Path(root).resolve()
    config_dir = install_root / 'generated' / 'plugins' / plugin['id']
    env = {key: os.environ[key] for key in _PROVIDER_ENV_KEYS if key in os.environ}
    env.update({
        'CORAGENT_INSTALL_ROOT': str(install_root),
        'CORAGENT_PLUGIN_ROOT': str(plugin['root']),
        'CORAGENT_PLUGIN_CONFIG_DIR': str(config_dir),
        'PYTHONDONTWRITEBYTECODE': '1',
        'PYTHONNOUSERSITE': '1',
    })
    env.update(resolve_plugin_env_additions(plugin, entry, plugin['id'], config_dir=config_dir))
    return env


def invoke(root, row, action, *, cancel=False, purge=False):
    from research_agent.foundation.plugins import expand_plugin_command

    plugin, name = pinned(root, row)
    entry = plugin['providers'][name]
    command = expand_plugin_command(entry['command'], plugin['root'], python_executable=sys.executable)
    request = {'schema_version': 'coragent-resource-request/1', 'action': action,
               'spec': row['spec'], 'previous': row.get('result'), 'cancel': cancel, 'purge': purge,
               'context': {'installation_root': str(Path(root).resolve()), 'resource_id': row['id'],
                           'operation_id': row['operation_id'], 'creation_operation_id': row.get('creation_operation_id'), 'owner': row['owner'],
                           'plugin_id': plugin['id'], 'plugin_digest': plugin['digest'], 'resource_root': str(plugin['root'])}}
    process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               text=True, start_new_session=True, env=_provider_environment(root, plugin, entry))
    try:
        stdout, stderr = process.communicate(json.dumps(request), timeout=entry.get('timeout_seconds', 180))
        if len(stdout) > 1024 * 1024:
            raise RuntimeError('resource provider output exceeded limit; inspect the owned instance before retrying')
        response = None
        if stdout.strip():
            try:
                response = json.loads(stdout)
            except ValueError:
                response = None
        if process.returncode or not isinstance(response, dict) or response.get('schema_version') != 'coragent-resource-response/1' or response.get('ok') is not True or not isinstance(response.get('result'), dict):
            detail = (response.get('error') if isinstance(response, dict) and isinstance(response.get('error'), str) else '') or (stderr or '').strip()
            detail = ' '.join(detail.split())[:240]
            suffix = f': {detail}' if detail else '; inspect the owned instance before retrying'
            raise RuntimeError('resource provider failed' + suffix)
        return response['result']
    finally:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait()


def operate(root, action, identity, *, provider_id=None, spec=None, cancel=False, purge=False):
    if action not in {'plan', 'apply', 'update', 'inspect', 'reconcile', 'destroy'}:
        raise ValueError('unsupported managed resource action')
    if not re.fullmatch(r'[a-z][a-z0-9_-]{0,63}', identity):
        raise ValueError('invalid managed resource id')
    state = registry(root)
    row = state['instances'].get(identity)
    if action in {'plan', 'apply'} and row is not None and row['state'] == 'removed':
        retained = bool(row.get('result', {}).get('state_retained'))
        if retained and provider_id is not None and provider_id != row['provider']:
            raise ValueError('removed resource still has retained state; purge it before changing providers')
        row = None
    if action in {'plan', 'apply'} and row is None:
        if not isinstance(spec, dict):
            raise ValueError('resource specification must be an object')
        plugin, name = provider(root, provider_id)
        row = {'id': identity, 'provider': provider_id, 'plugin_digest': plugin['digest'], 'spec': spec,
               'operation_id': uuid.uuid4().hex, 'state': 'planned',
               'owner': owner(root, identity)}
        plan = invoke(root, row, 'plan')
        if action == 'plan':
            return plan
    elif row is None:
        raise ValueError('unknown managed resource')
    elif action == 'update':
        if not isinstance(spec, dict):
            raise ValueError('resource specification must be an object')
        if provider_id is not None and provider_id != row['provider']:
            raise ValueError('resource identity belongs to a different provider; destroy and recreate to change providers')
        if row['state'] != 'ready':
            raise ValueError('only ready resources can be updated; reconcile or destroy first')
        plugin, _name = provider(root, row['provider'])
        if row['spec'] == spec and row['plugin_digest'] == plugin['digest']:
            return row['result']
        candidate = {**row, 'spec': spec, 'plugin_digest': plugin['digest'], 'operation_id': uuid.uuid4().hex}
        invoke(root, candidate, 'plan')
        row['previous_spec'] = row['spec']
        row['previous_plugin_digest'] = row['plugin_digest']
        row['spec'] = spec
        row['plugin_digest'] = plugin['digest']
    elif action in {'plan', 'apply'}:
        if row['provider'] != provider_id or row['spec'] != spec:
            raise ValueError('resource identity already belongs to a different specification')
        if row['state'] == 'ready':
            return row['result']
        raise ValueError('existing resource requires reconciliation or destruction')
    if action == 'inspect':
        return invoke(root, row, action)
    # Record intent before effects; a crash never loses the pinned cleanup path.
    row['operation_id'] = uuid.uuid4().hex
    if action == 'apply':
        row['creation_operation_id'] = row['operation_id']
    row['pending_action'] = action
    row['state'] = 'pending'
    state['instances'][identity] = row
    save(root, state)
    try:
        result = invoke(root, row, action, cancel=cancel, purge=purge)
    except BaseException:
        row['state'] = 'unknown'
        save(root, state)
        raise
    row['result'] = result
    row['state'] = 'removed' if result.get('removed') else 'ready' if result.get('ready') else 'unknown'
    row.pop('pending_action', None)
    row.pop('previous_spec', None)
    row.pop('previous_plugin_digest', None)
    save(root, state)
    return result


def retire(root, *, cancel=False, purge=False):
    results = []
    for identity, row in registry(root)['instances'].items():
        if row['state'] == 'removed' and (not purge or not row.get('result', {}).get('state_retained')):
            continue
        result = operate(root, 'destroy', identity, cancel=cancel, purge=purge)
        if not result.get('removed'):
            raise RuntimeError('resource retirement is incomplete: ' + identity)
        results.append({'id': identity, **result})
    return results


def main(argv=None):
    parser = argparse.ArgumentParser(prog='install.sh resource')
    parser.add_argument('action', choices=['list', 'plan', 'apply', 'update', 'inspect', 'reconcile', 'destroy'])
    parser.add_argument('id', nargs='?')
    parser.add_argument('--provider')
    parser.add_argument('--spec', type=Path)
    parser.add_argument('--install-root', default=os.environ.get('CORAGENT_INSTALL_ROOT'))
    parser.add_argument('--config')
    parser.add_argument('--cancel', action='store_true')
    parser.add_argument('--purge', action='store_true')
    parser.add_argument('--json', action='store_true')
    args = parser.parse_args(argv)
    root = app_paths(args.install_root, config_file=args.config).root
    with _configuration.locked_publication(root):
        result = registry(root) if args.action == 'list' else operate(root, args.action, args.id or '',
            provider_id=args.provider, spec=json.loads(args.spec.read_text()) if args.spec else None,
            cancel=args.cancel, purge=args.purge)
    print(json.dumps(result, indent=2))
    return 0
