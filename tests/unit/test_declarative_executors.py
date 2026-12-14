"""Installed external executors use generic preparation and ordinary Jobs."""

from research_agent.bootstrap.layout import paths as app_paths
import hashlib
import importlib.util
import json
from pathlib import Path
import time

import pytest

from research_agent.application.api import execute
from research_agent.application.executors import prepare, prepare_script
from research_agent.application.memory_context import read
from research_agent.artifacts.registry import manifests
from research_agent.application.job_state import execution
from tests.unit.test_job_recovery import workspace


def catalog(root, monkeypatch):
    root.mkdir()
    (root / "run.sh").write_text('cat "$1" > result.txt\n')
    resources = {"run.sh": "sha256:" + hashlib.sha256((root / "run.sh").read_bytes()).hexdigest()}
    declaration = {"schema_version": "coragent-execution/1", "name": "external", "version": "1",
        "executors": [{"id": "external.copy", "version": "3", "backend": "shell",
            "runtime": "native", "argv": ["{command}", "run.sh", "{input:data}", "{args}"],
            "inputs": {"data": "input.txt"}, "outputs": [{"path": "result.txt", "required": True, "min_bytes": 1}],
            "resources": resources}], "validators": [], "acceptance_profiles": []}
    declaration_path = root / "execution.json"
    declaration_path.write_text(json.dumps(declaration))
    (root / "package.json").write_text(json.dumps({"coragent": {"execution": ["execution.json"]}}))
    monkeypatch.setenv("CORAGENT_PACKAGE_ROOT", str(root))
    monkeypatch.setenv("CORAGENT_PLUGIN_DIRS", "")
    return declaration_path


def binding(path):
    text = '[execution]\nschema_version = 2\ndefault_platform="local"\n[execution.platforms.local]\ndefault_scheduler = "main"\nschedulers.main.executor = "qrun"\nschedulers.main.handler = ["qrun", "handler"]\ntransport = "local"\nstorage.work_root = "/fixture/qrun/jobs"\nsubmission = {resources = {cpus = 1, memory_mb = 512}}\n[execution.platforms.local.bindings.shell]\ncommand="/bin/sh"\n'
    path.write_text(text)
    return text


@pytest.mark.usefixtures("execution_target_fixture")
def test_external_native_executor_runs_without_core_changes_or_python_binding(tmp_path, monkeypatch):
    catalog(tmp_path / "catalog", monkeypatch)
    root = tmp_path / "workspace"
    root.mkdir()
    workspace(root)
    node = execute('research_create', root, {'goal':'Inspect the fixture output'})['node']
    config = tmp_path / "job.toml"
    binding(config)
    source = root / "data.txt"
    source.write_text("externally declared result\n")
    request = prepare(config, {'platform': 'local', 'scheduler_entry': 'main'}, "external.copy", "3", {"data": source})
    assert request["metadata"]["execution_argv"] == ["/bin/sh", "run.sh", "input.txt"]
    assert "python_binding" not in request["metadata"]
    assert not list((root/"operations/executions").glob("*.json"))
    path = root / "request.json"
    path.write_text(json.dumps(request))
    receipt = execute("job_start", root, {"node_id":node['id'], "request_file": str(path),
        "request_sha256": hashlib.sha256(path.read_bytes()).hexdigest()})
    for _ in range(200):
        status = execute("job_status", root, {"job_id": receipt["job_id"]})
        if status["state"] in {"succeeded", "failed"}:
            break
        time.sleep(.01)
    assert status["state"] == "succeeded"
    collected = execute("job_collect", root, {"job_id": receipt["job_id"]})
    assert collected["output_validation"]["complete"]
    assert (Path(receipt["cwd"]) / "result.txt").read_text() == source.read_text()
    assert execution(root, receipt["job_id"])["metadata"]["executor"] == {"id": "external.copy", "version": "3"}
    artifact = next(item for item in collected['artifacts']
                    if item['provenance']['source_path'].endswith('/result.txt'))
    content = execute('artifact_read', root, {'artifact_id':artifact['artifact_id']})
    assert content['content'] == source.read_text()
    record = collected['result_receipt']
    assert record['collection_state'] == 'complete'
    published = execute('research_result', root, {'node_id':node['id'],
        'conclusion':'The deterministic fixture copied the declared input.',
        'evidence_refs':[receipt['job_id'], record['receipt_id']],
        'files':[{'name':'result.txt', 'artifact_ref':artifact['artifact_id']}]})
    assert published['result_saved']
    assert published['result']['evidence_refs'] == [receipt['job_id'], record['receipt_id']]
    assert published['result']['files'][0]['artifact_ref'] == artifact['artifact_id']


