"""Owned queue lifecycle with deterministic service management; no SSH or user units."""
import copy
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.support.qrun_module import qrun
from coragent_packaging.installer import _plugin_resources as installer
from tests.unit.test_qrun import Runtime, request

REPO = Path(__file__).resolve().parents[2]


@pytest.fixture
def managed(tmp_path, monkeypatch):
    monkeypatch.setenv('XDG_CONFIG_HOME', str(tmp_path / 'config'))
    root = tmp_path / 'pool'
    runtime = Runtime(root)
    state = {'active': False, 'enabled': False, 'calls': []}
    class FixtureSystemd:
        def __new__(cls, _root):
            return runtime
    monkeypatch.setattr(qrun, 'Systemd', FixtureSystemd)
    monkeypatch.setattr(qrun, 'check_service_manager', lambda _root, *_args, **_kwargs: None)

    def command(_root, *argv):
        state['calls'].append(argv)
        if argv[0] == 'show':
            return ('ActiveState=' + ('active' if state['active'] else 'inactive') +
                    '\nUnitFileState=' + ('enabled' if state['enabled'] else 'disabled'))
        if argv[0] in {'start', 'stop'}:
            state['active'] = argv[0] == 'start'
        if argv[0] in {'enable', 'disable'}:
            state['enabled'] = argv[0] == 'enable'
        return ''

    def activate(root, record):
        command(root, 'enable', record['unit'])
        command(root, 'start', record['unit'])

    monkeypatch.setattr(qrun, 'service_command', command)
    monkeypatch.setattr(qrun, 'activate', activate)
    value = {'owner': installer.owner(tmp_path / 'app'), 'operation': 'install', 'start': True, 'runtime': 'systemd',
             'cpus': 2, 'memory_mb': 1024, 'work_roots': [str(tmp_path / 'work')]}
    return root, value, runtime, state


def perform(managed, operation, **values):
    root, request, _, _ = managed
    return qrun.maintain(root, {**request, 'operation': operation, **values})


def test_install_upgrade_uses_stable_handler_and_preserves_history(managed):
    root, value, runtime, state = managed
    first = perform(managed, 'install')
    perform(managed, 'commit')
    queue = qrun.Queue(root)
    work = Path(value['work_roots'][0])
    req = request(work, cpus=1, memory=128)
    queue.handle(req)
    queue.handle({**req, 'action': 'cancel'})
    queue.close()
    second = perform(managed, 'install', cpus=4)
    assert first['handler'] == second['handler']
    assert json.loads((root / 'config.json').read_text())['cpus'] == 4
    queue = qrun.Queue(root)
    try:
        assert queue.rows()[0]['state'] == 'cancelled'
    finally:
        queue.close()
    assert state['active'] and state['enabled']
    perform(managed, 'commit')
    assert not (root / 'maintenance-snapshot.json').exists()


def test_upgrade_preserves_live_budget_unless_explicitly_overridden(managed):
    root, _, _, _ = managed
    perform(managed, 'install')
    perform(managed, 'commit')
    queue = qrun.Queue(root)
    try:
        queue.handle({'schema_version': qrun.PROTOCOL, 'action': 'configure', 'cpus': 3, 'memory_mb': 2048})
    finally:
        queue.close()
    result = perform(managed, 'install', capacity_overrides=[])
    assert result['capacity'] == {'cpus': 3, 'memory_mb': 2048}
    perform(managed, 'commit')
    result = perform(managed, 'install', cpus=4, capacity_overrides=['cpus'])
    assert result['capacity'] == {'cpus': 4, 'memory_mb': 2048}
    perform(managed, 'commit')


@pytest.mark.parametrize('operation', ['install', 'remove'])
def test_unfinished_jobs_block_upgrade_and_default_removal(managed, operation):
    root, value, runtime, state = managed
    perform(managed, 'install')
    perform(managed, 'commit')
    queue = qrun.Queue(root)
    queue.handle(request(Path(value['work_roots'][0]), cpus=1, memory=128))
    queue.close()
    with pytest.raises(ValueError, match='unfinished jobs'):
        perform(managed, operation)
    assert state['active'] and state['enabled']
    assert runtime.starts == runtime.stops == []
    assert perform(managed, 'restore') == {'restored': False}


