"""Execute remote wrappers with real shells/rsync and a local scheduler fixture."""

from tests.support.platforms import execution_config
from dataclasses import replace
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys

import pytest

from research_agent.jobs import JobOutput, JobSpec, JobState, ExternalJobPlatform
from research_agent.jobs.config_contract import job_config_schema, resolve_submission, validate_job_config
from research_agent.jobs import transport as transport_module
from research_agent.jobs.transport import SSHTransport


@pytest.fixture
def cluster(tmp_path, monkeypatch):
    target = tmp_path / 'cluster files'
    target.mkdir()
    binaries = tmp_path / 'scheduler'
    binaries.mkdir()
    source = Path(__file__).with_name('batch_queue_fixture.py').read_text()
    for name in ('qsub', 'qstat', 'qdel', 'sbatch', 'squeue', 'sacct', 'scancel'):
        path = binaries / name
        path.write_text('#!' + sys.executable + '\n' + source)
        path.chmod(0o700)
    monkeypatch.setenv('BATCH_FIXTURE_ROOT', str(binaries))
    scheduler_env = {**os.environ, 'PATH': str(binaries) + ':' + os.defpath,
                     'FIXTURE_PROVIDER_SECRET': 'must-not-reach-calculation', 'PYTHONPATH': '/fixture/host-only'}
    calls = []
    original_capture = transport_module._capture
    def transport(argv, *, timeout, **kwargs):
        calls.append((list(argv), timeout))
        if argv[0] == 'ssh':
            script = shlex.split(argv[-1])[2]
            return original_capture(['/bin/sh', '-c', script], timeout=timeout, env=scheduler_env)
        assert argv[0] == 'rsync'
        # Preserve real rsync flags/filters while replacing only SSH transport.
        local = list(argv)
        index = local.index('-e')
        del local[index:index+2]
        local = [value.removeprefix('fixture:') for value in local]
        return original_capture(local, timeout=timeout)
    config = {'executor': 'external', 'transport': 'ssh', 'ssh_host': 'fixture', 'work_root': str(target), 'handler': [sys.executable, str(Path(__file__).resolve().parents[2] / 'packs/batch-schedulers/batch-schedulers/scripts/batch.py'), 'torque'], 'allowed_queues': ['batch'], 'transfer_timeout_seconds': 900}
    # All runtime-created transports (including installation acceptance) use the simulation.
    original_init = SSHTransport.__init__
    def init(self, config, **kwargs):
        original_init(self, config, capture=transport)
    monkeypatch.setattr(SSHTransport, '__init__', init)
    platform = ExternalJobPlatform(config)
    return platform, calls, target


def job(tmp_path, *, code='pass', job_id='job_1', resources=None, **kwargs):
    cwd = tmp_path / 'local'
    cwd.mkdir(parents=True)
    return JobSpec(command=(sys.executable, '-c', code), cwd=cwd, job_id=job_id,
                   metadata={'queue': 'batch', 'resources': resources or {}}, **kwargs)


