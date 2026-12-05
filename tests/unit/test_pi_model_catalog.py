"""Pi preparation uses a pinned catalog and can reuse it without a network."""
import hashlib
import io
import json

import pytest

from coragent_packaging.pi import prepare


@pytest.fixture
def catalog(tmp_path, monkeypatch):
    source = tmp_path / 'pi'
    (source / 'nix').mkdir(parents=True)
    content = b'{"fixture": [{"type": "chat", "id": "local", "api": "fixture"}]}\n'
    revision = 'sha256-' + hashlib.sha256(content).hexdigest()
    (source / 'nix/model-catalog.json').write_text(json.dumps({'revision': revision}))
    monkeypatch.setenv('XDG_CACHE_HOME', str(tmp_path / 'cache'))
    monkeypatch.setattr(prepare, '_offline_mode', lambda: False)
    return source, content, revision


def test_pinned_catalog_download_is_verified_and_reused_offline(catalog, monkeypatch):
    source, content, revision = catalog
    def download(url, *, timeout):
        assert url == f'https://pi.dev/api/models/revisions/{revision}?types=chat,image,classifier'
        assert timeout == 30
        return io.BytesIO(content)
    monkeypatch.setattr(prepare.urllib.request, 'urlopen', download)
    path = prepare._pinned_model_catalog(source)
    assert path.read_bytes() == content
    monkeypatch.setattr(prepare, '_offline_mode', lambda: True)
    monkeypatch.setattr(prepare.urllib.request, 'urlopen', lambda *_a, **_k: pytest.fail('network used offline'))
    assert prepare._pinned_model_catalog(source) == path
    path.write_bytes(b'tampered')
    with pytest.raises(prepare.PiSourceError, match='verified cached'):
        prepare._pinned_model_catalog(source)


def test_catalog_hash_mismatch_never_publishes_cache(catalog, monkeypatch):
    source, _, _ = catalog
    monkeypatch.setattr(prepare.urllib.request, 'urlopen', lambda *_a, **_k: io.BytesIO(b'tampered'))
    with pytest.raises(prepare.PiSourceError, match='digest mismatch'):
        prepare._pinned_model_catalog(source)
    assert not list((source.parent / 'cache').rglob('*.json'))


def test_hydration_uses_explicit_catalog_without_live_provider_discovery(catalog, monkeypatch):
    source, content, _ = catalog
    override = source / 'catalog.json'
    override.write_bytes(content)
    hydrator = source / 'packages/ai/scripts/hydrate-model-catalog.ts'
    hydrator.parent.mkdir(parents=True)
    hydrator.touch()
    monkeypatch.setenv('CORAGENT_PI_MODEL_CATALOG', str(override))
    monkeypatch.setattr(prepare.shutil, 'which', lambda _: '/fixture/node')
    monkeypatch.setattr(prepare.urllib.request, 'urlopen', lambda *_a, **_k: pytest.fail('network used with explicit catalog'))
    calls = []
    monkeypatch.setattr(prepare.subprocess, 'run', lambda argv, **kwargs: calls.append(argv))
    prepare.hydrate_model_data(source)
    assert calls == [['/fixture/node', str(hydrator), str(override)]]
