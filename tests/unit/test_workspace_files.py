import base64
import hashlib
import json
import os
from pathlib import Path
import pytest
from research_agent.application.workspace_files import dispatch, FileAccessError

@pytest.fixture
def workspace(tmp_path):
    for name in ('inputs','runs','operations'):
        (tmp_path/name).mkdir()
    (tmp_path/'inputs/sample.txt').write_text('2\nfixture\n12 13\n')
    return tmp_path

def stat_file(root,path='inputs/sample.txt'):
    return dispatch(root,{'operation':'stat','path':path})['file']

def test_only_materials_and_bounded_versioned_reads(workspace):
    (workspace/'inputs/.credentials.txt').write_text('private')
    (workspace/'inputs/state.sqlite').write_text('private')
    listing=dispatch(workspace,{'operation':'list','path':'inputs'})
    assert [x['name'] for x in listing['items']]==['sample.txt']
    file=stat_file(workspace)
    part=dispatch(workspace,{'operation':'read','path':file['path'],'expected_version':file['version'],'offset':2,'length':7})
    assert base64.b64decode(part['data_base64'])==b'fixture'
    assert part['next_offset']==9
    for path in ('../secret.txt','inputs/../secret.txt','/etc/passwd','operations/state.txt','inputs/.credentials.txt'):
        with pytest.raises(FileAccessError):
            dispatch(workspace,{'operation':'stat','path':path})
    with pytest.raises(FileAccessError,match='range'):
        dispatch(workspace,{'operation':'read','path':file['path'],'expected_version':file['version'],'length':65537})

def test_links_and_same_size_replacement_are_rejected(workspace,tmp_path):
    source=workspace/'inputs/sample.txt'
    os.symlink(source,workspace/'inputs/link.txt')
    with pytest.raises(FileAccessError): stat_file(workspace,'inputs/link.txt')
    os.symlink(workspace/'inputs',workspace/'runs/linked')
    with pytest.raises(FileAccessError): stat_file(workspace,'runs/linked/sample.txt')
    file=stat_file(workspace)
    source.write_text('X'*file['size'])
    with pytest.raises(FileAccessError,match='changed'):
        dispatch(workspace,{'operation':'read','path':file['path'],'expected_version':file['version']})
    os.link(source,workspace/'inputs/hard.txt')
    with pytest.raises(FileAccessError): stat_file(workspace,'inputs/hard.txt')
    assert dispatch(workspace,{'operation':'list','path':'inputs'})['items']==[]

def test_pagination_detects_changed_directory(workspace):
    (workspace/'inputs/b.txt').write_text('b')
    first=dispatch(workspace,{'operation':'list','path':'inputs','limit':1})
    second=dispatch(workspace,{'operation':'list','path':'inputs','limit':1,'cursor':first['next_cursor']})
    assert first['items'][0]['path']!=second['items'][0]['path']
    (workspace/'inputs/c.txt').write_text('c')
    with pytest.raises(FileAccessError,match='changed'):
        dispatch(workspace,{'operation':'list','path':'inputs','cursor':first['next_cursor']})

def test_explicit_snapshot_is_stable_and_source_is_not_modified(workspace):
    original=(workspace/'inputs/sample.txt').read_bytes()
    file=stat_file(workspace)
    request={'operation':'pin','path':file['path'],'expected_version':file['version']}
    first=dispatch(workspace,request)
    assert dispatch(workspace,request)==first
    assert first['sha256']==hashlib.sha256(original).hexdigest()
    assert (workspace/first['path']).read_bytes()==original
    (workspace/'inputs/sample.txt').write_text('modified')
    assert (workspace/first['path']).read_bytes()==original
    with pytest.raises(FileAccessError,match='changed'):dispatch(workspace,request)

@pytest.mark.parametrize('suffix', ['.png', '.jpg', '.jpeg', '.gif', '.webp'])
def test_image_materials_use_the_existing_versioned_read_boundary(workspace, suffix):
    path = f'inputs/plot{suffix}'
    content = b'local image fixture'
    (workspace / path).write_bytes(content)
    file = stat_file(workspace, path)
    result = dispatch(workspace, {'operation': 'read', 'path': path, 'expected_version': file['version']})
    assert base64.b64decode(result['data_base64']) == content
    assert result['eof'] is True
    assert result['file']['version'] == file['version']