def test_remote_process_has_declared_environment_scratch_stdin_and_resources(cluster, tmp_path):
    platform, calls, target = cluster
    spec = job(tmp_path, resources={'cpus': 2, 'memory_mb': 128, 'walltime': '00:00:20'},
               timeout_seconds=10, env={'GAUSS_SCRDIR': '{scratch}', 'LITERAL': 'quoted\n$(must-not-run)'},
               outputs=(JobOutput('observed.json', required=True),), code='''import json,os,sys
from pathlib import Path
Path('observed.json').write_text(json.dumps({'input':sys.stdin.read(),'env':dict(os.environ)}))
# A calculation must not replace the control-plane spec or receipt on fetch.
Path('spec.json').write_text('forged')
Path('receipt.json').write_text('forged')
Path('status.json').write_text('forged')
''')
    source = spec.cwd / 'data.txt'
    source.write_text('staged stdin')
    spec = replace(spec, stdin=source, inputs=(source,), metadata={**spec.metadata,
                   'execution_binding': {'binding': {'scratch_root': str(target / 'scratch')}}})
    receipt = platform.start(spec)
    assert platform.status(receipt).state == JobState.SUCCEEDED
    result = platform.collect(receipt)
    assert result['output_validation']['complete']
    observed = json.loads((spec.cwd / 'observed.json').read_text())
    assert observed['input'] == 'staged stdin'
    env = observed['env']
    assert 'FIXTURE_PROVIDER_SECRET' not in env and 'PYTHONPATH' not in env
    assert env['LITERAL'] == 'quoted\n$(must-not-run)'
    assert env['TMPDIR'] == env['GAUSS_SCRDIR'] == receipt.metadata['scratch_path']
    assert Path(env['TMPDIR']).is_relative_to(target / 'scratch')
    assert env['OMP_NUM_THREADS'] == env['MKL_NUM_THREADS'] == env['OPENBLAS_NUM_THREADS'] == '2'
    assert json.loads((spec.cwd / 'spec.json').read_text())['metadata']['resources'] == spec.metadata['resources']
    assert json.loads((spec.cwd / 'receipt.json').read_text())['job_id'] == receipt.job_id
    assert json.loads((spec.cwd / 'status.json').read_text())['state'] == 'succeeded'
    args = json.loads((Path(receipt.metadata['remote_dir']) / 'qsub-arguments.json').read_text())
    assert 'nodes=1:ppn=2' in args and 'mem=128mb' in args and 'walltime=00:00:10' in args
    assert args[args.index('-m') + 1] == 'n' and args[args.index('-r') + 1] == 'n'
    assert {timeout for args, timeout in calls if args[0] == 'rsync'} == {900}
    assert {timeout for args, timeout in calls if args[0] == 'ssh'} == {60}


@pytest.mark.parametrize('timeout,code,expected', [
    (.15, 'import time; time.sleep(30)', JobState.TIMED_OUT),
    (5, 'raise SystemExit(124)', JobState.FAILED),
    (None, 'raise SystemExit(124)', JobState.FAILED),
])
def test_remote_timeout_keeps_real_program_exit_distinct(cluster, tmp_path, timeout, code, expected):
    platform, _, _ = cluster
    receipt = platform.start(job(tmp_path, code=code, timeout_seconds=timeout))
    assert platform.status(receipt).state == expected


def test_same_job_name_in_different_workspaces_has_distinct_remote_execution(cluster, tmp_path):
    platform, _, _ = cluster
    first = platform.start(job(tmp_path / 'first', code='pass'))
    assert platform.status(first).state == JobState.SUCCEEDED
    second = platform.start(job(tmp_path / 'second', code='raise SystemExit(17)'))
    assert first.metadata['remote_dir'] != second.metadata['remote_dir']
    assert platform.status(second).state == JobState.FAILED
    assert platform.status(first).state == JobState.SUCCEEDED


def test_lost_submit_response_recovers_scoped_directory_without_resubmission(cluster, tmp_path, monkeypatch):
    platform, _, _ = cluster
    run = platform.run_command
    def lose_response(script, **kwargs):
        result = run(script, **kwargs)
        if '"action": "submit"' in script:
            raise subprocess.TimeoutExpired('fixture ssh', 1)
        return result
    monkeypatch.setattr(platform, 'run_command', lose_response)
    spec = job(tmp_path)
    with pytest.raises(subprocess.TimeoutExpired):
        platform.start(spec)
    recovered = platform.recover_receipt(spec.job_id, spec.cwd)
    saved = json.loads((spec.cwd / 'spec.json').read_text())
    assert recovered.metadata['remote_dir'] == saved['remote_dir']
    assert recovered.metadata['external_request'] == saved['metadata']['external_request']
    assert platform.status(recovered).state == JobState.SUCCEEDED
    assert (Path(recovered.metadata['remote_dir']) / 'submission-count').read_text() == '1'
    with pytest.raises(ValueError, match='reconcile instead of resubmitting'):
        platform.start(spec)