@pytest.mark.parametrize('running', [False, True])
def test_explicit_cancellation_then_removal_retains_work_and_optional_history(managed, running):
    root, value, runtime, state = managed
    record = perform(managed, 'install')
    perform(managed, 'commit')
    work = Path(value['work_roots'][0])
    queue = qrun.Queue(root)
    queue.handle(request(work, cpus=1, memory=128))
    if running:
        queue.tick()
    queue.close()
    result = perform(managed, 'remove', cancel_jobs=True)
    assert result['state_retained'] and root.exists() and work.exists()
    assert not Path(record['unit_path']).exists()
    assert not state['active'] and not state['enabled']
    queue = qrun.Queue(root)
    try:
        assert queue.rows()[0]['state'] == 'cancelled'
        assert queue.rows()[0]['cleaned']
    finally:
        queue.close()
    perform(managed, 'remove', purge=True)
    assert not root.exists() and (work / 'first/run.sh').exists()
    assert perform(managed, 'remove', purge=True)['removed']
    assert not root.exists()


@pytest.mark.parametrize('tamper', ['owner', 'unit', 'symlink'])
def test_unowned_or_modified_service_is_not_stopped(managed, tamper):
    root, value, _, state = managed
    record = perform(managed, 'install')
    state['calls'].clear()
    if tamper == 'owner':
        value['owner'] = 'coragent-' + '0' * 64
    elif tamper == 'unit':
        Path(record['unit_path']).write_text('someone else owns this unit')
    else:
        manifest = root / 'installation.json'
        manifest.rename(root / 'original.json')
        manifest.symlink_to(root / 'original.json')
    with pytest.raises(ValueError):
        perform(managed, 'remove', purge=True, cancel_jobs=True)
    assert state['calls'] == []
    assert root.exists()


@pytest.mark.parametrize('upgrade', [False, True])
def test_activation_failure_restores_service_and_capacity(managed, monkeypatch, upgrade):
    root, _, _, state = managed
    if upgrade:
        first = perform(managed, 'install')
        perform(managed, 'commit')

    def failed(*_args):
        state.update(active=True, enabled=True)
        raise RuntimeError('fixture activation failed after starting')

    monkeypatch.setattr(qrun, 'activate', failed)
    with pytest.raises(RuntimeError, match='fixture activation failed'):
        perform(managed, 'install', cpus=4)
    assert state['active'] == state['enabled'] == upgrade
    if upgrade:
        assert json.loads((root / 'config.json').read_text())['cpus'] == 2
        assert json.loads((root / 'installation.json').read_text()) == {k: v for k, v in first.items() if k not in {'snapshot', 'capacity'}}
        assert Path(first['unit_path']).exists()
    else:
        assert json.loads((root / 'installation.json').read_text())['removed']
    assert not (root / 'maintenance-snapshot.json').exists()


def test_restore_returns_to_old_capacity_and_is_idempotent(managed):
    root, _, _, state = managed
    first = perform(managed, 'install')
    perform(managed, 'commit')
    perform(managed, 'install', cpus=3)
    perform(managed, 'restore', cancel_jobs=True)
    assert json.loads((root / 'config.json').read_text())['cpus'] == 2
    assert state['active'] and state['enabled']
    assert perform(managed, 'restore') == {'restored': False}
    assert Path(first['unit_path']).exists()


def args(tmp_path, **overrides):
    return SimpleNamespace(install_root=str(tmp_path / 'app'), service_scope='none', **overrides)


def target(tmp_path, **overrides):
    return {'transport': 'local', 'executor': 'qrun', 'handler': ['qrun', 'handler'],
            'work_root': str(tmp_path / 'work'), **overrides}






















def test_standalone_install_cannot_modify_managed_pool(managed):
    root, value, _, _ = managed
    perform(managed, 'install')
    before = (root / 'config.json').read_bytes()
    with pytest.raises(ValueError, match='owning installer'):
        qrun.install(root, 99, 99, value['work_roots'], start=False)
    assert (root / 'config.json').read_bytes() == before