def test_only_selected_binding_and_actual_input_content_change_work_identity(tmp_path, monkeypatch):
    catalog(tmp_path / "catalog", monkeypatch)
    config = tmp_path / "job.toml"
    original = binding(config)
    source = tmp_path / "data.txt"
    source.write_text("one")
    def request():
        return prepare(config, {'platform': 'local', 'scheduler_entry': 'main'}, "external.copy", "3", {"data": source})
    first = request()
    config.write_text(original + '\n[execution.platforms.other]\ndefault_scheduler = "main"\nschedulers.main.executor = "external"\ntransport="local"\nstorage.work_root="/tmp/other"\nschedulers.main.handler=["/bin/true"]\n[execution.platforms.other.bindings.other]\ncommand="/unrelated"\n')
    assert request() == first
    config.write_text(original.replace('/bin/sh', '/bin/bash'))
    assert request()["work_id"] != first["work_id"]
    config.write_text(original)
    source.write_text("two")
    assert request()["work_id"] != first["work_id"]


def test_previously_loaded_catalog_does_not_authorize_changed_executor_resources(tmp_path, monkeypatch):
    catalog(tmp_path / "catalog", monkeypatch)
    from research_agent.application.execution_catalog import installed_catalogs
    installed_catalogs()
    config = tmp_path / "job.toml"
    binding(config)
    source = tmp_path / "data.txt"
    source.write_text("input")
    (tmp_path / "catalog/run.sh").write_text("exit 23\n")
    with pytest.raises(ValueError, match="execution_resource_changed"):
        prepare(config, {'platform': 'local', 'scheduler_entry': 'main'}, "external.copy", "3", {"data": source})


def test_input_resolution_reuses_catalog_validation_only_within_one_operation(tmp_path, monkeypatch):
    from research_agent.application import execution_catalog
    from research_agent.application.execution import InputSourceResolver
    catalog(tmp_path / 'catalog', monkeypatch)
    original = execution_catalog.installed_catalogs
    calls = []
    def discover():
        calls.append(True)
        return original()
    monkeypatch.setattr(execution_catalog, 'installed_catalogs', discover)
    inputs = InputSourceResolver(tmp_path / 'workspace')
    source = tmp_path / 'catalog/run.sh'
    for _ in range(20):
        assert inputs.resolve(str(source)) == source
    assert len(calls) == 1
    source.write_text('exit 23\n')
    with pytest.raises(ValueError, match='execution_resource_changed'):
        InputSourceResolver(tmp_path / 'workspace').resolve(str(source))
    assert len(calls) == 2


@pytest.mark.parametrize('paths', [('data', 'data/input'), ('data/input', 'data'), ('data', 'data')])
def test_catalog_destination_index_rejects_duplicates_and_ancestors(paths):
    from research_agent.application.execution_catalog import _DestinationIndex, _destination
    destinations = _DestinationIndex()
    _destination(paths[0], destinations)
    with pytest.raises(ValueError, match='overlap'):
        _destination(paths[1], destinations)


def test_unregistered_version_or_undeclared_input_cannot_prepare(tmp_path, monkeypatch):
    catalog(tmp_path / "catalog", monkeypatch)
    config = tmp_path / "job.toml"
    binding(config)
    with pytest.raises(ValueError, match="executors_not_registered"):
        prepare(config, {'platform': 'local', 'scheduler_entry': 'main'}, "external.copy", "4", {})
    with pytest.raises(ValueError, match="executor_inputs_invalid"):
        prepare(config, {'platform': 'local', 'scheduler_entry': 'main'}, "external.copy", "3", {})


