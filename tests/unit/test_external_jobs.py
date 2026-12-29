
from tests.support.platforms import execution_config
from dataclasses import replace
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import time

import pytest
from jsonschema import Draft202012Validator

from research_agent.jobs import JobOutput, JobSpec, JobState, JobManager, platforms_from_config
from research_agent.jobs.config_contract import job_config_schema, validate_job_config, resolve_submission, validate_catalog_bindings
from research_agent.jobs.external import ExternalJobPlatform


ROOT = Path(__file__).resolve().parents[2]
HANDLER = ROOT / "packs/batch-schedulers/scripts/tri.py"


@pytest.fixture
def queue(tmp_path):
    state = tmp_path / "queue"
    state.mkdir()
    executable = state / "cli"
    executable.write_text("#!" + sys.executable + "\n" + (Path(__file__).with_name("external_queue_fixture.py")).read_text())
    executable.chmod(0o700)
    (state / "tri").symlink_to(executable)
    shared = tmp_path / "shared files"
    shared.mkdir()
    config = {'executor': 'tri', 'transport': 'local', 'work_root': str(shared), 'cluster_name': 'compute',
              'handler': [sys.executable, str(HANDLER)],
              'handler_environment': {'QUEUE_FIXTURE_ROOT': str(state), 'CORAGENT_TRI': str(state / 'tri')}}
    return config, state


def spec(tmp_path, command=None, **kw):
    cwd = tmp_path / "controller"
    cwd.mkdir(exist_ok=True)
    return JobSpec(command=command or ("/bin/sh", "-c", "cat input.txt > result.txt"), cwd=cwd,
                   job_id="job_1", **kw)


def tasks(state):
    return json.loads((state / "tasks.json").read_text())


def update_task(queue_dir, **fields):
    records = tasks(queue_dir)
    records[0].update(fields)
    (queue_dir / "tasks.json").write_text(json.dumps(records))


def finish(state, env=None):
    task = tasks(state)[0]
    result = subprocess.run(task["command"], cwd=task["cwd"], env={**os.environ, **(env or {})})
    timeout_path = Path(task["cwd"]) / "status.state"
    native_state = "timed_out" if timeout_path.exists() else "done" if result.returncode == 0 else "fail"
    update_task(state, state=native_state, exit_code=result.returncode, finished_at="now", lease_id=None)


def test_queue_lifecycle_uses_shared_files_without_ssh(queue, tmp_path):
    config, state = queue
    request = spec(tmp_path, outputs=(JobOutput("result.txt", required=True),),
                   metadata={"resources": {"cpus": 2, "memory_mb": 128, "gpus": 1}})
    (request.cwd / "input.txt").write_text("computed from declared input")
    receipt = ExternalJobPlatform(config).start(request)
    platform = ExternalJobPlatform(config)  # Controller restart, no Popen handle.
    assert platform.status(receipt).state == JobState.QUEUED
    with pytest.raises(RuntimeError, match="not complete"):
        platform.collect(receipt)
    finish(state)
    result = platform.collect(receipt)
    assert result["status"]["state"] == JobState.SUCCEEDED
    assert result["output_validation"]["complete"]
    assert (request.cwd / "result.txt").read_text() == "computed from declared input"
    assert len(tasks(state)) == 1
    assert "--gpu" in tasks(state)[0]["arguments"]
    (state / "invalid-status").touch()
    assert platform.status(receipt).state == JobState.SUCCEEDED  # Durable terminal receipt.


def test_disabled_scheduler_cannot_submit_but_recovers_existing_receipt(queue, tmp_path, monkeypatch):
    from coragent_packaging.installer import _plugins
    config, state = queue
    root = tmp_path / 'installation'
    monkeypatch.setenv('CORAGENT_INSTALL_ROOT', str(root))
    monkeypatch.delenv('CORAGENT_PLUGIN_DIRS', raising=False)
    _plugins.install_plugin(root, str(ROOT / 'packs/batch-schedulers'))
    config = {**config, 'adapter': 'batch-schedulers.tri'}
    config.pop('handler')
    platform = ExternalJobPlatform(config)
    request = spec(tmp_path, outputs=(JobOutput('result.txt', required=True),),
                   metadata={'resources': {'cpus': 1, 'memory_mb': 128}})
    (request.cwd / 'input.txt').write_text('original request')
    receipt = platform.start(request)
    frozen = json.loads(json.dumps(platform.config))
    _plugins.remove_plugin(root, 'batch-schedulers')
    restored = ExternalJobPlatform(frozen)
    assert restored.status(receipt).state == JobState.QUEUED
    with pytest.raises(ValueError, match='no longer enabled'):
        restored.start(request)
    finish(state)
    assert restored.collect(receipt)['output_validation']['complete']
    assert (request.cwd / 'result.txt').read_text() == 'original request'


@pytest.mark.parametrize('fields', [{'id': 99}, {'external_id': 'another-workflow'}])
def test_status_and_cancel_refuse_replaced_task_identity(queue, tmp_path, fields):
    config, state = queue
    platform = ExternalJobPlatform(config)
    receipt = platform.start(spec(tmp_path, command=('/bin/true',)))
    (state / 'response-overrides.json').write_text(json.dumps({'tri_stat': fields}))
    status = platform.status(receipt)
    assert status.state == JobState.UNKNOWN
    assert status.diagnostics['handler_error']['code'] == 'task_identity_mismatch'
    assert platform.cancel(receipt).state == JobState.UNKNOWN
    assert not (state / 'cancel-called').exists()
    assert tasks(state)[0]['state'] == 'wait'


def test_submission_and_recovery_verify_external_identity(queue, tmp_path):
    from research_agent.jobs.external import ExternalHandlerError
    config, state = queue
    platform = ExternalJobPlatform(config)
    request = spec(tmp_path, command=('/bin/true',))
    (state / 'response-overrides.json').write_text(json.dumps({
        name: {'external_id': 'wrong-workflow'} for name in ('tri_sub', 'tri_stat')}))
    with pytest.raises(ExternalHandlerError) as error:
        platform.start(request)
    assert error.value.details['action_outcome'] == 'unknown'
    with pytest.raises(ExternalHandlerError, match='task_identity_mismatch'):
        platform.recover_receipt(request.job_id, request.cwd)
    assert len(tasks(state)) == 1
    assert not (request.cwd / 'receipt.json').exists()


@pytest.mark.parametrize('code,retryable', [('request_id_reused', False), ('external_id_conflict', False), ('request_failed', True)])
def test_native_errors_preserve_ambiguity_and_retryability(queue, tmp_path, code, retryable):
    from research_agent.jobs.external import ExternalHandlerError
    config, state = queue
    (state / 'submit-error.json').write_text(json.dumps({'code': code, 'message': 'fixture error', 'retryable': retryable}))
    with pytest.raises(ExternalHandlerError) as error:
        ExternalJobPlatform(config).start(spec(tmp_path, command=('/bin/true',)))
    assert error.value.details == {'code': code, 'message': 'tri sub: fixture error',
                                  'retryable': retryable, 'action_outcome': 'unknown'}


