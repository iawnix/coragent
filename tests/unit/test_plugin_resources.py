"""Provider ownership and recovery from independently installed plugin packages."""
import json
from pathlib import Path
import tarfile
import pytest

from research_agent.bootstrap.layout import paths
from research_agent.foundation.plugin_manifest import portable_manifest
from coragent_packaging.installer import _plugins, _plugin_resources as resources
from tests.unit.test_plugin_lifecycle import inventory

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = '''import json,sys
from pathlib import Path
r=json.load(sys.stdin); p=Path(r['spec']['path']); action=r['action']
if action=='apply':
    assert not p.exists(), 'creation was replayed'
    p.write_text(r['context']['plugin_digest'])
    if r['spec'].get('lose_response'): raise SystemExit(2)
elif action=='destroy':
    if r['spec'].get('refuse_destroy'): raise SystemExit(2)
    p.unlink(missing_ok=True)
result={'ready':p.exists(),'removed':action=='destroy','revision':r['context']['plugin_digest']}
print(json.dumps({'schema_version':'coragent-resource-response/1','ok':True,'result':result}))
'''


def install_provider(tmp_path, root, *, revision='1', identity='arbitrary-provider'):
    source = tmp_path / ('package-' + revision)
    source.mkdir()
    (source / 'provider.py').write_text(SCRIPT + '\n# revision ' + revision)
    (source / 'plugin.json').write_text(json.dumps(portable_manifest(identity, providers={
        'pool': {'command': ['{python}', '{plugin}/provider.py']}})))
    inventory(source)
    archive = tmp_path / ('provider-' + revision + '.tar.gz')
    with tarfile.open(archive, 'w:gz') as stream:
        stream.add(source, arcname='plugin')
    return _plugins.install_plugin(root, str(archive))


def test_resource_revision_survives_plugin_update_disable_and_remove(tmp_path, monkeypatch):
    root = tmp_path / 'installation'
    monkeypatch.delenv('CORAGENT_PLUGIN_DIRS', raising=False)
    monkeypatch.delenv('CORAGENT_INSTALL_ROOT', raising=False)
    original = install_provider(tmp_path, root)
    spec = {'path': str(tmp_path / 'external-instance')}
    assert resources.operate(root, 'plan', 'pool', provider_id='arbitrary-provider.pool', spec=spec)['ready'] is False
    assert resources.registry(root)['instances'] == {}
    result = resources.operate(root, 'apply', 'pool', provider_id='arbitrary-provider.pool', spec=spec)
    assert result['revision'] == original['digest']
    updated = install_provider(tmp_path, root, revision='2')
    assert updated['digest'] != original['digest']
    _plugins.set_enabled(root, 'arbitrary-provider', False)
    with pytest.raises(ValueError, match='not enabled'):
        resources.operate(root, 'apply', 'new', provider_id='arbitrary-provider.pool', spec=spec)
    _plugins.remove_plugin(root, 'arbitrary-provider')
    assert resources.operate(root, 'inspect', 'pool')['revision'] == original['digest']
    assert resources.operate(root, 'destroy', 'pool')['removed']
    assert not Path(spec['path']).exists()


def test_lost_response_retains_ownership_without_replaying_creation(tmp_path):
    root = tmp_path / 'installation'
    install_provider(tmp_path, root)
    spec = {'path': str(tmp_path / 'external-instance'), 'lose_response': True}
    with pytest.raises(RuntimeError):
        resources.operate(root, 'apply', 'pool', provider_id='arbitrary-provider.pool', spec=spec)
    assert resources.registry(root)['instances']['pool']['state'] == 'unknown'
    creation = resources.registry(root)['instances']['pool']['creation_operation_id']
    with pytest.raises(ValueError, match='reconciliation'):
        resources.operate(root, 'apply', 'pool', provider_id='arbitrary-provider.pool', spec=spec)
    assert resources.operate(root, 'reconcile', 'pool')['ready']
    assert resources.registry(root)['instances']['pool']['creation_operation_id'] == creation
    _plugins.remove_plugin(root, 'arbitrary-provider')
    resources.retire(root)
    assert not Path(spec['path']).exists()


def test_explicit_installations_do_not_share_provider_selection(tmp_path, monkeypatch):
    first, second = tmp_path / 'first', tmp_path / 'second'
    install_provider(tmp_path, first)
    paths(second).initialize()
    monkeypatch.setenv('CORAGENT_INSTALL_ROOT', str(first))
    monkeypatch.setenv('CORAGENT_PLUGIN_DIRS', str(first / 'plugins'))
    with pytest.raises(ValueError, match='not enabled'):
        resources.operate(second, 'plan', 'pool', provider_id='arbitrary-provider.pool', spec={'path': str(tmp_path / 'instance')})


def test_qrun_installed_provider_lifecycle_and_disabled_cleanup(tmp_path, monkeypatch):
    root = tmp_path / 'installation'
    monkeypatch.setenv('XDG_CONFIG_HOME', str(tmp_path / 'xdg'))
    _plugins.install_plugin(root, str(ROOT / 'packs/qrun'))
    spec = {'state_dir': str(tmp_path / 'queue'), 'work_roots': [str(tmp_path / 'work')],
            'cpus': 1, 'memory_mb': 256, 'runtime': 'portable', 'start': False}
    result = resources.operate(root, 'apply', 'pool', provider_id='qrun.pool', spec=spec)
    assert result['ready'] and Path(result['handler'][0]).exists()
    _plugins.set_enabled(root, 'qrun', False)
    assert resources.operate(root, 'inspect', 'pool')['ready']
    assert resources.operate(root, 'destroy', 'pool', purge=True)['removed']
    assert not Path(spec['state_dir']).exists()
    assert Path(spec['work_roots'][0]).exists()