@pytest.mark.usefixtures("execution_target_fixture")
def test_prepared_native_entry_cannot_replace_its_bound_executable(tmp_path, monkeypatch):
    from research_agent.jobs.environment import guarded_command
    from research_agent.application.execution_environment import check_binding
    catalog(tmp_path / 'catalog', monkeypatch)
    config = tmp_path / 'job.toml'
    binding(config)
    source = tmp_path / 'input.txt'; source.write_text('input')
    request = prepare(config, {'platform': 'local', 'scheduler_entry': 'main'}, 'external.copy', '3', {'data': source})
    metadata = request['metadata']
    metadata['execution_argv'][0] = '/bin/false'
    request['command'], _ = guarded_command(metadata['execution_binding'], metadata['execution_argv'], metadata['execution_environment'])
    with pytest.raises(ValueError, match='executor_command_mismatch'):
        check_binding(request, probe=False)


@pytest.mark.usefixtures("execution_target_fixture")
@pytest.mark.parametrize('write_output', [True, False])
def test_task_specific_script_uses_explicit_binding_and_pinned_dependencies(tmp_path, monkeypatch, write_output):
    import os
    import tomllib
    settings = tomllib.loads(Path(os.environ['CORAGENT_JOB_CONFIG']).read_text())
    prefix = Path(settings['execution']['platforms']['local']['bindings']['structure']['python']['prefix'])
    # This dependency exists only in the selected target, not the control Python.
    site = next(prefix.glob('lib/python*/site-packages'))
    (site / 'target_only_analysis.py').write_text('def transform(text): return text.upper()\n')
    script = tmp_path / "analysis.py"
    script.write_text(
        "from pathlib import Path\nimport json, sys\nfrom target_only_analysis import transform\n"
        "result = json.dumps({'value': transform(Path('input.txt').read_text()), 'prefix': sys.prefix})\n"
        "print(result)\n" + ("Path('output.json').write_text(result)\n" if write_output else ""))
    source = tmp_path / "data.txt"
    source.write_text("new research method")
    request = prepare_script(os.environ["CORAGENT_JOB_CONFIG"], {'platform': 'local', 'scheduler_entry': 'main'}, "structure", script,
                             dependencies=[str(source) + "=input.txt"], collect=["output.json"])
    assert request["metadata"]["execution_binding"]["backend"] == "structure"
    assert "executor" not in request["metadata"]
    assert request["metadata"]["script"]["sha256"] == "sha256:" + hashlib.sha256(script.read_bytes()).hexdigest()
    root = tmp_path
    workspace(root)
    path = root / "request.json"
    path.write_text(json.dumps(request))
    receipt = execute("job_start", root, {"request_file": str(path),
        "request_sha256": hashlib.sha256(path.read_bytes()).hexdigest()})
    for _ in range(200):
        status = execute("job_status", root, {"job_id": receipt["job_id"]})
        if status["state"] in {"succeeded", "failed"}:
            break
        time.sleep(.01)
    assert status["state"] == "succeeded"
    expected = {'value': 'NEW RESEARCH METHOD', 'prefix': str(prefix)}
    assert json.loads((Path(receipt['cwd']) / 'logs/stdout.log').read_text()) == expected
    output = Path(receipt['cwd']) / 'output.json'
    assert output.exists() == write_output
    if write_output:
        assert json.loads(output.read_text()) == expected
    assert execute("job_collect", root, {"job_id": receipt["job_id"]})["output_validation"]["complete"] == write_output