def test_tri_permission_denied_submit_is_not_submitted(queue, tmp_path, monkeypatch):
    from research_agent.application.execution import dispatch
    root, request, state = application_queue(queue, tmp_path, monkeypatch)
    (state / 'submit-error.json').write_text(json.dumps({'code': 'permission_denied', 'message': 'account disabled', 'retryable': False}))
    receipt = dispatch('start', request)
    assert receipt['state'] == 'failed'
    assert receipt['action_outcome'] == 'not_submitted'
    assert receipt['metadata']['scheduler_id'] is None
    assert receipt['metadata']['submission_error']['code'] == 'permission_denied'
    assert receipt['metadata']['submission_error']['message'] == 'tri sub: account disabled'
    status = dispatch('status', {'workspace_root': str(root), 'job_id': receipt['job_id']})
    assert status['state'] == 'failed'


@pytest.mark.parametrize('native_state', ['unknown', 'cancel'])
def test_tri_recovery_pending_remains_unknown_and_unfinished(queue, tmp_path, native_state):
    config, state = queue
    platform = ExternalJobPlatform(config)
    receipt = platform.start(spec(tmp_path, command=('/bin/true',)))
    update_task(state, state=native_state, started_at='earlier', finished_at=None,
                lease_id='lease-1', lease_expires_at='1700000000',
                recovery_pending=True, cancel_confirmed=False)
    status = platform.status(receipt)
    assert status.state == JobState.UNKNOWN
    assert status.diagnostics['recovery_pending'] is True
    assert status.diagnostics['lease_expires_at'] == '1700000000'
    assert status.diagnostics['owner'] == 'fixture'
    assert not (Path(receipt.cwd) / 'status.json').exists()
    with pytest.raises(RuntimeError, match='not complete'):
        platform.collect(receipt)


def test_tri_legacy_commands_cannot_supply_a_scheduler(tmp_path):
    # Even executable legacy overrides cannot satisfy the unified CLI probe.
    legacy = tmp_path / 'legacy'
    legacy.write_text('#!/bin/sh\nexit 99\n')
    legacy.chmod(0o700)
    env = {**os.environ, 'PATH': str(tmp_path),
           **{'CORAGENT_TRI_' + name: str(legacy) for name in ('SUB', 'STAT', 'DEL')}}
    env.pop('CORAGENT_TRI', None)
    result = subprocess.run([sys.executable, '-I', str(HANDLER)],
        input=json.dumps({'schema_version': 'coragent-external-job/1', 'action': 'probe'}),
        text=True, capture_output=True, env=env, check=True)
    assert json.loads(result.stdout) == {'schema_version': 'coragent-external-job/1',
                                        'available': False, 'error': 'missing command: tri'}


def application_queue(queue, tmp_path, monkeypatch, file_mode='staged'):
    from tests.unit.test_job_recovery import workspace
    from coragent_packaging.installer._job_install import toml_bytes
    config, state = queue
    config = {**config, 'file_mode': file_mode, 'submission': {'queue_wait_seconds': 60}}
    path = tmp_path / 'external.toml'
    path.write_bytes(toml_bytes({'execution': execution_config('compute', {'compute': config})}))
    monkeypatch.setenv('CORAGENT_JOB_CONFIG', str(path))
    root = (Path(config['work_root']) if file_mode == 'shared' else tmp_path) / 'research'
    workspace(root)
    request = {'workspace_root': str(root), 'request_id': 'external-check', 'session_id': 'fixture', 'command': ['/bin/true']}
    return root, request, state


@pytest.mark.parametrize('file_mode', ['staged', 'shared'])
def test_rejected_submission_is_durable_failed_job_without_scheduler_retries(queue, tmp_path, monkeypatch, file_mode):
    from research_agent.application.execution import dispatch, _JOB_MANAGERS
    from research_agent.application.job_manager import command
    root, request, state = application_queue(queue, tmp_path, monkeypatch, file_mode)
    (state / 'submit-error.json').write_text(json.dumps({'code': 'invalid_request', 'message': 'invalid resources', 'retryable': False}))
    first = dispatch('start', request)
    assert first['state'] == 'failed'
    assert first['action_outcome'] == 'not_submitted'
    assert first['metadata']['scheduler_id'] is None
    schema = json.loads((ROOT / 'contracts/commands/results.json').read_text())['definitions']['JobReceipt']
    Draft202012Validator(schema).validate(first)
    _JOB_MANAGERS.clear()
    assert dispatch('start', request) == first
    selector = {'workspace_root': str(root), 'job_id': first['job_id']}
    for action in ('status', 'reconcile', 'cancel'):
        assert dispatch(action, selector)['state'] == 'failed'
    assert not command(root, 'tick', {})['registration_errors']
    deliveries = command(root, 'pending', {})['deliveries']
    assert len(deliveries) == 1
    assert command(root, 'event', {'event_id': deliveries[0]['event_id']})['state'] == 'failed'
    assert dispatch('collect', selector)['status']['state'] == 'failed'
    assert not (state / 'tasks.json').exists()
    assert not (state / 'cancel-called').exists()


def test_rejection_recovers_after_receipt_write_failure(queue, tmp_path, monkeypatch):
    config, state = queue
    (state / 'submit-error.json').write_text(json.dumps({'code': 'invalid_request', 'message': 'invalid resources', 'retryable': False}))
    platform = ExternalJobPlatform(config)
    request = spec(tmp_path, command=('/bin/true',))
    monkeypatch.setattr(platform, '_receipt', lambda *args: (_ for _ in ()).throw(OSError('fixture disk error')))
    with pytest.raises(OSError):
        platform.start(request)
    restored = ExternalJobPlatform(config)
    receipt = restored.recover_receipt(request.job_id, request.cwd)
    assert restored.status(receipt).state == JobState.FAILED
    assert not (state / 'tasks.json').exists()


def test_real_handler_queue_age_wakes_monitor_once_and_reports_allocation(queue, tmp_path, monkeypatch):
    from research_agent.application.execution import dispatch
    from research_agent.application.job_manager import command
    root, request, state = application_queue(queue, tmp_path, monkeypatch)
    request['submission'] = {'resources': {'cpus': 12, 'memory_mb': 16384, 'gpus': 1}}
    dispatch('start', request)
    command(root, 'tick', {})
    assert command(root, 'pending', {})['deliveries'] == []
    update_task(state, created_at=str(time.time() - 120))
    for _ in range(3):
        assert not command(root, 'tick', {})['registration_errors']
    deliveries = command(root, 'pending', {})['deliveries']
    assert len(deliveries) == 1
    event = command(root, 'event', {'event_id': deliveries[0]['event_id']})
    assert event['status']['reason'] == 'queue_wait_exceeded'
    diagnostics = event['status']['diagnostics']
    assert diagnostics['wait_seconds'] >= 120
    assert diagnostics['requested_resources'] == {'cpus': 12, 'memory_bytes': 16384 * 1024**2, 'gpus': 1}
    assert diagnostics['assigned_cpus'] is None
    update_task(state, state='run', node='fed1', assigned_cpus='0-11', assigned_gpus='2')
    diagnostics = dispatch('status', {'workspace_root': str(root), 'job_id': 'job_1'})['diagnostics']
    assert diagnostics['node'] == 'fed1'
    assert diagnostics['assigned_cpus'] == '0-11'
    assert diagnostics['assigned_gpus'] == '2'
    assert diagnostics['wait_seconds'] is None


