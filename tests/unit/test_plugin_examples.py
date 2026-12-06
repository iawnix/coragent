"""Examples install from separate archives without importing the source tree."""
import json
from pathlib import Path
import shutil
import subprocess
import sys

import pytest
from coragent_packaging.installer import _plugins, _plugin_resources as resources
from research_agent.foundation.plugins import discover_plugins
from research_agent.foundation.plugin_bindings import bind_adapter

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize('name', ['guide', 'tools', 'adapter', 'resource', 'research-loop'])
def test_example_archive_installs_without_source(tmp_path, name, monkeypatch):
    source = tmp_path / 'source'
    shutil.copytree(ROOT / 'examples/plugins' / name, source)
    archive = tmp_path / 'example.tar.gz'
    _plugins.main(['pack', str(source), '--output', str(archive)])
    shutil.rmtree(source)
    root = tmp_path / 'installation'
    _plugins.install_plugin(root, str(archive))
    [plugin] = discover_plugins(install_root=root)
    assert plugin['root'].is_relative_to(root)
    monkeypatch.setenv('CORAGENT_INSTALL_ROOT', str(root))
    monkeypatch.delenv('CORAGENT_PLUGIN_DIRS', raising=False)
    if name == 'guide':
        assert plugin['skills']
    elif name == 'tools':
        request = {'schema_version': 'coragent-plugin-tool-request/1', 'context': {'session_id': 'fixture'}}
        result = subprocess.run([sys.executable, '-I', str(plugin['root'] / 'inspect.py')],
                                input=json.dumps(request), capture_output=True, text=True, check=True, cwd=tmp_path)
        assert json.loads(result.stdout)['result']['session'] == 'fixture'
    elif name == 'research-loop':
        assert plugin['durable'] == ['extension.mjs']
        assert (plugin['root'] / 'integrate.mjs').is_file()
        assert (plugin['root'] / 'verify.mjs').is_file()
    elif name == 'adapter':
        adapter = bind_adapter({'adapter': 'example.adapter.queue', 'transport': 'local'})
        for action in ('probe', 'submit'):
            result = subprocess.run(adapter['handler'], input=json.dumps({'schema_version': 'coragent-external-job/1', 'action': action}),
                                    capture_output=True, text=True, check=True, cwd=tmp_path)
            value = json.loads(result.stdout)
            assert value.get('available') is False if action == 'probe' else value['error']['action_outcome'] == 'not_submitted'
    else:
        target = tmp_path / 'marker.json'
        options = {'provider_id': 'example.resource.marker', 'spec': {'path': str(target)}}
        assert not resources.operate(root, 'plan', 'example', **options)['ready']
        assert not target.exists()
        assert resources.operate(root, 'apply', 'example', **options)['ready']
        assert resources.operate(root, 'reconcile', 'example')['ready']
        _plugins.remove_plugin(root, 'example.resource')
        assert resources.operate(root, 'destroy', 'example')['removed']
        assert not target.exists()


def test_example_provider_does_not_delete_unowned_files(tmp_path):
    root = tmp_path / 'installation'
    _plugins.install_plugin(root, str(ROOT / 'examples/plugins/resource'))
    target = tmp_path / 'marker.json'
    options = {'provider_id': 'example.resource.marker', 'spec': {'path': str(target)}}
    resources.operate(root, 'apply', 'example', **options)
    target.write_text('{"unrelated": true}')
    with pytest.raises(RuntimeError):
        resources.operate(root, 'destroy', 'example')
    assert json.loads(target.read_text()) == {'unrelated': True}
