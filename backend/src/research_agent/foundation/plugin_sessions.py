"""Immutable session selection. Credentials and live connections never enter this record."""
from __future__ import annotations
import fcntl
import hashlib
import json
import os
from pathlib import Path
import tempfile

from research_agent.foundation.path_safety import path_has_symlink

SCHEMA = 'coragent-session-plugins/1'
ENVIRONMENT = 'CORAGENT_SESSION_PLUGIN_LOCK'


def _digest(value):
    return 'sha256:' + hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def read_binding(path):
    path = Path(path)
    if path_has_symlink(path) or not path.is_file() or path.stat().st_mode & 0o077:
        raise ValueError('session plugin binding must be a private regular file')
    value = json.loads(path.read_text())
    if not isinstance(value, dict) or set(value) != {'schema_version', 'session_id', 'workspace_id', 'plugins', 'diagnostics', 'digest'}:
        raise ValueError('invalid session plugin binding')
    if value['schema_version'] != SCHEMA or not all(isinstance(value[k], str) and value[k] for k in ('session_id', 'workspace_id')):
        raise ValueError('unsupported session plugin binding')
    if value['digest'] != _digest({k: v for k, v in value.items() if k != 'digest'}):
        raise ValueError('session plugin binding digest mismatch')
    if not isinstance(value['plugins'], list) or not isinstance(value['diagnostics'], list):
        raise ValueError('invalid session plugin selection')
    for row in value['diagnostics']:
        if (not isinstance(row, dict) or set(row) != {'id', 'state', 'error'}
                or row['state'] != 'unavailable'
                or any(not isinstance(v, str) or not v for v in row.values())):
            raise ValueError('invalid session plugin diagnostic')
    for row in value['plugins']:
        if not isinstance(row, dict) or set(row) != {'id', 'version', 'digest', 'root'} or any(not isinstance(v, str) or not v for v in row.values()):
            raise ValueError('invalid pinned plugin revision')
        if not Path(row['root']).is_absolute():
            raise ValueError('pinned plugin root must be absolute')
    return value


def restore_plugins(path):
    from research_agent.foundation.plugins import discover_plugins
    value = read_binding(path)
    plugins = discover_plugins(plugin_dirs=[p['root'] for p in value['plugins']], strict=True, use_session=False)
    actual = [{key: str(plugin[key]) for key in ('id', 'version', 'digest', 'root')} for plugin in plugins]
    if actual != value['plugins']:
        raise ValueError('session plugin revision is missing or changed; restore the recorded revision')
    return plugins, value


def bind_session(directory, session_id, workspace_id, **options):
    from research_agent.foundation.plugins import discover_plugins
    directory = Path(directory)
    if path_has_symlink(directory) or not directory.is_dir():
        raise ValueError('session directory must be a physical directory')
    path = directory / 'extensions.json'
    guard = directory / '.extensions.lock'
    if guard.is_symlink():
        raise ValueError('session plugin lock cannot be a symlink')
    guard_fd = os.open(guard, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    os.fchmod(guard_fd, 0o600)
    with os.fdopen(guard_fd, 'a+') as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        if not path.exists() and not path.is_symlink():
            if os.path.lexists(directory / 'session.sqlite'):
                raise ValueError('existing session has no plugin binding; restore its binding or start a new session')
            diagnostics = []
            plugins = discover_plugins(**options, strict=False, diagnostics=diagnostics, use_session=False)
            value = {'schema_version': SCHEMA, 'session_id': session_id, 'workspace_id': workspace_id,
                     'plugins': [{k: str(p[k]) for k in ('id', 'version', 'digest', 'root')} for p in plugins],
                     'diagnostics': [{
                         'id': str(row.get('id') or 'unknown'),
                         'state': 'unavailable',
                         'error': str(row.get('error') or 'Unavailable at session creation')[:240],
                     } for row in diagnostics]}
            value['digest'] = _digest(value)
            descriptor, name = tempfile.mkstemp(prefix='.extensions-', dir=directory)
            try:
                with os.fdopen(descriptor, 'w') as pending:
                    json.dump(value, pending, sort_keys=True)
                    pending.flush()
                    os.fsync(pending.fileno())
                os.link(name, path)
                fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
            finally:
                Path(name).unlink(missing_ok=True)
        plugins, value = restore_plugins(path)
        if value['session_id'] != session_id or value['workspace_id'] != workspace_id:
            raise ValueError('session plugin binding belongs to another session')
        return plugins, value, path
