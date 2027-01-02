"""Release versions must stay coherent without rewriting dependency identities."""
import json
import shutil

import pytest

from tools import version
from tools.bundled_plugins import bundled_plugins


def test_rc_release_maps_to_python_and_preserves_dependency_locks(tmp_path):
    for relative in (*version.MANIFESTS, *version.LOCKS, "backend/src/research_agent/_version.py"):
        target = tmp_path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(version.ROOT / relative, target)
    # A source checkout can contain no bundled plugins or a new catalog layout.
    assert not list(version.bundled_plugins(tmp_path))
    plugin = tmp_path / "packs/demo"
    plugin.mkdir(parents=True)
    (plugin / "plugin.json").write_text(json.dumps({
        "name": "demo", "extensions": {"org.coragent": {"execution": ["jobs.json"]}}
    }))
    (plugin / "jobs.json").write_text("{}")
    lock_before = json.loads((tmp_path / "package-lock.json").read_text())
    for path, content in version.generated(tmp_path, "0.19.0-rc.2").items():
        path.write_text(content)
    version.check(tmp_path)
    for path in (plugin / "plugin.json", plugin / "jobs.json"):
        assert json.loads(path.read_text())["version"] == "0.19.0-rc.2"
    assert '__version__ = "0.19.0rc2"' in (tmp_path / "backend/src/research_agent/_version.py").read_text()
    lock_after = json.loads((tmp_path / "package-lock.json").read_text())
    assert {key: value for key, value in lock_after["packages"].items() if key} == {
        key: value for key, value in lock_before["packages"].items() if key
    }
    relay = tmp_path / "apps/relay/package.json"
    value = json.loads(relay.read_text())
    value["version"] = "0.18.0"
    relay.write_text(json.dumps(value))
    with pytest.raises(ValueError, match="apps/relay/package.json"):
        version.check(tmp_path)


@pytest.mark.parametrize("value", ["01.2.3", "1.2", "1.2.3-beta.1", "1.2.3-rc.01", "1.2.3+local"])
def test_unsupported_release_versions_are_rejected(value):
    with pytest.raises(ValueError):
        version.python_version(value)


def test_bundled_plugins_resolves_a_symlinked_source_ancestor(tmp_path):
    actual = tmp_path / 'actual'
    (actual / 'packs' / 'demo').mkdir(parents=True)
    (actual / 'packs' / 'demo' / 'plugin.json').write_text(json.dumps({
        'name': 'demo', 'extensions': {'org.coragent': {'execution': ['jobs.json']}}
    }))
    (actual / 'packs' / 'demo' / 'jobs.json').write_text('{}')
    alias = tmp_path / 'alias'
    alias.symlink_to(actual, target_is_directory=True)
    manifests = list(bundled_plugins(alias))
    assert len(manifests) == 1
    assert manifests[0][0].resolve() == actual / 'packs' / 'demo' / 'plugin.json'


def test_bundled_plugins_rejects_an_internal_symlink(tmp_path):
    (tmp_path / 'packs').mkdir()
    target = tmp_path / 'plugin'
    target.mkdir()
    (target / 'plugin.json').write_text(json.dumps({
        'name': 'demo', 'extensions': {'org.coragent': {'execution': ['jobs.json']}}
    }))
    (target / 'jobs.json').write_text('{}')
    (tmp_path / 'packs' / 'demo').symlink_to(target, target_is_directory=True)
    with pytest.raises(ValueError, match='symlinked plugin manifest'):
        list(bundled_plugins(tmp_path))
