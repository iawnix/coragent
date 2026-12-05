"""Execution adapters are capabilities; recovery retains the original revision."""
import json
from pathlib import Path
import pytest

from research_agent.foundation.plugin_manifest import portable_manifest
from research_agent.foundation.plugin_bindings import bind_adapter, require_enabled_adapter
from research_agent.foundation.plugins import discover_plugins
from coragent_packaging.installer import _plugins
from tests.unit.test_plugin_lifecycle import inventory


def test_arbitrary_adapter_keeps_old_revision_for_recovery(tmp_path, monkeypatch):
    source = tmp_path / 'source'
    source.mkdir()
    (source / 'handler.py').write_text('print("original")')
    (source / 'plugin.json').write_text(json.dumps(portable_manifest('acme.queue', adapters={
        'compute': {'command': ['{python}', '{plugin}/handler.py']}})))
    inventory(source)
    root = tmp_path / 'installation'
    monkeypatch.setenv('CORAGENT_INSTALL_ROOT', str(root))
    monkeypatch.delenv('CORAGENT_PLUGIN_DIRS', raising=False)
    _plugins.install_plugin(root, str(source))
    config = {'adapter': 'acme.queue.compute', 'transport': 'local', 'work_root': str(tmp_path / 'work')}
    original = bind_adapter(config)
    require_enabled_adapter(original)
    assert Path(original['handler'][1]).read_text() == 'print("original")'
    (source / 'handler.py').write_text('print("updated")')
    inventory(source)
    _plugins.install_plugin(root, str(source))
    assert bind_adapter(config)['adapter_pin'] != original['adapter_pin']
    with pytest.raises(ValueError, match='no longer enabled'):
        require_enabled_adapter(original)
    _plugins.remove_plugin(root, 'acme.queue')
    assert bind_adapter(json.loads(json.dumps(original))) == original
    with pytest.raises(ValueError, match='not enabled'):
        bind_adapter(config)
    Path(original['handler'][1]).write_text('altered')
    with pytest.raises(ValueError, match='digest mismatch'):
        bind_adapter(original)


def test_dependencies_reject_cycles_and_keep_unrelated_plugins(tmp_path):
    for name, required in [('alpha', {'beta': '*'}), ('beta', {'alpha': '*'}), ('gamma', {})]:
        source = tmp_path / name
        source.mkdir()
        (source / 'plugin.json').write_text(json.dumps(portable_manifest(name, requires=required)))
        inventory(source)
    diagnostics = []
    assert [p['id'] for p in discover_plugins(plugin_dirs=[tmp_path], strict=False, diagnostics=diagnostics)] == ['gamma']
    assert {d['id'] for d in diagnostics} == {'alpha', 'beta'}


def test_plugin_archive_is_independent_of_the_source_tree(tmp_path):
    import shutil
    source = tmp_path / 'source'
    source.mkdir()
    (source / 'plugin.json').write_text(json.dumps(portable_manifest('independent')))
    inventory(source)
    archive = tmp_path / 'independent.tar.gz'
    assert _plugins.main(['pack', str(source), '--output', str(archive)]) == 0
    shutil.rmtree(source)
    root = tmp_path / 'installation'
    _plugins.install_plugin(root, str(archive))
    assert [p['id'] for p in discover_plugins(install_root=root)] == ['independent']


@pytest.mark.parametrize('name', ['chemical', 'email', 'batch-schedulers', 'qrun'])
def test_official_plugin_installs_from_its_own_archive(tmp_path, name):
    import shutil
    source = tmp_path / 'source'
    repository = Path(__file__).resolve().parents[2]
    shutil.copytree(repository / 'packs' / name, source)
    archive = tmp_path / (name + '.tar.gz')
    _plugins.main(['pack', str(source), '--output', str(archive)])
    shutil.rmtree(source)
    root = tmp_path / 'installation'
    _plugins.install_plugin(root, str(archive))
    [plugin] = discover_plugins(install_root=root)
    assert plugin['id'] == name
    assert plugin['root'].is_relative_to(root)
