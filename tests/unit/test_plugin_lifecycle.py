"""Plugin lifecycle and isolation through the public installer and real planners."""
from research_agent.foundation.plugin_manifest import portable_manifest
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
import tarfile

import pytest

from research_agent.bootstrap.layout import paths
from research_agent.foundation.plugins import discover_plugins, discover_plugin_config_sections
from coragent_packaging.installer import _plugins, _job_install

ROOT = Path(__file__).resolve().parents[2]


def inventory(root):
    files = {p.relative_to(root).as_posix(): 'sha256:' + hashlib.sha256(p.read_bytes()).hexdigest()
             for p in root.rglob('*') if p.is_file() and p.name != 'resources.json'}
    (root / 'resources.json').write_text(json.dumps({'schema_version': 'coragent-resources/1', 'files': files}))


def plugin(tmp_path, name='alpha', *, filename='settings.toml', validator=None):
    root = tmp_path / name
    root.mkdir(parents=True)
    (root / 'validate.py').write_text(validator or 'def parse(value):\n    return value\n')
    manifest = portable_manifest(name, config_sections= {'settings': {'validator': 'validate.py', 'validator_function': 'parse',
                                                'generated_filename': filename}})
    (root / 'plugin.json').write_text(json.dumps(manifest))
    inventory(root)
    return root


@pytest.fixture
def install(tmp_path, monkeypatch):
    monkeypatch.delenv('CORAGENT_PLUGIN_DIRS', raising=False)
    monkeypatch.delenv('CORAGENT_CONFIG', raising=False)
    root = tmp_path / 'install'
    monkeypatch.setenv('CORAGENT_INSTALL_ROOT', str(root))
    return paths(root).initialize()


def execute_install(layout, source):
    return _plugins.main(['install', str(source), '--install-root', str(layout.root), '--json'])


def test_two_plugins_own_same_section_and_cannot_delete_core_config(tmp_path, install):
    execution = {'schema_version': 2, 'default_platform': 'local', 'platforms': {'local': {
        'transport': 'local', 'default_scheduler': 'main', 'storage': {'work_root': str(tmp_path / 'jobs')},
        'schedulers': {'main': {'executor': 'external', 'handler': ['fixture-handler']}}}}}
    install.configuration.update(execution=execution, plugins={'alpha': {'settings': {'key': 'a'}}, 'beta': {'settings': {'key': 'b'}}})
    install.materialize()
    before = install.job_config.read_bytes()
    execute_install(install, plugin(tmp_path, 'alpha', filename='job.toml'))
    execute_install(install, plugin(tmp_path, 'beta', filename='job.toml'))
    assert install.job_config.read_bytes() == before
    assert (install.generated / 'plugins/alpha/job.toml').read_text() != (install.generated / 'plugins/beta/job.toml').read_text()
    assert set(discover_plugin_config_sections(install_root=install.root)) == {('alpha', 'settings'), ('beta', 'settings')}


def test_failed_publication_restores_revision_and_configuration(tmp_path, install, monkeypatch):
    source = plugin(tmp_path)
    execute_install(install, source)
    selector = install.plugins / 'alpha.json'
    before = selector.read_bytes()
    (source / 'new.txt').write_text('new revision')
    inventory(source)
    original = type(install).materialize
    def fail(layout, **kwargs):
        original(layout, **kwargs)
        raise RuntimeError('injected publication failure')
    monkeypatch.setattr(type(install), 'materialize', fail)
    with pytest.raises(RuntimeError, match='publication failure'):
        execute_install(install, source)
    assert selector.read_bytes() == before
    selected = discover_plugins(install_root=install.root)
    assert not (selected[0]['root'] / 'new.txt').exists()


def test_bad_plugin_config_does_not_get_activated(tmp_path, install):
    source = plugin(tmp_path, validator="def parse(value):\n    raise SystemExit(3)\n")
    install.configuration.update(plugins={'alpha': {'settings': {'value': 'fake'}}})
    with pytest.raises(ValueError, match='configuration is invalid'):
        execute_install(install, source)
    assert not (install.plugins / 'alpha.json').exists()
    install.materialize()