@pytest.mark.parametrize('error,exit_code,kind', [
    ('memory limit exceeded (MemoryMax)', None, 'memory_limit'),
    ('resource enforcement verification failed; see task stderr', 78, 'resource_enforcement'),
    ('task exited with status 7', 7, None),
])
def test_tri_resource_failures_are_structured_without_changing_job_state(queue, tmp_path, error, exit_code, kind):
    config, state = queue
    platform = ExternalJobPlatform(config)
    receipt = platform.start(spec(tmp_path, command=('/bin/true',),
                                  metadata={'resources': {'cpus': 2, 'memory_mb': 128}}))
    update_task(state, state='fail', finished_at='now', lease_id=None,
                exit_code=exit_code, error=error)
    status = platform.status(receipt)
    assert status.state == JobState.FAILED
    assert status.diagnostics['resource_failure'] == kind
    assert status.diagnostics['effective_memory_limit_bytes'] == 128 * 1024**2
    assert status.diagnostics['memory_swap_limit_bytes'] == 0


def test_tri_fixed_node_is_reported_in_resource_diagnostics(queue, tmp_path):
    config, state = queue
    config = {**config, 'handler_environment': {**config['handler_environment'], 'CORAGENT_TRI_NODE': 'fed1'}}
    platform = ExternalJobPlatform(config)
    receipt = platform.start(spec(tmp_path, command=('/bin/true',)))
    update_task(state, state='run', node='fed2', started_at='now', lease_id='lease-1')
    status = platform.status(receipt)
    assert status.state == JobState.RUNNING
    assert status.diagnostics['requested_node'] == 'fed1'
    assert status.diagnostics['node_match'] is False


def test_recover_lost_submission_response_without_resubmitting(queue, tmp_path):
    config, state = queue
    request = spec(tmp_path, command=("/bin/true",))
    (state / "lose-submit-response").touch()
    with pytest.raises(RuntimeError):
        ExternalJobPlatform(config).start(request)
    platform = ExternalJobPlatform(config)
    receipt = platform.recover_receipt("job_1", request.cwd)
    assert receipt.metadata["scheduler_id"] == "1"
    assert platform.status(receipt).state == JobState.QUEUED
    assert len(tasks(state)) == 1


def test_identity_is_scoped_across_workspaces(queue, tmp_path):
    config, state = queue
    for name in ("workspace-a", "workspace-b"):
        directory = tmp_path / name
        directory.mkdir()
        ExternalJobPlatform(config).start(spec(directory, command=("/bin/true",)))
    assert len(tasks(state)) == 2
    assert tasks(state)[0]["external_id"] != tasks(state)[1]["external_id"]


@pytest.mark.parametrize('file_mode', ['staged', 'shared'])
def test_tri_checks_submitted_wrapper_before_running_a_stale_compute_node_copy(queue, tmp_path, file_mode):
    config, state = queue
    config = {**config, 'file_mode': file_mode}
    request = spec(Path(config['work_root']) if file_mode == 'shared' else tmp_path,
                   command=('/bin/sh', '-c', 'touch current-calculation-started'))
    platform = ExternalJobPlatform(config)
    receipt = platform.start(request)
    remote = Path(receipt.metadata['remote_dir'])
    script = Path(tasks(state)[0]['script'])
    # Simulate an identically named path exposing an old filesystem on fed2.
    # The replacement has no trustworthy guard and would run different science.
    script.write_text('#!/bin/sh\ncd ' + shlex.quote(str(remote)) + '\ntouch old-calculation-started\n')
    finish(state)
    assert tasks(state)[0]['exit_code'] == 125
    assert platform.status(receipt).state == JobState.FAILED
    assert not (remote / 'old-calculation-started').exists()
    assert not (remote / 'current-calculation-started').exists()


@pytest.mark.parametrize('file_mode', ['staged', 'shared'])
@pytest.mark.parametrize('changed', [False, True])
def test_tri_wrapper_guard_survives_systemd_environment_expansion(queue, tmp_path, file_mode, changed):
    config, state = queue
    platform = ExternalJobPlatform({**config, 'file_mode': file_mode})
    request = spec(Path(config['work_root']) if file_mode == 'shared' else tmp_path,
                   command=('/bin/sh', '-c', 'touch calculation-started'))
    receipt = platform.start(request)
    remote = Path(receipt.metadata['remote_dir'])
    task = tasks(state)[0]
    if changed:
        Path(task['script']).write_text('#!/bin/sh\ntouch stale-calculation-started\n')
    # TRI's systemd launcher expands absent ${...} variables inside each argv
    # element before the shell sees it, including shell parameter expressions.
    command = [re.sub(r'\$\{[^}]*\}', '', argument) for argument in task['command']]
    result = subprocess.run(command, cwd=task['cwd'])
    assert result.returncode == (125 if changed else 0)
    assert (remote / 'calculation-started').exists() is not changed
    assert not (remote / 'stale-calculation-started').exists()


@pytest.mark.parametrize('file_mode', ['staged', 'shared'])
@pytest.mark.parametrize('input_kind', ['file', 'directory'])
@pytest.mark.parametrize('change', ['changed', 'missing'])
def test_compute_wrapper_rechecks_input_bytes_before_starting_science(queue, tmp_path, file_mode, input_kind, change):
    config, state = queue
    platform = ExternalJobPlatform({**config, 'file_mode': file_mode})
    request = spec(Path(config['work_root']) if file_mode == 'shared' else tmp_path,
                   command=('/bin/sh', '-c', 'touch calculation-started'))
    directory = request.cwd / 'input files'
    directory.mkdir()
    source = directory / "molecule 'quoted'.xyz"
    source.write_text('current CREST input')
    request = replace(request, inputs=(source if input_kind == 'file' else directory,))
    receipt = platform.start(request)
    remote = Path(receipt.metadata['remote_dir'])
    stale = remote / source.relative_to(request.cwd)
    if change == 'changed':
        stale.write_text('old Gaussian input')
    else:
        stale.unlink()
    finish(state)
    assert tasks(state)[0]['exit_code'] == 125
    assert platform.status(receipt).state == JobState.FAILED
    assert not (remote / 'calculation-started').exists()