def test_raw_job_submission_resolves_defaults_before_recording_attempt(tmp_path, monkeypatch):
    from research_agent.research.workspace import initialize_workspace
    from research_agent.research.workspace import admit_research_workspace
    from research_agent.application.job_state import execution
    from research_agent.application.execution import dispatch
    root = tmp_path / 'workspace'
    initialize_workspace(root, 'resources_test', 'research')
    admit_research_workspace(root)
    config = tmp_path / 'defaults.toml'
    config.write_text('[execution]\nschema_version = 2\ndefault_platform="local"\n[execution.platforms.local]\ndefault_scheduler = "main"\nschedulers.main.executor = "qrun"\nschedulers.main.handler = ["qrun", "handler"]\ntransport = "local"\nstorage.work_root = "/fixture/qrun/jobs"\n[execution.platforms.local.schedulers.main.submission.resources]\ncpus=1\nmemory_mb=256\nwalltime="00:00:15"\n')
    monkeypatch.setenv('CORAGENT_JOB_CONFIG', str(config))
    request = {'root': str(root), 'request_id': 'job_1',
               'command': ['/bin/true'], 'metadata': {'resources': {'memory_mb': 128}}}
    result = dispatch('start', request)
    expected = {'cpus': 1, 'memory_mb': 128, 'walltime': '00:00:15'}
    assert result['metadata']['resources'] == expected
    state = execution(root, result["job_id"])
    assert state['metadata']['resources'] == expected
    # A later default change must not alter a previously accepted Job or start it again.
    config.write_text(config.read_text().replace('cpus=1', 'cpus=2'))
    assert dispatch('start', request)['metadata']['resources'] == expected


@pytest.mark.parametrize('executor,transport,submission', [
    ('qrun', 'local', {'queue': 'batch'}),
    ('qrun', 'local', {'resources': {'select': '1:ncpus=2'}}),
    ('pbs', 'ssh', {'resources': {'select': '1:ncpus=2', 'cpus': 2}}),
    ('pbs', 'ssh', {'resources': {'walltime': '00:00:00'}}),
])
def test_runtime_and_schema_agree_on_scheduler_resource_errors(executor, transport, submission):
    from jsonschema import Draft202012Validator
    target = {'executor': executor, 'transport': transport, 'work_root': '/srv/jobs',
              'handler': ['/bin/true'], 'submission': submission}
    if transport == 'ssh':
        target['ssh_host'] = 'fixture'
    config = {'execution': execution_config('test', {'test': target})}
    if executor == 'qrun':
        # Core treats adapter names as opaque. Qrun owns its constraints.
        from tests.support.qrun_module import qrun
        validate_job_config(config)
        assert not list(Draft202012Validator(job_config_schema()).iter_errors(config))
        with pytest.raises(qrun.RequestError, match='Qrun'):
            qrun.Queue.validate_request(None, submission)
        return
    with pytest.raises(ValueError, match='Qrun|use PBS|walltime'):
        validate_job_config(config)
    assert list(Draft202012Validator(job_config_schema()).iter_errors(config))


def test_submission_merges_target_backend_and_requested_resources_once():
    config = validate_job_config({'execution': execution_config('cluster', {'cluster': {'executor': 'external', 'transport': 'ssh', 'ssh_host': 'fixture', 'work_root': '/scratch/jobs', 'handler': ['/bin/true'], 'allowed_queues': ['batch'], 'submission': {'queue': 'batch', 'resources': {'cpus': 8, 'memory_mb': 1000, 'walltime': '00:05:00'}}, 'bindings': {'method': {'command': ['/bin/true'], 'submission': {'resources': {'cpus': 2}}}}}})})
    result = resolve_submission(config, 'cluster/main', 'method', requested={'resources': {'memory_mb': 500}})
    assert result == {'queue': 'batch', 'resources': {'cpus': 2, 'memory_mb': 500, 'walltime': '00:05:00'}}
    with pytest.raises(ValueError, match='not allowed'):
        resolve_submission(config, 'cluster/main', 'method', requested={'queue': 'other'})


def test_repeated_transfer_repairs_same_size_same_timestamp_destination(cluster, tmp_path):
    import os
    platform, calls, remote = cluster
    source = remote / 'result.txt'
    source.write_text('correct')
    destination = tmp_path / 'recovered.txt'
    destination.write_text('partial')
    os.utime(destination, ns=(source.stat().st_atime_ns, source.stat().st_mtime_ns))
    assert platform.transport.pull(str(source), destination)
    assert destination.read_text() == 'correct'
    assert not (tmp_path / '.coragent-transfer').exists()