def test_failed_initial_file_setup_can_be_retried(managed):
    root, value, _, _ = managed
    with pytest.raises(ValueError, match='must not overlap'):
        perform(managed, 'install', work_roots=[str(root / 'work')])
    assert not (root / 'config.json').exists()
    assert not (root / 'maintenance-snapshot.json').exists()
    perform(managed, 'install')


def test_unavailable_manager_does_not_replace_or_stop_old_service(managed, monkeypatch):
    root, _, _, state = managed
    perform(managed, 'install')
    perform(managed, 'commit')
    before = (root / 'installation.json').read_bytes()
    state['calls'].clear()

    def unavailable(_root, *_args, **_kwargs):
        raise RuntimeError('fixture manager unavailable')

    monkeypatch.setattr(qrun, 'check_service_manager', unavailable)
    with pytest.raises(RuntimeError, match='manager unavailable'):
        perform(managed, 'install', cpus=4)
    assert state['calls'] == []
    assert (root / 'installation.json').read_bytes() == before
    assert not (root / 'maintenance-snapshot.json').exists()


def test_existing_unrelated_directory_cannot_be_adopted_and_purged(managed):
    root, _, _, state = managed
    root.mkdir(mode=0o700)
    unrelated = root / 'important.txt'
    unrelated.write_text('must survive')
    with pytest.raises(ValueError, match='must be empty'):
        perform(managed, 'install')
    assert unrelated.read_text() == 'must survive'
    assert state['calls'] == []


def test_managed_handler_upgrade_rollback_and_ownership(managed):
    root, _, _, _ = managed
    first = perform(managed, 'install')
    perform(managed, 'commit')
    launcher = Path(first['handler'][2])
    source = launcher.read_text()
    assert source.startswith(qrun._handler_source())
    legacy = source.removeprefix(qrun._handler_source())
    # Simulate the old launcher and a previous daemon version.
    launcher.write_text(legacy)
    old_binary = root / 'qrun-previous.py'
    Path(first['program']).rename(old_binary)
    manifest = json.loads((root / 'installation.json').read_text())
    manifest.pop('handler_sha256')
    manifest['program'] = str(old_binary)
    qrun.atomic_json(root / 'installation.json', manifest)
    second = perform(managed, 'install')
    assert second['handler'] == first['handler']
    assert launcher.read_text() == source and old_binary.exists()
    perform(managed, 'restore')
    assert launcher.read_text() == legacy and old_binary.exists()
    perform(managed, 'install')
    perform(managed, 'commit')
    assert not old_binary.exists()
    launcher.write_text('# externally modified')
    with pytest.raises(ValueError, match='changed outside'):
        perform(managed, 'install')
    assert launcher.read_text() == '# externally modified'


def test_launcher_syncs_file_then_parent_directory(tmp_path, monkeypatch):
    synced = []
    launcher = tmp_path / 'handler.py'
    fsync = qrun.os.fsync

    def record_sync(fd):
        synced.append((qrun.os.fstat(fd).st_ino, launcher.exists()))
        fsync(fd)

    monkeypatch.setattr(qrun.os, 'fsync', record_sync)
    qrun._write_launcher(launcher, 'print("ok")')
    assert synced == [(launcher.stat().st_ino, False), (tmp_path.stat().st_ino, True)]


def test_install_works_when_qrun_is_dynamically_loaded_without_sys_modules(tmp_path, monkeypatch):
    import importlib.util
    import runpy
    import sys

    monkeypatch.setenv('XDG_CONFIG_HOME', str(tmp_path / 'config'))
    spec = importlib.util.spec_from_file_location('unregistered_qrun_module', qrun.__file__)
    dynamic = importlib.util.module_from_spec(spec)
    assert spec.name not in sys.modules
    spec.loader.exec_module(dynamic)
    assert dynamic._handler_source() == qrun._handler_source()

    root, work = tmp_path / 'pool', tmp_path / 'work'
    record = dynamic.install(root, 1, 512, [str(work)], runtime='portable', start=False)
    launcher = Path(record['handler'][2])
    compile(launcher.read_text(encoding='utf-8'), str(launcher), 'exec')

    ns = runpy.run_path(qrun.__file__)
    assert ns['_handler_source']() == qrun._handler_source()
