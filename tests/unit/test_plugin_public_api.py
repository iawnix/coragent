"""Public optional plugin commands obey revision pinning and JSON contracts."""
import json
from pathlib import Path
import pytest
from coragent_packaging.installer import _plugins
from research_agent.foundation.plugin_manifest import portable_manifest
from research_agent.foundation.plugin_sessions import bind_session
from research_agent.public.plugins import invoke_plugin_command, resolve_command, PluginCommandError
from tests.unit.test_plugin_lifecycle import inventory


def source_at(root, version, program=None):
    root.mkdir(exist_ok=True)
    (root/'command.py').write_text(program or f'import json,sys; json.load(sys.stdin); print(json.dumps({{"version": "{version}"}}))')
    (root/'plugin.json').write_text(json.dumps(portable_manifest('public-fixture',version=version,
        commands={'service_v1':{'command':['{python}','{plugin}/command.py']}})))
    inventory(root)


def test_public_command_uses_session_revision_after_update_and_removal(tmp_path,monkeypatch):
    install=tmp_path/'installation';source=tmp_path/'source';session=tmp_path/'session';session.mkdir()
    monkeypatch.setenv('CORAGENT_INSTALL_ROOT',str(install))
    monkeypatch.delenv('CORAGENT_PLUGIN_DIRS',raising=False)
    monkeypatch.delenv('CORAGENT_SESSION_PLUGIN_LOCK',raising=False)
    source_at(source,'1.0.0');_plugins.install_plugin(install,str(source))
    _,_,binding=bind_session(session,'session','workspace')
    source_at(source,'2.0.0');_plugins.install_plugin(install,str(source))
    assert invoke_plugin_command('public-fixture','service_v1',{},workspace=tmp_path)['version']=='2.0.0'
    monkeypatch.setenv('CORAGENT_SESSION_PLUGIN_LOCK',str(binding))
    _plugins.remove_plugin(install,'public-fixture')
    assert invoke_plugin_command('public-fixture','service_v1',{},workspace=tmp_path)['version']=='1.0.0'
    with pytest.raises(ValueError,match='unavailable'):
        resolve_command('public-fixture','service_v2')


def test_public_command_preserves_failure_receipt_without_retry(tmp_path,monkeypatch):
    source=tmp_path/'source'
    source_at(source,'1.0.0','''import json,sys
from pathlib import Path
json.load(sys.stdin)
p=Path('calls');p.write_text(p.read_text()+'x' if p.exists() else 'x')
print(json.dumps({'ok':False,'state':'unknown','retry_disposition':'reconcile','receipt_ref':'artifacts/receipt.json','error':{'code':'UNCERTAIN','message':'fixture uncertain'}}))
raise SystemExit(2)
''')
    monkeypatch.setenv('CORAGENT_PLUGIN_DIRS',str(source))
    monkeypatch.delenv('CORAGENT_SESSION_PLUGIN_LOCK',raising=False)
    with pytest.raises(PluginCommandError) as failure:
        invoke_plugin_command('public-fixture','service_v1',{},workspace=tmp_path)
    assert failure.value.payload['receipt_ref']=='artifacts/receipt.json'
    assert failure.value.payload['retry_disposition']=='reconcile'
    assert (tmp_path/'calls').read_text()=='x'