@pytest.mark.usefixtures("execution_target_fixture")
def test_validator_on_remote_default_uses_remote_python_and_selected_resources(tmp_path, monkeypatch, mock_environment_probe):
    from research_agent.application.validators import prepare as prepare_validator
    from research_agent.application.evidence import dispatch as evidence
    workspace(tmp_path)
    root = tmp_path / "catalog"
    root.mkdir()
    script = root / "validator.py"
    script.write_text("raise RuntimeError('preparation never executes validators')\n")
    manifest = root / "execution.json"
    manifest.write_text(json.dumps({"schema_version": "coragent-execution/1", "name": "external", "version": "1", "executors": [], "acceptance_profiles": [],
        "validators": [{"id": "external.validator", "version": "1", "backend": "validation", "entry": "validator.py",
            "sha256": "sha256:" + hashlib.sha256(script.read_bytes()).hexdigest(),
            "input_contract": {"schema_version": "validator-input/1", "roles": [{"name": "input", "source": "registered_artifact"}]}}]}))
    (root / "package.json").write_text(json.dumps({"coragent": {"execution": ["execution.json"]}}))
    monkeypatch.setenv("CORAGENT_PACKAGE_ROOT", str(root))
    monkeypatch.setenv("CORAGENT_PLUGIN_DIRS", "")
    config = tmp_path / "job.toml"
    config.write_text('[execution]\nschema_version = 2\ndefault_platform="cluster"\n[execution.platforms.cluster]\ndefault_scheduler = "main"\nschedulers.main.executor = "external"\ntransport="ssh"\nschedulers.main.handler=["/bin/true"]\nssh_host="fixture"\nstorage.work_root="/scratch/jobs"\n[execution.platforms.cluster.schedulers.main.submission]\nqueue="science"\n[execution.platforms.cluster.schedulers.main.submission.resources]\ncpus=3\n[execution.platforms.cluster.bindings.validation]\n[execution.platforms.cluster.bindings.validation.python]\nmanager="conda"\nconda_executable="/cluster/conda/bin/conda"\nprefix="/cluster/validation"\nlock_ref="/cluster/validation.lock"\n[execution.platforms.local]\ndefault_scheduler = "main"\nschedulers.main.executor = "qrun"\nschedulers.main.handler = ["qrun", "handler"]\ntransport = "local"\nstorage.work_root = "/fixture/qrun/jobs"\nsubmission = {resources = {cpus = 1, memory_mb = 512}}\n')
    artifact = evidence("create", {"workspace_root": str(tmp_path), "content": "registered input"})
    params = {"validator_id": "external.validator", "validator_version": "1", "input_artifact_ids": [artifact["artifact_id"]]}
    request = prepare_validator(tmp_path, params)
    assert request["execution_target"] == {'platform': 'cluster', 'scheduler_entry': 'main'}
    assert "/cluster/conda/bin/conda" in request["command"]
    assert "/cluster/validation" in request["command"]
    assert request["metadata"]["resources"] == {"cpus": 3}
    assert request["metadata"]["queue"] == "science"
    allocated = prepare_validator(tmp_path, {**params, 'submission': {'resources': {'cpus': 12, 'memory_mb': 16384}}})
    assert allocated['metadata']['resources'] == {'cpus': 12, 'memory_mb': 16384}
    assert 'submission' not in allocated
    from research_agent.application.execution_environment import check_binding
    check_binding(allocated, probe=False)
    with pytest.raises(ValueError, match="executor_binding_missing"):
        prepare_validator(tmp_path, {**params, "execution_target": {'platform': 'local', 'scheduler_entry': 'main'}})


@pytest.mark.usefixtures("execution_target_fixture")
@pytest.mark.parametrize("kind", ["seed", "path-candidates", "generic-path-candidates"])
def test_structure_generation_collects_every_output_with_binding_and_attempt(tmp_path, kind):
    import os
    from tests.unit.test_chemical_path_execution import SPEC
    from research_agent.application.evidence import dispatch as evidence
    workspace(tmp_path)
    inputs, refs = {}, []
    if kind == "seed":
        arguments = ["--smiles", "O", "--charge", "0", "--multiplicity", "1"]
        expected = "results/seeds/seed-1.xyz"
    else:
        from tests.unit.test_generic_path_preparation import RING_OPENING
        spec = tmp_path / "input.json"
        spec.write_text(json.dumps(RING_OPENING if kind == "generic-path-candidates" else SPEC))
        registered = evidence("register", {"workspace_root": str(tmp_path), "path": str(spec)})
        inputs, refs = {"spec": spec}, [registered["artifact_id"]]
        arguments = ["--enumerate-stereo", "--conformers", "1"]
        expected = "results/candidate-1-1/ts.gjf"
    request = prepare(os.environ["CORAGENT_JOB_CONFIG"], {'platform': 'local', 'scheduler_entry': 'main'}, "chemical." + kind.removeprefix("generic-"), "1", inputs, arguments, input_artifact_ids=refs)
    path = tmp_path / "request.json"
    path.write_text(json.dumps(request))
    receipt = execute("job_start", tmp_path, {"request_file": str(path),
        "request_sha256": hashlib.sha256(path.read_bytes()).hexdigest()})
    for _ in range(400):
        status = execute("job_status", tmp_path, {"job_id": receipt["job_id"]})
        if status["state"] in {"succeeded", "failed"}:
            break
        time.sleep(.01)
    assert status["state"] == "succeeded", (Path(receipt["cwd"]) / "logs/stderr.log").read_text()
    collected = execute("job_collect", tmp_path, {"job_id": receipt["job_id"]})
    assert collected["output_validation"]["complete"]
    artifact = next(row for row in collected["artifacts"] if row["provenance"]["source_path"].endswith(expected))
    assert artifact["provenance"]["job_id"] == receipt["job_id"]
    state = {"artifacts": list(manifests(tmp_path))}
    row = next(row for row in state["artifacts"] if row["artifact_id"] == artifact["artifact_id"])
    assert row["input_artifact_ids"] == refs
    assert execution(tmp_path, receipt["job_id"])["metadata"]["execution_binding"]["backend"] == "structure"