@pytest.mark.parametrize('file_mode', ['staged', 'shared'])
@pytest.mark.parametrize('change', ['added', 'empty_directory_missing', 'cache_only'])
def test_compute_wrapper_checks_directory_membership_and_ignores_python_cache(queue, tmp_path, file_mode, change):
    config, state = queue
    platform = ExternalJobPlatform({**config, 'file_mode': file_mode})
    request = spec(Path(config['work_root']) if file_mode == 'shared' else tmp_path,
                   command=('/bin/sh', '-c', 'touch calculation-started'))
    directory = request.cwd / "input 'directory'"
    directory.mkdir()
    if change != 'empty_directory_missing':
        for name in ('geometry.xyz', 'z.xyz', '\u03b1\ngeometry.xyz'):
            (directory / name).write_text('current input')
    if change == 'cache_only':
        (directory / '__pycache__').mkdir()
        (directory / '__pycache__' / 'before.pyc').write_text('old cache')
        (directory / 'compiled.pyc').write_text('old bytecode')
    receipt = platform.start(replace(request, inputs=(directory,)))
    remote = Path(receipt.metadata['remote_dir'])
    staged = remote / directory.relative_to(request.cwd)
    if change == 'added':
        (staged / "old\n'molecule'.xyz").write_text('unexpected older input')
    elif change == 'empty_directory_missing':
        staged.rmdir()
    else:
        (staged / '__pycache__' / 'before.pyc').unlink()
        (staged / '__pycache__' / 'after').write_text('new cache')
        (staged / 'compiled.pyc').write_text('new bytecode')
        (staged / 'another.pyc').write_text('additional bytecode')
    finish(state)
    succeeded = change == 'cache_only'
    assert tasks(state)[0]['exit_code'] == (0 if succeeded else 125)
    assert platform.status(receipt).state == (JobState.SUCCEEDED if succeeded else JobState.FAILED)
    assert (remote / 'calculation-started').exists() == succeeded


def test_directory_listing_failure_cannot_pass_as_an_empty_directory(queue, tmp_path):
    config, state = queue
    commands = tmp_path / 'commands'
    commands.mkdir()
    find = commands / 'find'
    find.write_text('#!/bin/sh\nexit 1\n')
    find.chmod(0o700)
    request = spec(tmp_path, command=('/bin/sh', '-c', 'touch calculation-started'))
    directory = request.cwd / 'empty-input'
    directory.mkdir()
    request = replace(request, inputs=(directory,), env={'PATH': str(commands) + ':/usr/bin:/bin'})
    platform = ExternalJobPlatform(config)
    receipt = platform.start(request)
    finish(state)
    assert tasks(state)[0]['exit_code'] == 125
    assert platform.status(receipt).state == JobState.FAILED
    assert not (Path(receipt.metadata['remote_dir']) / 'calculation-started').exists()


def test_reused_local_path_with_new_workspace_identity_keeps_separate_staging(queue, tmp_path):
    config, state = queue
    platform = ExternalJobPlatform(config)
    first = spec(tmp_path, command=('/bin/true',), workspace_id='first_workspace')
    first_receipt = platform.start(first)
    original_script = Path(tasks(state)[0]['script']).read_bytes()
    first.cwd.rename(tmp_path / 'archived-controller')
    second = spec(tmp_path, command=('/bin/false',), workspace_id='second_workspace')
    second_receipt = platform.start(second)
    assert first_receipt.metadata['remote_dir'] != second_receipt.metadata['remote_dir']
    assert Path(tasks(state)[0]['script']).read_bytes() == original_script
    assert len(tasks(state)) == 2


@pytest.mark.parametrize('file_mode', ['staged', 'shared'])
def test_recreated_workspace_has_new_execution_and_request_identity(queue, tmp_path, file_mode):
    config, state = queue
    if file_mode == 'shared':
        config = {**config, 'file_mode': file_mode, 'work_root': str(tmp_path)}
    platform = ExternalJobPlatform(config)
    first = spec(tmp_path, command=('/bin/true',), workspace_id='workspace')
    first_receipt = platform.start(first)
    first_task = tasks(state)[0]
    original_script = Path(first_task['script']).read_bytes()
    first.cwd.rename(tmp_path / 'archived-controller')
    second = spec(tmp_path, command=('/bin/false',), workspace_id='workspace')
    second_receipt = ExternalJobPlatform(config).start(second)
    assert first_receipt.metadata['external_request']['request_id'] != second_receipt.metadata['external_request']['request_id']
    assert first_receipt.metadata['execution_id'] != second_receipt.metadata['execution_id']
    assert len(tasks(state)) == 2
    if file_mode == 'staged':
        assert first_receipt.metadata['remote_dir'] != second_receipt.metadata['remote_dir']
        assert Path(first_task['script']).read_bytes() == original_script
    recovered = ExternalJobPlatform(config).recover_receipt(second.job_id, second.cwd)
    assert recovered.metadata['external_request'] == second_receipt.metadata['external_request']
    assert recovered.metadata['scheduler_id'] == second_receipt.metadata['scheduler_id']
    assert len(tasks(state)) == 2


def test_staging_never_merges_with_an_existing_execution_directory(queue, tmp_path, monkeypatch):
    config, state = queue
    platform = ExternalJobPlatform(config)
    request = spec(tmp_path, command=('/bin/true',), workspace_id='workspace')
    remote = Path(config['work_root']) / 'existing-execution'
    remote.mkdir()
    monkeypatch.setattr(platform, '_remote_dir', lambda *_: str(remote))
    old_output = remote / 'result.txt'
    old_output.write_text('older execution evidence')
    receipt = platform.start(request)
    assert platform.status(receipt).state == JobState.FAILED
    assert receipt.metadata['submission_error']['action_outcome'] == 'not_submitted'
    assert old_output.read_text() == 'older execution evidence'
    assert not (state / 'tasks.json').exists()


def test_existing_execution_recovery_uses_its_recorded_directory(queue, tmp_path, monkeypatch):
    config, state = queue
    request = spec(tmp_path, command=('/bin/sh', '-c', 'echo output > result.txt'),
                   outputs=(JobOutput('result.txt', required=True),), workspace_id='workspace')
    platform = ExternalJobPlatform(config)
    submitted = platform.start(request)
    monkeypatch.setattr(platform, '_remote_dir', lambda *_: pytest.fail('existing Jobs must retain their recorded directory'))
    recovered = platform.recover_receipt(request.job_id, request.cwd)
    assert recovered.metadata['remote_dir'] == submitted.metadata['remote_dir']
    assert platform.status(recovered).state == JobState.QUEUED
    finish(state)
    assert platform.collect(recovered)['output_validation']['complete']
    assert (request.cwd / 'result.txt').read_text() == 'output\n'


def test_running_cancellation_waits_for_execution_to_finish(queue, tmp_path):
    config, state = queue
    platform = ExternalJobPlatform(config)
    receipt = platform.start(spec(tmp_path, command=("/bin/true",)))
    update_task(state, state="run", started_at="earlier", lease_id="lease-1", attempt=1)
    assert platform.cancel(receipt).state == JobState.RUNNING
    assert not (Path(receipt.cwd) / "status.json").exists()
    update_task(state, finished_at="now", lease_id=None, exit_code=-15,
                cancel_confirmed=True, completion_reason="node_completion")
    assert ExternalJobPlatform(config).status(receipt).state == JobState.CANCELLED


def test_cancelled_lease_expiry_does_not_prove_process_exit(queue, tmp_path):
    config, state = queue
    platform = ExternalJobPlatform(config)
    receipt = platform.start(spec(tmp_path, command=("/bin/true",)))
    update_task(state, state="cancel", started_at="earlier", finished_at="now", lease_id=None, exit_code=None)
    assert platform.status(receipt).state == JobState.UNKNOWN


