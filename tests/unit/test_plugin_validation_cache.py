import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import pytest
from coragent_packaging.installer._plugins import install_plugin
from research_agent.foundation import plugin_snapshot as resolver
from research_agent.foundation.plugin_manifest import portable_manifest
from tests.unit.test_plugin_lifecycle import inventory


def revision(tmp_path):
    source=tmp_path/'source';source.mkdir()
    (source/'plugin.json').write_text(json.dumps(portable_manifest('cached')))
    (source/'data.txt').write_text('original')
    inventory(source)
    return source, Path(install_plugin(tmp_path/'install',str(source))['path'])


def test_immutable_cache_reuses_hashes_but_development_trees_do_not(tmp_path, monkeypatch):
    source, root=revision(tmp_path)
    calls=[]; original=resolver._verify_plugin
    monkeypatch.setattr(resolver,'_verify_plugin',lambda p: (calls.append(p),original(p))[1])
    resolver.verify_plugin(root);resolver.verify_plugin(root)
    assert len(calls)==1
    resolver.verify_plugin(source);resolver.verify_plugin(source)
    assert len(calls)==3
    monkeypatch.setenv('CORAGENT_PLUGIN_VERIFY_TTL_MS','0')
    resolver.verify_plugin(root)
    assert len(calls)==4


@pytest.mark.parametrize('change',['same_mtime','add','delete','symlink'])
def test_immutable_cache_invalidates_on_mutation(tmp_path,change):
    _,root=revision(tmp_path)
    resolver.verify_plugin(root)
    path=root/'data.txt'
    if change=='same_mtime':
        info=path.stat();path.write_text('modified');os.utime(path,ns=(info.st_atime_ns,info.st_mtime_ns))
    elif change=='add': (root/'extra').write_text('extra')
    elif change=='delete':path.unlink()
    else:path.unlink();path.symlink_to(root/'plugin.json')
    with pytest.raises(ValueError):resolver.verify_plugin(root)


def test_immutable_cache_ignores_pycache_and_rejects_non_integer_ttl(tmp_path, monkeypatch):
    _, root = revision(tmp_path)
    resolver.verify_plugin(root)
    cache_dir = root / '__pycache__'
    cache_dir.mkdir()
    (cache_dir / 'helper.pyc').write_bytes(b'bytecode')
    verified = resolver.verify_plugin(root)
    assert verified['id'] == 'cached'
    for bad in ('1.5', '   ', '-1', '1e3'):
        monkeypatch.setenv('CORAGENT_PLUGIN_VERIFY_TTL_MS', bad)
        with pytest.raises(ValueError, match='CORAGENT_PLUGIN_VERIFY_TTL_MS'):
            resolver.verify_plugin(root)


def test_immutable_cache_is_thread_safe_during_eviction(tmp_path, monkeypatch):
    roots = []
    for index in range(6):
        source = tmp_path / f'source-{index}'
        source.mkdir()
        (source / 'plugin.json').write_text(json.dumps(portable_manifest(f'cached{index}')))
        (source / 'data.txt').write_text(f'original-{index}')
        inventory(source)
        roots.append(Path(install_plugin(tmp_path / f'install-{index}', str(source))['path']))
    monkeypatch.setattr(resolver, '_MAX_VERIFIED_ENTRIES', 2)
    with ThreadPoolExecutor(max_workers=8) as pool:
        values = list(pool.map(resolver.verify_plugin, roots * 8))
    assert {value['id'] for value in values} == {f'cached{index}' for index in range(6)}


def test_persistent_serve_survives_malformed_requests_and_isolates_env(tmp_path):
    import subprocess, sys
    _, root = revision(tmp_path)
    proc = subprocess.Popen(
        [sys.executable, '-B', '-m', 'research_agent.foundation.plugin_snapshot', '--serve'],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        assert proc.stdin is not None and proc.stdout is not None
        # Malformed JSON, non-dict JSON, invalid env, then valid verify request
        lines = [
            '{bad json\n',
            '[1, 2, 3]\n',
            json.dumps({'_id': 1, '_environment': 'not-a-dict', 'action': 'verify', 'root': str(root)}) + '\n',
            json.dumps({'_id': 2, '_environment': {'CORAGENT_PLUGIN_VERIFY_TTL_MS': '60000'}, 'action': 'verify', 'root': str(root)}) + '\n',
        ]
        for line in lines:
            proc.stdin.write(line)
        proc.stdin.close()
        responses = [json.loads(item) for item in proc.stdout.read().splitlines() if item.strip()]
    finally:
        proc.wait(timeout=10)
    assert proc.returncode == 0
    assert len(responses) == 4
    assert 'error' in responses[0]
    assert 'error' in responses[1]
    assert responses[2]['id'] == 1 and 'error' in responses[2]
    assert responses[3]['id'] == 2 and responses[3]['result']['id'] == 'cached'