def test_recursive_collection_rejects_escape_and_empty_required_directory(tmp_path):
    from research_agent.jobs.outputs import collect_outputs
    root = tmp_path / "job"
    (root / "results").mkdir(parents=True)
    declaration = [{"path": "results", "recursive": True, "required": True}]
    _, validation = collect_outputs(root, declaration)
    assert not validation["complete"]
    outside = tmp_path / "outside.txt"
    outside.write_text("outside")
    (root / "results/link.txt").symlink_to(outside)
    with pytest.raises(ValueError, match="symlink"):
        collect_outputs(root, declaration)


def test_one_executor_resolves_explicit_local_and_remote_targets(tmp_path, monkeypatch):
    from research_agent.jobs.config_contract import binding_digest
    def probe(settings, selected, requirements):
        command = selected['binding']['command']
        observation = {'files': {'executable': {'path': command if isinstance(command, str) else command[0], 'sha256': 'sha256:' + 'a' * 64}}}
        return {'schema_version': 'job-environment/1', 'requirements': requirements,
                'observation': observation, 'sha256': binding_digest(observation)}
    monkeypatch.setattr('research_agent.application.executors.probe_binding', probe)
    catalog(tmp_path / 'catalog', monkeypatch)
    config = tmp_path / 'job.toml'
    config.write_text('[execution]\nschema_version = 2\ndefault_platform="local"\n[execution.platforms.local]\ndefault_scheduler = "main"\nschedulers.main.executor = "qrun"\nschedulers.main.handler = ["qrun", "handler"]\ntransport = "local"\nstorage.work_root = "/fixture/qrun/jobs"\nsubmission = {resources = {cpus = 1, memory_mb = 512}}\n[execution.platforms.local.bindings.shell]\ncommand="/bin/sh"\n[execution.platforms.cluster]\ndefault_scheduler = "main"\nschedulers.main.executor = "external"\ntransport="ssh"\nschedulers.main.handler=["/bin/true"]\nssh_host="fixture"\nstorage.work_root="/scratch/jobs"\n[execution.platforms.cluster.schedulers.main.submission]\nqueue="science"\n[execution.platforms.cluster.bindings.shell]\ncommand="/cluster/bin/sh"\n[execution.platforms.empty]\ndefault_scheduler = "main"\nschedulers.main.executor = "external"\ntransport="local"\nstorage.work_root="/scratch/empty"\nschedulers.main.handler=["/bin/true"]\n')
    source = tmp_path / 'input.txt'
    source.write_text('same scientific input')
    local = prepare(config, {'platform': 'local', 'scheduler_entry': 'main'}, 'external.copy', '3', {'data': source})
    remote = prepare(config, {'platform': 'cluster', 'scheduler_entry': 'main'}, 'external.copy', '3', {'data': source})
    assert local['metadata']['executor'] == remote['metadata']['executor']
    assert local['metadata']['resources_sha256'] == remote['metadata']['resources_sha256']
    assert local['metadata']['execution_argv'][0] == '/bin/sh'
    assert remote['metadata']['execution_argv'][0] == '/cluster/bin/sh'
    assert remote['metadata']['queue'] == 'science'
    assert remote['execution_target'] == {'platform': 'cluster', 'scheduler_entry': 'main'} and local['execution_target'] == {'platform': 'local', 'scheduler_entry': 'main'}
    assert remote['work_id'] != local['work_id']
    with pytest.raises(ValueError, match='executor_binding_missing'):
        prepare(config, {'platform': 'empty', 'scheduler_entry': 'main'}, 'external.copy', '3', {'data': source})