def test_confirmed_cancellation_without_exit_code_is_terminal(queue, tmp_path):
    config, state = queue
    platform = ExternalJobPlatform(config)
    receipt = platform.start(spec(tmp_path, command=("/bin/true",)))
    update_task(state, state="cancel", started_at="earlier", lease_id="lease-1",
                cancel_confirmed=False)
    assert platform.status(receipt).state == JobState.RUNNING
    update_task(state, finished_at="now", lease_id=None, exit_code=None,
                cancel_confirmed=True, completion_reason="node_completion")
    assert platform.status(receipt).state == JobState.CANCELLED
    assert ExternalJobPlatform(config).collect(receipt)["status"]["state"] == JobState.CANCELLED


@pytest.mark.parametrize("exit_code", [None, -15])
def test_explicit_unconfirmed_cancel_remains_unknown(queue, tmp_path, exit_code):
    config, state = queue
    platform = ExternalJobPlatform(config)
    receipt = platform.start(spec(tmp_path, command=("/bin/true",)))
    update_task(state, state="cancel", started_at="earlier", finished_at="now",
                lease_id=None, exit_code=exit_code, cancel_confirmed=False,
                completion_reason="lease_expired")
    assert platform.status(receipt).state == JobState.UNKNOWN
    assert not (Path(receipt.cwd) / "status.json").exists()
    with pytest.raises(RuntimeError, match="not complete"):
        platform.collect(receipt)


def test_queued_cancel_and_config_change(queue, tmp_path):
    config, state = queue
    platform = ExternalJobPlatform(config)
    platform.target_config_digest = "original"
    receipt = platform.start(spec(tmp_path, command=("/bin/true",)))
    changed = ExternalJobPlatform(config)
    changed.target_config_digest = "different"
    assert changed.cancel(receipt).state == JobState.UNKNOWN
    assert tasks(state)[0]["state"] == "wait"
    assert platform.cancel(receipt).state == JobState.CANCELLED
    with pytest.raises(ValueError, match="configuration changed"):
        changed.collect(receipt)


def test_collection_preserves_controller_receipts(queue, tmp_path):
    config, state = queue
    platform = ExternalJobPlatform(config)
    receipt = platform.start(spec(tmp_path, command=("/bin/true",), outputs=(JobOutput("receipt.json"),)))
    original = (Path(receipt.cwd) / "receipt.json").read_bytes()
    finish(state)
    with pytest.raises(ValueError, match="control files"):
        platform.collect(receipt)
    assert (Path(receipt.cwd) / "receipt.json").read_bytes() == original


def test_shared_root_can_be_a_mount_alias(queue, tmp_path):
    config, state = queue
    alias = tmp_path / "shared-alias"
    alias.symlink_to(config["work_root"], target_is_directory=True)
    platform = ExternalJobPlatform({**config, "work_root": str(alias)})
    receipt = platform.start(spec(tmp_path, command=("/bin/echo", "hello")))
    finish(state)
    assert Path(platform.collect(receipt)["stdout"]).read_text() == "hello\n"


@pytest.mark.parametrize("command,timeout,expected", [
    (("/bin/sh", "-c", "exit 7"), None, JobState.FAILED),
    (("/bin/sleep", "5"), .05, JobState.TIMED_OUT),
])
def test_failure_and_timeout(queue, tmp_path, command, timeout, expected):
    config, state = queue
    platform = ExternalJobPlatform(config)
    receipt = platform.start(spec(tmp_path, command=command, timeout_seconds=timeout))
    finish(state)
    assert platform.status(receipt).state == expected


def test_bad_status_and_lost_node_remain_unknown(queue, tmp_path):
    config, state = queue
    platform = ExternalJobPlatform(config)
    receipt = platform.start(spec(tmp_path, command=("/bin/true",)))
    (state / "invalid-status").touch()
    assert platform.status(receipt).state == JobState.UNKNOWN
    (state / "invalid-status").unlink()
    update_task(state, state="lost", finished_at="now")
    assert platform.status(receipt).state == JobState.UNKNOWN
    assert not (Path(receipt.cwd) / "status.json").exists()


def test_execution_preserves_assigned_gpu_but_scrubs_provider_env(queue, tmp_path):
    config, state = queue
    command = (sys.executable, "-c", "import os; print(os.getenv('CUDA_VISIBLE_DEVICES')); print(os.getenv('FIXTURE_SECRET'))")
    platform = ExternalJobPlatform(config)
    receipt = platform.start(spec(tmp_path, command=command))
    finish(state, {"CUDA_VISIBLE_DEVICES": "2", "FIXTURE_SECRET": "private"})
    result = platform.collect(receipt)
    assert Path(result["stdout"]).read_text() == "2\nNone\n"


def test_external_config_supports_multiple_local_clusters_and_gpu(queue, tmp_path):
    config, state = queue
    value = {"execution": execution_config("tri", {
        "tri": config, "second": config, "direct": {'handler': ['qrun', 'handler'], 'executor': 'qrun', 'transport': 'local', 'work_root': '/fixture/qrun/jobs'}})}
    Draft202012Validator(job_config_schema()).validate(value)
    normalized = validate_job_config(value)
    assert validate_catalog_bindings(value, []) == {"tri/main": {}, "second/main": {}, "direct/main": {}}
    assert validate_catalog_bindings(normalized, []) == {"tri/main": {}, "second/main": {}, "direct/main": {}}
    assert resolve_submission(normalized, 'tri/main', requested={"resources": {"gpus": 1}})["resources"]["gpus"] == 1
    path = tmp_path / "job.toml"
    path.write_text(f"""[execution]\nschema_version = 2\ndefault_platform="tri"\n[execution.platforms.tri]\ndefault_scheduler = "main"\nschedulers.main.executor="external"\ntransport="local"\nschedulers.main.cluster_name="compute"\nstorage.work_root={json.dumps(config['work_root'])}\nschedulers.main.handler={json.dumps(config['handler'])}\n[execution.platforms.tri.schedulers.main.handler_environment]\n""" +
                    ''.join(f'{key}={json.dumps(value)}\n' for key, value in config['handler_environment'].items()))
    platforms, default = platforms_from_config(path)
    assert isinstance(platforms[default], ExternalJobPlatform)
    runtime = JobManager(platforms, default)
    receipt = runtime.job_start(spec(tmp_path, command=("/bin/echo", "configured target")))
    assert receipt.metadata["cluster_name"] == "compute"
    assert receipt.metadata["target_config_digest"].startswith("sha256:")
    platforms, default = platforms_from_config(path)
    restored = JobManager(platforms, default)
    receipt = restored.receipt_from_disk(str(Path(receipt.cwd) / "receipt.json"))
    assert restored.job_reconcile(receipt).state == JobState.QUEUED
    finish(state)
    assert Path(restored.job_collect(receipt)["stdout"]).read_text() == "configured target\n"


@pytest.mark.parametrize("change", [
    {"transport": "http"}, {"transport": "ssh"}, {"handler": "script.py"},
    {"work_root": "relative"}, {"type": "remote"}, {"command_timeout_seconds": 0},
])
def test_invalid_external_targets_fail_schema_and_runtime(queue, change):
    config, _ = queue
    value = {"execution": execution_config("tri", {"tri": {**config, **change}})}
    assert list(Draft202012Validator(job_config_schema()).iter_errors(value))
    with pytest.raises(ValueError):
        validate_job_config(value)


