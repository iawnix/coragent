"""A session keeps its original capability selection across Worker restarts."""
import json
import shutil

import pytest

from research_agent.foundation.plugin_sessions import bind_session, restore_plugins
from research_agent.foundation.plugins import discover_plugins
from research_agent.foundation.plugin_bindings import bind_adapter, require_enabled_adapter
from coragent_packaging.installer import _plugins
from tests.unit.test_plugin_lifecycle import inventory, plugin


def session(tmp_path, name='session'):
    directory = tmp_path / name
    directory.mkdir()
    return directory


def test_binding_keeps_revision_after_update_disable_remove(tmp_path, monkeypatch):
    root = tmp_path / 'install'
    monkeypatch.setenv('CORAGENT_INSTALL_ROOT', str(root))
    monkeypatch.delenv('CORAGENT_PLUGIN_DIRS', raising=False)
    source = plugin(tmp_path)
    _plugins.install_plugin(root, str(source))
    directory = session(tmp_path)
    original, record, path = bind_session(directory, 'session', 'workspace')
    (directory / 'session.sqlite').touch()
    (source / 'revision.txt').write_text('updated')
    inventory(source)
    _plugins.install_plugin(root, str(source))
    current = discover_plugins()
    assert current[0]['digest'] != original[0]['digest']
    assert bind_session(directory, 'session', 'workspace')[1] == record
    monkeypatch.setenv('CORAGENT_SESSION_PLUGIN_LOCK', str(path))
    assert discover_plugins()[0]['digest'] == original[0]['digest']
    assert discover_plugins(install_root=root)[0]['digest'] == current[0]['digest']
    assert bind_session(session(tmp_path, 'new'), 'new', 'workspace')[0][0]['digest'] == current[0]['digest']
    for action in ('disable', 'remove'):
        _plugins.main([action, 'alpha', '--install-root', str(root)])
        assert restore_plugins(path)[0][0]['digest'] == original[0]['digest']
        assert bind_session(session(tmp_path, action), action, 'workspace')[0] == []


def test_empty_selection_does_not_gain_plugins(tmp_path):
    root = tmp_path / 'install'
    directory = session(tmp_path)
    _, record, path = bind_session(directory, 'session', 'workspace', install_root=root)
    _plugins.install_plugin(root, str(plugin(tmp_path)))
    assert restore_plugins(path)[0] == []
    assert bind_session(directory, 'session', 'workspace', install_root=root)[1] == record


def test_concurrent_binding_has_one_durable_selection(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    directory = session(tmp_path)
    with ThreadPoolExecutor(max_workers=4) as executor:
        records = list(executor.map(lambda _: bind_session(directory, 'session', 'workspace', plugin_dirs=[])[1], range(8)))
    assert all(value == records[0] for value in records)
    assert not list(directory.glob('.extensions-*'))


@pytest.mark.parametrize('damage', ['missing', 'changed', 'rehashed'])
def test_missing_or_changed_revision_never_rebinds(tmp_path, damage):
    source = plugin(tmp_path)
    _, _, path = bind_session(session(tmp_path), 'session', 'workspace', plugin_dirs=[source])
    if damage == 'missing':
        shutil.rmtree(source)
    else:
        (source / 'validate.py').write_text('changed')
        if damage == 'rehashed':
            inventory(source)
    with pytest.raises(ValueError):
        restore_plugins(path)


@pytest.mark.parametrize('damage', ['permissions', 'symlink', 'identity', 'digest', 'json'])
def test_binding_rejects_corruption_or_other_session(tmp_path, damage):
    directory = session(tmp_path)
    _, _, path = bind_session(directory, 'session', 'workspace', plugin_dirs=[])
    if damage == 'permissions':
        path.chmod(0o644)
    elif damage == 'symlink':
        target = path.with_suffix('.original')
        path.rename(target)
        path.symlink_to(target)
    elif damage == 'digest':
        value = json.loads(path.read_text())
        value['workspace_id'] = 'other'
        path.write_text(json.dumps(value))
    elif damage == 'json':
        path.write_text('{')
    with pytest.raises(ValueError):
        bind_session(directory, 'other' if damage == 'identity' else 'session', 'workspace', plugin_dirs=[])


def test_existing_database_without_binding_fails_closed(tmp_path):
    directory = session(tmp_path)
    (directory / 'session.sqlite').touch()
    with pytest.raises(ValueError, match='no plugin binding'):
        bind_session(directory, 'session', 'workspace', plugin_dirs=[])
    assert not (directory / 'extensions.json').exists()


def test_session_pin_does_not_authorize_new_jobs_after_disable(tmp_path, monkeypatch):
    source = plugin(tmp_path)
    manifest = json.loads((source / 'plugin.json').read_text())
    manifest['extensions']['org.coragent']['adapters'] = {'queue': {'command': ['{python}', '{plugin}/validate.py']}}
    (source / 'plugin.json').write_text(json.dumps(manifest))
    inventory(source)
    root = tmp_path / 'install'
    monkeypatch.setenv('CORAGENT_INSTALL_ROOT', str(root))
    monkeypatch.delenv('CORAGENT_PLUGIN_DIRS', raising=False)
    _plugins.install_plugin(root, str(source))
    _, _, path = bind_session(session(tmp_path), 'session', 'workspace')
    monkeypatch.setenv('CORAGENT_SESSION_PLUGIN_LOCK', str(path))
    adapter = bind_adapter({'adapter': 'alpha.queue', 'transport': 'local'})
    _plugins.set_enabled(root, 'alpha', False)
    assert bind_adapter(adapter) == adapter
    with pytest.raises(ValueError, match='no longer enabled'):
        require_enabled_adapter(adapter)