def test_readiness_distinguishes_shared_backend_configuration_from_verification(tmp_path, monkeypatch):
    from research_agent.application.execution_catalog import installed_catalogs
    from research_agent.application.environment_check import check_environments
    from research_agent.jobs.config_contract import load_job_config
    import copy
    path = catalog(tmp_path / 'catalog', monkeypatch)
    declaration = json.loads(path.read_text())
    second = copy.deepcopy(declaration['executors'][0])
    second['id'] = 'external.other'
    declaration['executors'].append(second)
    path.write_text(json.dumps(declaration))
    config = tmp_path / 'job.toml'
    config.write_text(binding(config) + '\n[execution.platforms.empty]\ndefault_scheduler = "main"\nschedulers.main.executor = "external"\ntransport="local"\nstorage.work_root="/tmp/empty"\nschedulers.main.handler=["/bin/true"]\n')
    monkeypatch.setattr('research_agent.application.environment_check.probe_binding',
                        lambda *args: pytest.fail('configuration-only check must not contact a target'))
    result = check_environments(load_job_config(config), catalogs=installed_catalogs(), probe=False)
    assert len(result['local/main']) == 2
    assert all(row['status'] == 'configuration_validated' for row in result['local/main'].values())
    assert all(row['environment_evidence'] is None for row in result['local/main'].values())
    assert all(row['status'] == 'not_configured' for row in result['empty/main'].values())


@pytest.mark.usefixtures("execution_target_fixture")
@pytest.mark.skipif(importlib.util.find_spec('numpy') is None or importlib.util.find_spec('rdkit') is None,
                    reason='fixture environment lacks structure-analysis dependencies')