def test_handler_runs_over_ssh_with_same_lifecycle(queue, tmp_path, monkeypatch):
    config, state = queue
    config = {**config, "transport": "ssh", "ssh_host": "fixture"}
    platform = ExternalJobPlatform(config)
    from research_agent.jobs.transport import LocalTransport
    local = LocalTransport(config)
    calls = []
    def run(argv, *, timeout):
        calls.append(argv)
        assert argv[0] == "ssh"
        return local.run(shlex.split(argv[-1])[2], check=False)
    monkeypatch.setattr(platform.transport, "capture", run)
    monkeypatch.setattr(platform.transport, "copy", local.copy)
    monkeypatch.setattr(platform.transport, "pull", local.pull)
    receipt = platform.start(spec(tmp_path, command=("/bin/true",)))
    finish(state)
    assert platform.collect(receipt)["status"]["state"] == JobState.SUCCEEDED
    assert calls


@pytest.mark.parametrize("lose_response", [False, True])
@pytest.mark.parametrize("file_mode", ["staged", "shared"])
@pytest.mark.parametrize("current_configuration", ["present", "missing", "invalid", "unset"])
def test_application_jobs_reconcile_and_collect_external_tasks(queue, tmp_path, monkeypatch, lose_response, file_mode, current_configuration):
    from research_agent.application.execution import dispatch, _JOB_MANAGERS
    from tests.unit.test_job_recovery import workspace
    from coragent_packaging.installer._job_install import toml_bytes

    config, state = queue
    config = {**config, "file_mode": file_mode}
    path = tmp_path / "external.toml"
    path.write_bytes(toml_bytes({"execution": execution_config("compute", {"compute": config})}))
    monkeypatch.setenv("CORAGENT_JOB_CONFIG", str(path))
    root = (Path(config["work_root"]) if file_mode == "shared" else tmp_path) / "research"
    workspace(root)
    if lose_response:
        (state / "lose-submit-response").touch()
    request = {"workspace_root": str(root), "request_id": "external-check",
               "command": ["/bin/sh", "-c", "echo result > result.txt"],
               "outputs": [{"path": "result.txt", "required": True}]}
    if lose_response:
        with pytest.raises(RuntimeError, match="submission_ambiguous"):
            dispatch("start", request)
    else:
        assert dispatch("start", request)["job_id"] == "job_1"
    if current_configuration == "missing":
        path.unlink()
    elif current_configuration == "invalid":
        path.write_text("not valid TOML")
    elif current_configuration == "unset":
        monkeypatch.delenv("CORAGENT_JOB_CONFIG")
    _JOB_MANAGERS.clear()
    selector = {"workspace_root": str(root), "job_id": "job_1"}
    if lose_response:
        assert dispatch("status", selector)["state"] == "unknown"
    assert dispatch("reconcile", selector)["state"] == "queued"
    finish(state)
    result = dispatch("collect", selector)
    assert result["status"]["state"] == "succeeded"
    assert result["output_validation"]["complete"]
    assert len(tasks(state)) == 1


def test_existing_job_monitor_cancel_and_history_do_not_require_current_configuration(queue, tmp_path, monkeypatch):
    from research_agent.application.execution import dispatch, _JOB_MANAGERS
    from research_agent.application.job_manager import command
    root, request, state = application_queue(queue, tmp_path, monkeypatch)
    receipt = dispatch('start', request)
    monkeypatch.delenv('CORAGENT_JOB_CONFIG')
    _JOB_MANAGERS.clear()
    selector = {'workspace_root': str(root), 'job_id': receipt['job_id']}
    assert dispatch('status', selector)['state'] == 'queued'
    assert not command(root, 'tick', {})['registration_errors']
    assert dispatch('cancel', selector)['state'] == 'cancelled'
    assert not command(root, 'tick', {})['registration_errors']
    deliveries = command(root, 'pending', {})['deliveries']
    assert len(deliveries) == 1
    event = command(root, 'event', {'event_id': deliveries[0]['event_id']})
    assert event['job_id'] == receipt['job_id'] and event['state'] == 'cancelled'
    from research_agent.application.memory_context import jobs
    with monkeypatch.context() as local_reads:
        local_reads.setattr(ExternalJobPlatform, '__init__',
                            lambda *args, **kwargs: pytest.fail('local history must not construct a platform'))
        rows = dispatch('list', {'workspace_root': str(root)})['jobs']
        summaries = jobs(root)
    assert summaries[0]['job_id'] == receipt['job_id'] and summaries[0]['state'] == 'cancelled'
    assert len(rows) == 1 and rows[0]['state'] == 'cancelled'
    assert len(tasks(state)) == 1
    with pytest.raises(ValueError, match='job_config_required'):
        dispatch('start', {**request, 'request_id': 'new-job-without-configuration'})
    assert len(tasks(state)) == 1


@pytest.mark.usefixtures("execution_target_fixture")
@pytest.mark.parametrize('failure', [None, 'wrong_node', 'backend_failure'])
def test_node_acceptance_checks_each_selected_node_and_keeps_unverified_backends(queue, tmp_path, monkeypatch, failure):
    from coragent_packaging.installer import _job_acceptance as acceptance
    import runpy
    from coragent_packaging.installer._plugins import install_plugin
    installed = install_plugin(tmp_path / 'installation', str(ROOT / 'packs/batch-schedulers'))
    monkeypatch.delenv('CORAGENT_PLUGIN_DIRS', raising=False)
    verify = runpy.run_path(str(Path(installed['path']) / 'scripts/verify_tri_nodes.py'))['verify']
    from coragent_packaging.installer._job_install import toml_bytes
    from research_agent.jobs.config_contract import load_job_config, resolve_binding
    config, state = queue
    (state / 'auto-run').touch()
    if failure == 'wrong_node':
        (state / 'response-overrides.json').write_text(json.dumps({'tri_stat': {'node': 'unexpected'}}))
    script = tmp_path / 'check.py'
    script.write_text("import json\nfrom pathlib import Path\nPath('result.json').write_text(json.dumps({'ok': True}))\n")
    if failure == 'backend_failure':
        script.write_text('raise SystemExit(7)\n')
    from research_agent.public import execution as public_execution
    # The per-node orchestration test supplies an in-process public acceptance
    # adapter so its deterministic profile fixture remains local to this test.
    monkeypatch.setattr(public_execution, 'accept', acceptance.accept)
    monkeypatch.setattr(acceptance, 'profiles', lambda _: {'fixture': {'root': str(tmp_path), 'checks': [
        {'backend': 'fixture', 'script': 'check.py', 'collect': ['result.json'],
         'result': {'path': 'result.json', 'fields': {'ok': True}}}]}})
    settings = load_job_config(os.environ['CORAGENT_JOB_CONFIG'])
    python = resolve_binding(settings, 'local/main', 'validation', runtime='python')['python']
    config = {**config, 'file_mode': 'shared', 'bindings': {
        'fixture': {'python': python}, 'uncovered': {'python': python}}}
    path = tmp_path / 'source.toml'
    original = toml_bytes({'schema_version': 1,
        'execution': execution_config('compute', {'compute': config})})
    path.write_bytes(original)
    original_env = os.environ.get('CORAGENT_JOB_CONFIG')
    report = verify(path, ROOT, tmp_path / 'acceptance', 'compute/main', ['fed1', 'fed2'], 10)
    assert report['unselected_nodes'] == 'not_verified'
    assert set(report['nodes']) == {'fed1', 'fed2'}
    assert path.read_bytes() == original
    assert os.environ.get('CORAGENT_JOB_CONFIG') == original_env
    for node, row in report['nodes'].items():
        assert row['expected_node'] == node
        assert row['jobs'][0]['actual_node'] == ('unexpected' if failure == 'wrong_node' else node)
        assert row['jobs'][0]['backend'] == 'fixture'
        if failure:
            assert row['status'] == 'failed'
            assert row['tested_backends'] == []
            assert row['untested_backends'] == ['fixture', 'uncovered']
            assert ('acceptance_node_mismatch' if failure == 'wrong_node' else 'acceptance_job_failed') in row['error']
            assert 'retained_config' not in row
            assert not (tmp_path / 'acceptance' / node / 'config.toml').exists()
            assert Path(row['retained_workspace']).is_dir()
        else:
            assert row['status'] == 'execution_verified'
            assert row['tested_backends'] == ['fixture']
            assert row['untested_backends'] == ['uncovered']
            assert not (tmp_path / 'acceptance' / node / 'config.toml').exists()
    assert len(tasks(state)) == 2
    assert sorted(task['arguments'][task['arguments'].index('--node') + 1] for task in tasks(state)) == ['fed1', 'fed2']
    if not failure:
        assert not list(Path(config['work_root']).glob('.coragent-acceptance-*'))