def test_domain_files_follow_host_plugin_selection(workspace, monkeypatch):
    from coragent_packaging.installer._plugins import install_plugin, set_enabled
    from research_agent.application.workspace_files import material_extensions

    path = 'inputs/data.XYZ'
    (workspace / path).write_bytes(b'fixture')
    plugin = Path(__file__).resolve().parents[2] / 'packs/chemical'
    install = workspace / 'install'
    monkeypatch.delenv('CORAGENT_PLUGIN_DIRS', raising=False)
    monkeypatch.setenv('CORAGENT_INSTALL_ROOT', str(install))
    declared = set(json.loads((plugin / 'plugin.json').read_text())['extensions']['org.coragent']['material_extensions'])
    assert declared.isdisjoint(material_extensions())
    install_plugin(install, str(plugin))
    assert declared <= material_extensions()
    monkeypatch.setenv('CORAGENT_SESSION_PLUGIN_LOCK', str(workspace / 'no-session'))
    listing = {'operation': 'list', 'path': 'inputs'}
    assert path in {item['path'] for item in dispatch(workspace, listing)['items']}
    request = {'path': path, 'expected_version': stat_file(workspace, path)['version']}
    assert dispatch(workspace, dict(request, operation='read'))['eof']
    pinned = dispatch(workspace, dict(request, operation='pin'))
    assert (workspace / pinned['path']).read_bytes() == b'fixture'

    set_enabled(install, 'chemical', False)
    assert declared.isdisjoint(material_extensions())
    with pytest.raises(FileAccessError):
        stat_file(workspace, pinned['path'])
    assert [item['name'] for item in dispatch(workspace, listing)['items']] == ['phone-references', 'sample.txt']
    for op in ('stat', 'read', 'pin'):
        with pytest.raises(FileAccessError) as error:
            dispatch(workspace, dict(request, operation=op, material_extensions=['.xyz']))
        assert error.value.code == 'file_access_denied'


def test_plugin_cannot_grant_itself_unapproved_file_access(workspace, monkeypatch):
    from research_agent.application import workspace_files
    from research_agent.foundation.plugin_manifest import portable_manifest

    plugin = workspace / 'plugin'
    plugin.mkdir()
    manifest = portable_manifest('demo', material_extensions=['.data', '.sqlite', '.xyz'])
    payload = json.dumps(manifest).encode()
    (plugin / 'plugin.json').write_bytes(payload)
    (plugin / 'resources.json').write_text(json.dumps({
        'schema_version': 'coragent-resources/1',
        'files': {'plugin.json': 'sha256:' + hashlib.sha256(payload).hexdigest()},
    }))
    monkeypatch.setenv('CORAGENT_PLUGIN_DIRS', str(plugin))
    monkeypatch.setitem(workspace_files._APPROVED, 'demo', ['.data'])
    for suffix in ('.data', '.sqlite', '.xyz'):
        (workspace / ('inputs/result' + suffix)).write_bytes(b'fixture')
    assert stat_file(workspace, 'inputs/result.data')
    for suffix in ('.sqlite', '.xyz'):
        with pytest.raises(FileAccessError):
            stat_file(workspace, 'inputs/result' + suffix)
    (plugin / 'plugin.json').write_bytes(payload + b' ')
    with pytest.raises(FileAccessError):
        stat_file(workspace, 'inputs/result.data')
    assert stat_file(workspace)


@pytest.mark.parametrize('invalid', ['.xyz', ['*'], ['.a/b'], ['.UPPER'], ['.a.b'], ['.csv', '.csv']])
def test_plugin_rejects_invalid_material_extensions(tmp_path, invalid):
    from research_agent.foundation.plugin_manifest import portable_manifest
    from research_agent.foundation.plugins import verify_plugin

    (tmp_path / 'plugin.json').write_text(json.dumps(portable_manifest('demo', material_extensions=invalid)))
    with pytest.raises(ValueError, match='material_extensions'):
        verify_plugin(tmp_path, verify_resources=False)