def test_installed_resolver_is_used_by_an_isolated_name_resolution_job(tmp_path, monkeypatch):
    import os
    import threading
    import tomllib
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from types import SimpleNamespace
    from coragent_packaging.installer import install_wizard as wizard

    requests = []
    class Resolver(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            body = json.dumps({'status': 'SUCCESS', 'smiles': 'CCO'}).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        def log_message(self, *_args):
            pass

    with ThreadingHTTPServer(('127.0.0.1', 0), Resolver) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            root = tmp_path / 'install'
            layout = app_paths(root).initialize()
            from coragent_packaging.installer._plugins import install_plugin
            install_plugin(root, 'chemical')
            job, resolver = layout.job_config, layout.generated / 'plugins/chemical/name-resolver.toml'
            settings = tomllib.loads(Path(os.environ['CORAGENT_JOB_CONFIG']).read_text())
            local = settings['execution']['platforms']['local']
            local['bindings'] = {'structure': local['bindings']['structure']}
            local['bindings']['structure']['environment'] = {'CORAGENT_NAME_RESOLVER_CONFIG': str(resolver)}
            layout.configuration.update(execution=settings['execution'], plugins={'chemical': {'name_resolver': {
                'default_resolver': 'opsin', 'backends': {'opsin': {
                    'cache': False, 'endpoint': f'http://127.0.0.1:{server.server_port}/opsin'}}}}})
            wizard.configure_backend_configs(SimpleNamespace(install_root=str(root)))
            monkeypatch.setenv('CORAGENT_JOB_CONFIG', str(job))
            # Ambient Host configuration must not substitute for the installed binding.
            monkeypatch.setenv('CORAGENT_NAME_RESOLVER_CONFIG', str(tmp_path/'absent.toml'))
            request = prepare(job, {'platform': 'local', 'scheduler_entry': 'main'}, 'chemical.resolve', '1', {}, ['--name', 'ethanol'])
            assert request['environment']['CORAGENT_NAME_RESOLVER_CONFIG'] == str(resolver)
            work = tmp_path / 'workspace'
            workspace(work)
            path = work / 'request.json'
            path.write_text(json.dumps(request))
            receipt = execute('job_start', work, {'request_file': str(path),
                'request_sha256': hashlib.sha256(path.read_bytes()).hexdigest()})
            try:
                for _ in range(250):
                    status = execute('job_status', work, {'job_id': receipt['job_id']})
                    if status['state'] in {'succeeded', 'failed'}:
                        break
                    time.sleep(.02)
                assert status['state'] == 'succeeded'
                assert execute('job_collect', work, {'job_id': receipt['job_id']})['output_validation']['complete']
                result = json.loads((Path(receipt['cwd'])/'results/resolve.json').read_text())
                assert result['data']['status'] == 'resolved'
                assert result['data']['candidates'][0]['formula'] == 'C2H6O'
                assert requests == ['/opsin/ethanol.json']
            finally:
                execute('job_cancel', work, {'job_id': receipt['job_id']})
        finally:
            server.shutdown()
            thread.join(timeout=5)


@pytest.mark.usefixtures("execution_target_fixture")
@pytest.mark.skipif(importlib.util.find_spec('numpy') is None or importlib.util.find_spec('rdkit') is None,
                    reason='fixture environment lacks structure-analysis dependencies')
def test_name_lookup_fallback_candidates_and_geometry_run_as_managed_jobs(tmp_path):
    import os
    workspace(tmp_path)
    config = os.environ['CORAGENT_JOB_CONFIG']

    def run(executor, inputs, arguments=()):
        request = prepare(config, {'platform': 'local', 'scheduler_entry': 'main'}, executor, '1', inputs, arguments)
        path = tmp_path / (executor + '.request.json')
        path.write_text(json.dumps(request))
        receipt = execute('job_start', tmp_path, {'request_file': str(path),
            'request_sha256': hashlib.sha256(path.read_bytes()).hexdigest()})
        try:
            for _ in range(250):
                status = execute('job_status', tmp_path, {'job_id': receipt['job_id']})
                if status['state'] in {'succeeded', 'failed'}:
                    break
                time.sleep(.02)
            assert status['state'] == 'succeeded'
            collected = execute('job_collect', tmp_path, {'job_id': receipt['job_id']})
            assert collected['output_validation']['complete']
            return request, receipt, collected
        finally:
            execute('job_cancel', tmp_path, {'job_id': receipt['job_id']})

    # The fixture has no resolver binding; the isolated Job reports a next step.
    _, lookup, _ = run('chemical.resolve', {}, ['--name', 'ethanol'])
    lookup_file = Path(lookup['cwd'])/'results/resolve.json'
    original_lookup = lookup_file.read_bytes()
    assert json.loads(original_lookup)['data']['next_step'] == 'infer_candidates'
    candidates = tmp_path/'proposals.json'
    candidates.write_text(json.dumps({'name': 'ethanol', 'lookup_ref': lookup['job_id'],
        'candidates': [{'source': 'llm', 'smiles': 'CCO', 'reason': 'Two-carbon alcohol.',
                        'charge': 0, 'multiplicity': 1}]}))
    request, proposed, _ = run('chemical.resolve-candidates', {'candidates': candidates})
    assert request['metadata']['input_roles']['candidates']['sha256'] == 'sha256:' + hashlib.sha256(candidates.read_bytes()).hexdigest()
    result = json.loads((Path(proposed['cwd'])/'results/resolve.json').read_text())
    assert result['data']['status'] == 'resolved'
    assert result['data']['next_step'] == 'prepare_geometry'
    row = result['data']['candidates'][0]
    assert row['source'] == 'llm'
    _, seeded, _ = run('chemical.seed', {}, ['--smiles', row['canonical_smiles'],
        '--charge', str(row['charge']), '--multiplicity', str(row['multiplicity'])])
    xyz = Path(seeded['cwd'])/'results/seeds/seed-1.xyz'
    assert xyz.read_text().splitlines()[0] == '9'
    assert lookup_file.read_bytes() == original_lookup
    assert execution(tmp_path, proposed['job_id'])['metadata']['executor']['id'] == 'chemical.resolve-candidates'
    assert any(a['provenance'].get('job_id') == seeded['job_id'] for a in manifests(tmp_path))