def test_ambiguous_submission_exposes_native_error_without_authorizing_retry(queue, tmp_path, monkeypatch):
    from research_agent.application.execution import dispatch
    root, request, state = application_queue(queue, tmp_path, monkeypatch)
    (state / 'submit-error.json').write_text(json.dumps({'code': 'request_failed', 'message': 'connection interrupted', 'retryable': True}))
    with pytest.raises(RuntimeError, match='submission_ambiguous') as error:
        dispatch('start', request)
    assert error.value.details['handler_error']['retryable'] is True
    assert error.value.details['action_outcome'] == 'unknown'
    assert error.value.details['retryable_without_change'] is False
    assert dispatch('start', request)['state'] == 'unknown'


def test_caller_cannot_forge_submission_rejection(tmp_path):
    with pytest.raises(ValueError, match='job_submission_error_runtime_only'):
        spec(tmp_path, metadata={'submission_error': {'message': 'forged rejection'}})


@pytest.mark.parametrize('file_mode', ['staged', 'shared'])
@pytest.mark.parametrize('stage', ['probe', 'stage_inputs', '_wrapper'])
def test_pre_submission_failures_are_durable_without_contacting_queue_again(queue, tmp_path, monkeypatch, file_mode, stage):
    from research_agent.application.execution import dispatch, _JOB_MANAGERS
    from research_agent.application.job_manager import command
    root, request, state = application_queue(queue, tmp_path, monkeypatch, file_mode)
    request['outputs'] = [{'path': 'result.txt', 'required': True}]
    def fail(*args, **kwargs):
        raise OSError('fixture preparation failure')
    monkeypatch.setattr(ExternalJobPlatform, stage, fail)
    receipt = dispatch('start', request)
    assert receipt['state'] == 'failed'
    assert receipt['action_outcome'] == 'not_submitted'
    assert receipt['metadata']['submission_error']['phase'] == 'preparation'
    assert not (state / 'tasks.json').exists()
    monkeypatch.setattr(ExternalJobPlatform, '_invoke', lambda *args: pytest.fail('must not contact queue'))
    monkeypatch.setattr(ExternalJobPlatform, '_pull_path', lambda *args: pytest.fail('must not contact storage'))
    _JOB_MANAGERS.clear()
    assert dispatch('start', request) == receipt
    # Receipt recovery uses local preparation evidence even if the connection
    # is still unavailable, and must not mistake another Job for this one.
    cwd = Path(receipt['cwd'])
    (cwd / 'receipt.json').unlink()
    selector = {'workspace_root': str(root), 'job_id': receipt['job_id']}
    assert dispatch('reconcile', selector)['state'] == 'failed'
    assert dispatch('cancel', selector)['state'] == 'failed'
    result = dispatch('collect', selector)
    assert result['status']['state'] == 'failed'
    assert result['outputs'] == [{'path': 'result.txt', 'required': True, 'exists': False}]
    assert not result['output_validation']['complete']
    assert not command(root, 'tick', {})['registration_errors']
    assert len(command(root, 'pending', {})['deliveries']) == 1


def test_not_submitted_collect_rejects_tampered_spec(queue, tmp_path):
    config, state = queue
    state.joinpath('submit-error.json').write_text(json.dumps({
        'code': 'permission_denied', 'message': 'account disabled', 'retryable': False,
    }))
    platform = ExternalJobPlatform(config)
    request = spec(tmp_path, outputs=(JobOutput('result.txt', required=True),))
    receipt = platform.start(request)
    (request.cwd / 'spec.json').write_text(json.dumps({'outputs': ['not-an-object']}))
    with pytest.raises(ValueError, match='spec_integrity_mismatch'):
        platform.collect(receipt)
    receipt.metadata.pop('spec_sha256', None)
    with pytest.raises(ValueError, match='each Job output must be an object'):
        platform.collect(receipt)


def test_existing_submission_evidence_is_never_classified_as_preflight_rejection(queue, tmp_path):
    config, state = queue
    platform = ExternalJobPlatform(config)
    request = spec(tmp_path, command=('/bin/true',))
    receipt = platform.start(request)
    with pytest.raises(ValueError, match='reconcile instead'):
        platform.start(request)
    assert platform.status(receipt).state == JobState.QUEUED
    assert len(tasks(state)) == 1