def test_disabled_removed_and_updated_plugins_keep_pinned_resources(tmp_path, install):
    source = plugin(tmp_path)
    execute_install(install, source)
    old = discover_plugins(install_root=install.root)[0]
    (source / 'extra.txt').write_text('new version content')
    inventory(source)
    execute_install(install, source)
    new = discover_plugins(install_root=install.root)[0]
    assert old['root'] != new['root']
    assert old['root'].is_dir()
    _plugins.main(['disable', 'alpha', '--install-root', str(install.root)])
    assert discover_plugins(install_root=install.root) == []
    assert _plugins.list_plugins(install.root)[0]['state'] == 'disabled'
    _plugins.main(['enable', 'alpha', '--install-root', str(install.root)])
    assert len(discover_plugins(install_root=install.root)) == 1
    _plugins.main(['remove', 'alpha', '--install-root', str(install.root)])
    assert discover_plugins(install_root=install.root) == []
    assert old['root'].is_dir() and new['root'].is_dir()


def test_one_corrupt_plugin_does_not_block_core_or_another_plugin(tmp_path, install):
    execute_install(install, plugin(tmp_path, 'alpha'))
    execute_install(install, plugin(tmp_path, 'beta'))
    first = discover_plugins(install_root=install.root)[0]
    (first['root'] / 'validate.py').write_text('broken')
    install.materialize()
    diagnostics = []
    available = discover_plugins(install_root=install.root, strict=False, diagnostics=diagnostics)
    assert [p['id'] for p in available] == ['beta']
    assert diagnostics and diagnostics[0]['state'] == 'unavailable'


def test_archive_preview_retains_resources_until_plan_finishes(tmp_path, install):
    source = plugin(tmp_path)
    archive = tmp_path / 'plugin.tar.gz'
    with tarfile.open(archive, 'w:gz') as tar:
        tar.add(source, arcname='plugin')
    with _plugins.resolve_preview_plugin_dirs([str(archive)], install_root=install.root) as roots:
        assert len(roots) == 1
        assert discover_plugins(plugin_dirs=roots)[0]['id'] == 'alpha'
        extracted = roots[0]
    assert not extracted.exists()
    execute_install(install, archive)
    assert discover_plugins(install_root=install.root)[0]['id'] == 'alpha'


def test_standalone_skill_installs_without_manifest(tmp_path, install):
    source = tmp_path / 'skill'
    source.mkdir()
    (source / 'SKILL.md').write_text('---\nname: external-guide\ndescription: An external guide.\n---\nInstructions.\n')
    execute_install(install, source)
    selected = discover_plugins(install_root=install.root)[0]
    assert selected['id'] == 'external-guide'
    assert (selected['root'] / 'SKILL.md').read_bytes() == (source / 'SKILL.md').read_bytes()
    assert not (source / 'plugin.json').exists()


def test_old_configuration_and_manifest_are_rejected(tmp_path, install):
    with pytest.raises(ValueError, match='unsupported configuration section'):
        install.configuration.update(name_resolver={})
    source = plugin(tmp_path)
    manifest = json.loads((source / 'plugin.json').read_text())
    manifest['$schema'] = 'coragent-domain-pack/1'
    (source / 'plugin.json').write_text(json.dumps(manifest))
    inventory(source)
    with pytest.raises(ValueError, match='unsupported plugin schema'):
        execute_install(install, source)