def test_public_command_scrubs_host_secrets_and_bounds_stdout(tmp_path, monkeypatch):
    source = tmp_path / 'source'
    source_at(source, '1.0.0', '''import json, os, sys
req = json.load(sys.stdin)
if req.get('flood'):
    sys.stdout.write('x' * (1024 * 1024 + 4096))
    sys.stdout.flush()
    raise SystemExit(0)
print(json.dumps({
    'has_openai': 'OPENAI_API_KEY' in os.environ,
    'has_aws': 'AWS_SECRET_ACCESS_KEY' in os.environ,
    'has_ld': 'LD_PRELOAD' in os.environ,
    'has_py_no_user': os.environ.get('PYTHONNOUSERSITE') == '1',
}))
''')
    monkeypatch.setenv('CORAGENT_PLUGIN_DIRS', str(source))
    monkeypatch.delenv('CORAGENT_SESSION_PLUGIN_LOCK', raising=False)
    monkeypatch.setenv('OPENAI_API_KEY', 'sk-host-secret')
    monkeypatch.setenv('AWS_SECRET_ACCESS_KEY', 'aws-host-secret')
    monkeypatch.setenv('LD_PRELOAD', '/tmp/evil.so')

    result = invoke_plugin_command('public-fixture', 'service_v1', {}, workspace=tmp_path)
    assert result == {'has_openai': False, 'has_aws': False, 'has_ld': False, 'has_py_no_user': True}

    with pytest.raises(PluginCommandError) as overflow:
        invoke_plugin_command('public-fixture', 'service_v1', {'flood': True}, workspace=tmp_path)
    assert overflow.value.payload['error']['code'] == 'PLUGIN_COMMAND_RESULT_LIMIT'
    assert overflow.value.payload['retry_disposition'] == 'reconcile_only'


def test_public_execution_toml_bytes_and_acceptance_source_import():
    import subprocess, sys, tomllib
    from research_agent.public.execution import _toml_bytes
    with pytest.raises(ValueError, match='null'):
        _toml_bytes({'a': [None]})
    rendered = _toml_bytes({'items': [{'name': 'a'}, {'name': 'b'}]}).decode('utf-8')
    assert tomllib.loads(rendered) == {'items': [{'name': 'a'}, {'name': 'b'}]}
    repo_root = Path(__file__).resolve().parents[2]
    script = repo_root / 'packaging/coragent_packaging/installer/acceptance.py'
    proc = subprocess.run(
        [sys.executable, '-B', '-c',
         f'import sys; sys.path.insert(0, {str(repo_root / "packaging")!r}); sys.path.insert(0, {str(repo_root / "backend/src")!r}); '
         f'import coragent_packaging.installer.acceptance as a; assert callable(a.accept_jobs)'],
        env={'PATH': '/usr/bin:/bin', 'PYTHONNOUSERSITE': '1'},
        capture_output=True, text=True, check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert script.is_file()


def test_public_api_exports_and_domain_neutrality(tmp_path):
    import inspect
    import research_agent.public as public_root
    import research_agent.public.execution as public_execution
    import research_agent.public.plugins as public_plugins

    assert public_root.API_VERSION == 1
    assert tuple(public_root.__all__) == ('API_VERSION', 'record_delivery_evidence')
    assert tuple(public_plugins.__all__) == ('PluginCommandError', 'resolve_command', 'invoke_plugin_command')
    assert tuple(public_execution.__all__) == ('settings_from_config', 'resolve_target', 'accept', 'verify_nodes')
    assert inspect.signature(public_root.record_delivery_evidence).parameters['title'].default == 'External delivery'

    cfg = tmp_path / 'job.toml'
    cfg.write_text(
        "[execution]\nschema_version = 2\ndefault_platform = 'local'\n"
        "[execution.platforms.local]\ndefault_scheduler = 'main'\ntransport = 'local'\n"
        f"storage.work_root = {json.dumps(str(tmp_path))}\n"
        "schedulers.main.executor = 'custom_sched'\nschedulers.main.handler = ['custom', 'handler']\n"
        "submission = {resources = {cpus = 1, memory_mb = 512}}\n",
        encoding='utf-8',
    )
    with pytest.raises(ValueError, match='executor=other_sched'):
        public_execution.verify_nodes(
            cfg, tmp_path, tmp_path / 'out', 'local/main', ['n1'], 10,
            node_env_var='CORAGENT_NODE_TARGET', expected_executor='other_sched',
        )
    with pytest.raises(ValueError, match='node_env_var'):
        public_execution.verify_nodes(
            cfg, tmp_path, tmp_path / 'out', 'local/main', ['n1'], 10,
            node_env_var='bad-env', expected_executor='custom_sched',
        )