def test_tri_resources_observation_reports_per_node_capacity_and_filters_held_or_pinned_nodes(queue, tmp_path, monkeypatch):
    from research_agent.application.execution import dispatch
    root, _request, state = application_queue(queue, tmp_path, monkeypatch)
    (state / 'nodes.json').write_text(json.dumps([
        {'name': 'fed1', 'online': True, 'quarantined': False, 'cpu_total': 16, 'cpu_used': 4,
         'memory_bytes': 32768 * 1024**2, 'memory_used': 8192 * 1024**2, 'gpu_total': 2, 'gpu_used': 1},
        {'name': 'fed2', 'online': True, 'quarantined': True, 'cpu_total': 16, 'cpu_used': 0,
         'memory_bytes': 32768 * 1024**2, 'memory_used': 0, 'gpu_total': 2, 'gpu_used': 0},
        {'name': 'fed3', 'online': False, 'quarantined': False, 'cpu_total': 8, 'cpu_used': 0,
         'memory_bytes': 16384 * 1024**2, 'memory_used': 0, 'gpu_total': 0, 'gpu_used': 0},
    ]))
    observed = dispatch('resources', {'workspace_root': str(root)})
    assert observed['available'] is True
    assert observed['executor'] == 'tri'
    assert observed['memory_enforcement'] == 'cgroup'
    assert observed['capacity'] == {'cpus': 16, 'memory_mb': 32768, 'gpus': 2}
    assert observed['reserved'] == {'cpus': 4, 'memory_mb': 8192, 'gpus': 1}
    assert observed['free'] == {'cpus': 12, 'memory_mb': 24576, 'gpus': 1}
    obs = observed['scheduler_observation']
    assert obs['placement_scope'] == 'per_node'
    assert obs['paused'] is False
    assert [n['name'] for n in obs['nodes']] == ['fed1', 'fed2', 'fed3']
    assert obs['nodes'][1]['schedulable'] is False
    assert obs['nodes'][1]['free'] == {'cpus': 0, 'memory_mb': 0, 'gpus': 0}

    # Pinned to a held node -> paused with zero free capacity.
    config_env = {**queue[0]['handler_environment'], 'CORAGENT_TRI_NODE': 'fed2'}
    pinned = ExternalJobPlatform({**queue[0], 'handler_environment': config_env}).probe(spec(tmp_path, command=('/bin/true',)))
    assert pinned['available'] is True
    assert pinned['queue']['paused'] is True
    assert pinned['queue']['free'] == {'cpus': 0, 'memory_mb': 0, 'gpus': 0}
    assert pinned['queue']['requested_node'] == 'fed2'


def test_batch_status_uses_capability_and_checks_each_identity(queue, tmp_path, monkeypatch):
    config, _ = queue
    platform = ExternalJobPlatform(config)
    first = platform.start(spec(tmp_path, command=('/bin/true',)))
    second = replace(first, job_id='job_2', cwd=tmp_path / 'second',
                     metadata={**first.metadata, 'scheduler_id': 'second'})
    calls = []
    def invoke(request):
        calls.append(request['action'])
        if request['action'] == 'probe':
            return {'capabilities': ['status_many']}
        assert request['action'] == 'status_many'
        assert len(request['requests']) == 2
        return {'results': [
            {'scheduler_id': first.metadata['scheduler_id'], 'state': 'queued'},
            {'scheduler_id': 'wrong', 'state': 'succeeded', 'exit_code': 0, 'execution_finished': True},
        ]}
    monkeypatch.setattr(platform, '_invoke', invoke)
    statuses = platform.statuses([first, second])
    assert calls == ['probe', 'status_many']
    assert statuses[0].state == JobState.QUEUED
    assert statuses[1].state == JobState.UNKNOWN
    assert 'identity mismatch' in statuses[1].error
    assert not (Path(second.cwd) / 'status.json').exists()


def test_batch_status_legacy_fallback_and_failed_batch_does_not_fan_out(queue, tmp_path, monkeypatch):
    config, _ = queue
    platform = ExternalJobPlatform(config)
    first = platform.start(spec(tmp_path, command=('/bin/true',)))
    second = replace(first, job_id='job_2', cwd=tmp_path / 'second')
    calls = []
    supported = [False]
    def invoke(request):
        calls.append(request['action'])
        if request['action'] == 'probe':
            return {'capabilities': ['status_many'] if supported[0] else []}
        if request['action'] == 'status_many':
            raise RuntimeError('endpoint unavailable')
        return {'scheduler_id': first.metadata['scheduler_id'], 'state': 'queued'}
    monkeypatch.setattr(platform, '_invoke', invoke)
    assert all(s.state == JobState.QUEUED for s in platform.statuses([first, second]))
    assert calls == ['probe', 'status', 'status']
    calls.clear()
    supported[0] = True
    del platform._status_many_supported  # a new worker/probe observes the upgraded adapter
    assert all(s.state == JobState.UNKNOWN for s in platform.statuses([first, second]))
    assert calls == ['probe', 'status_many']


def test_recover_receipt_uses_recover_fence_capability_only_when_advertised(queue, tmp_path, monkeypatch):
    config, _ = queue
    platform = ExternalJobPlatform(config)
    cwd = tmp_path / 'recover-fence-job'
    cwd.mkdir()
    job_spec = spec(tmp_path, command=('/bin/true',))
    job_spec = replace(job_spec, cwd=cwd)
    calls = []
    capabilities = []

    def invoke(request):
        calls.append((request['action'], request.get('fence_if_missing')))
        if request['action'] == 'submit':
            raise RuntimeError('lost reply')
        if request['action'] == 'probe':
            return {'available': True, 'capabilities': list(capabilities)}
        if request['action'] == 'recover':
            if request.get('fence_if_missing'):
                return {'found': True, 'scheduler_id': 'fenced-1'}
            return {'found': False}
        raise AssertionError(f'unexpected action: {request}')

    monkeypatch.setattr(platform, '_invoke', invoke)
    with pytest.raises(RuntimeError, match='lost reply'):
        platform.start(job_spec)

    calls.clear()
    assert platform.recover_receipt('job_1', cwd) is None
    assert calls == [('recover', None), ('probe', None)]

    capabilities.append('recover_fence')
    calls.clear()
    receipt = platform.recover_receipt('job_1', cwd)
    assert receipt is not None
    assert receipt.metadata['scheduler_id'] == 'fenced-1'
    assert receipt.metadata['recovered'] is True
    assert calls == [('recover', None), ('probe', None), ('recover', True)]


@pytest.mark.usefixtures("execution_target_fixture")
def test_public_acceptance_command_works_without_importing_installer_into_core(queue, tmp_path):
    from research_agent.public.execution import accept
    report = accept(Path(os.environ['CORAGENT_JOB_CONFIG']), ROOT,
                    tmp_path / 'public-acceptance', ['local/main'], 10)
    assert report['schema_version'] == 'coragent-job-readiness/1'
    assert report['configuration_sha256']
    assert report['external_services'] == 'not_checked'


@pytest.mark.parametrize('previous', [None, False, True])
def test_cached_terminal_status_cannot_change_live_batch_capabilities(queue, tmp_path, monkeypatch, previous):
    config, _ = queue
    platform = ExternalJobPlatform(config)
    receipt = platform.start(spec(tmp_path, command=('/bin/true',)))
    diagnostics = {'detail': 'saved'}
    if previous is not None:
        diagnostics['status_many'] = previous
    path = Path(receipt.cwd) / 'status.json'
    path.write_text(json.dumps({'job_id': receipt.job_id, 'state': 'failed', 'platform': receipt.platform,
                                'diagnostics': diagnostics}))
    rejected = replace(receipt, metadata={**receipt.metadata, 'submission_error': {'message': 'rejected'}})
    monkeypatch.setattr(platform, '_invoke', lambda _: pytest.fail('unexpected handler request'))
    cached, rejected_status = platform.statuses([receipt, rejected], batch_confirmed=True)
    assert cached.diagnostics == {'detail': 'saved'}
    assert 'status_many' not in rejected_status.diagnostics
    assert json.loads(path.read_text())['diagnostics'] == diagnostics