def test_multiple_remote_plugin_configurations_are_all_staged(tmp_path, install):
    source = plugin(tmp_path)
    manifest = json.loads((source / 'plugin.json').read_text())
    manifest['extensions']['org.coragent']['config_sections'] = {name: {'validator': 'validate.py', 'validator_function': 'parse',
        'generated_filename': name + '.toml', 'env_var': 'FIXTURE_' + name.upper(), 'inject_backends': ['backend']}
        for name in ('first', 'second')}
    manifest['extensions']['org.coragent']['environments'] = ['environments.json']
    (source / 'plugin.json').write_text(json.dumps(manifest))
    (source / 'env.lock').write_text('@EXPLICIT\n')
    profiles = {'schema_version': 'coragent-environments/1', 'profiles': {'fixture': {
        'backends': ['backend'], 'lock': 'env.lock', 'platform': {'system': 'Linux', 'machines': ['x86_64'], 'glibc': '2.17'},
        'resources': {'env.lock': 'sha256:' + hashlib.sha256((source / 'env.lock').read_bytes()).hexdigest()}}}}
    (source / 'environments.json').write_text(json.dumps(profiles))
    inventory(source)
    install.configuration.update(plugins={'alpha': {'first': {'value': 'one'}, 'second': {'value': 'two'}}},
        execution={'schema_version': 2, 'default_platform': 'remote', 'platforms': {'remote': {
            'transport': 'ssh', 'ssh_host': 'fixture', 'default_scheduler': 'main', 'storage': {'work_root': str(tmp_path / 'jobs')},
            'schedulers': {'main': {'executor': 'external', 'handler': ['fixture-handler']}}}}})
    execute_install(install, source)
    args = SimpleNamespace(install_root=str(install.root), source_root=str(ROOT), plugin=None, job_config=None,
        job_profile=['remote/main:alpha.fixture'], job_software_root=['remote/main=' + str(tmp_path / 'store')],
        job_conda=['remote/main=' + str(tmp_path / 'fake-conda')], core_only=False, without_managed_qrun=True)
    plan = _job_install.plan(args)
    configs = plan['remote_plugin_configs']['remote/main']
    variables = plan['settings']['targets']['remote/main']['backends']['backend']['environment']
    assert set(configs) == {'alpha/first', 'alpha/second'}
    assert {row['path'] for row in configs.values()} == set(variables.values())
    assert plan['profiles']['alpha.fixture']['resource_contents']['env.lock']


def test_installing_healthy_plugin_ignores_unrelated_corrupt_revision(tmp_path, install):
    execute_install(install, plugin(tmp_path, 'alpha'))
    selected = discover_plugins(install_root=install.root)[0]
    (selected['root'] / 'validate.py').write_text('corrupt')
    execute_install(install, plugin(tmp_path, 'beta'))
    assert [p['id'] for p in discover_plugins(install_root=install.root, strict=False)] == ['beta']
    _plugins.main(['disable', 'alpha', '--install-root', str(install.root)])
    assert [p['id'] for p in discover_plugins(install_root=install.root)] == ['beta']


def test_arbitrary_scheduler_adapter_needs_an_explicit_command():
    from research_agent.jobs.config_contract import validate_job_config
    config = {'execution': {'schema_version': 2, 'default_platform': 'local', 'platforms': {'local': {
        'transport': 'local', 'default_scheduler': 'main', 'storage': {'work_root': '/fixture/jobs'},
        'schedulers': {'main': {'executor': 'custom_adapter', 'handler': ['/fixture/custom-handler']}}}}}}
    assert validate_job_config(config)['targets']['local/main']['executor'] == 'custom_adapter'
    del config['execution']['platforms']['local']['schedulers']['main']['handler']
    with pytest.raises(ValueError, match='handler'):
        validate_job_config(config)


def test_scheduler_plugin_is_self_contained_and_core_has_no_tri_cli(tmp_path, install):
    import re
    import subprocess
    import sys
    from coragent_packaging.installer import install_compute

    with pytest.raises(SystemExit) as rejected:
        install_compute.parse_args(['verify-tri'])
    assert rejected.value.code == 2
    installed = _plugins.install_plugin(install.root, str(ROOT / 'packs/batch-schedulers'))
    plugin_root = Path(installed['path'])
    cli = plugin_root / 'scripts/verify_tri_nodes.py'
    result = subprocess.run([sys.executable, '-I', str(cli), '--help'],
                            cwd=tmp_path, text=True, capture_output=True, check=True)
    assert '--nodes' in result.stdout and '--package-root' in result.stdout
    assert not (ROOT / 'packaging/coragent_packaging/installer/verify_tri_nodes.py').exists()
    for document in plugin_root.rglob('*.md'):
        for target in re.findall(r'\]\(([^)]+)\)', document.read_text()):
            if '://' in target or target.startswith('#'):
                continue
            destination = (document.parent / target.split('#', 1)[0]).resolve()
            assert destination.is_relative_to(plugin_root), (document.name, target)
            assert destination.exists(), (document.name, target)
