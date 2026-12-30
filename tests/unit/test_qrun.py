"""Deterministic Qrun lifecycle and failure-window tests; no remote systems."""

from tests.support.platforms import execution_config
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import shlex
import socket

import pytest
from jsonschema import Draft202012Validator

from tests.support.qrun_module import qrun
from research_agent.jobs.config_contract import (validate_job_config, job_config_schema,
    configuration_document, resolve_submission, binding_digest)
from research_agent.jobs.external import ExternalJobPlatform
from research_agent.jobs.models import JobSpec, JobOutput, JobState


class Runtime:
    def __init__(self, root):
        self.root = root
        self.units = {}
        self.starts = []
        self.stops = []
        self.fail_start = False
        self.unreachable = False

    def probe(self):
        if self.unreachable:
            raise RuntimeError('unreachable')

    def start(self, job):
        self.starts.append(job['id'])
        self.units[job['id']] = {'state': 'running'}
        if self.fail_start:
            raise RuntimeError('lost launch response')

    def inspect(self, job):
        self.probe()
        return self.units.get(job['id'], {'state': 'missing'})

    def stop(self, job):
        self.stops.append(job['id'])
        self.units[job['id']] = {'state': 'finished', 'result': 'signal', 'exit_code': 15}

    def cleanup(self, job):
        self.units.pop(job['id'], None)
        return True

    def finish(self, job, *, code=0, state=None):
        qrun.atomic_json(self.root / 'jobs' / job['id'] / 'result.json', {
            'state': state or ('failed' if code else 'succeeded'), 'exit_code': code})
        self.units[job['id']] = {'state': 'finished', 'result': 'success', 'exit_code': code}


@pytest.fixture
def pool(tmp_path):
    root, work = tmp_path / 'queue', tmp_path / 'work'
    qrun.initialize(root, 4, 4096, [str(work)])
    runtime = Runtime(root)
    queue = qrun.Queue(root, runtime=runtime)
    yield queue, runtime, work
    queue.close()


def request(work, name='first', *, cpus=2, memory=1024, script='exit 0', timeout=None):
    directory = work / name
    directory.mkdir(exist_ok=True)
    executable = directory / 'run.sh'
    executable.write_text(script + '\n')
    return {'schema_version': qrun.PROTOCOL, 'action': 'submit', 'request_id': name,
            'job_id': 'job_1', 'cwd': str(directory), 'script': str(executable),
            'resources': {'cpus': cpus, 'memory_mb': memory}, 'timeout_seconds': timeout}


def status(queue, req):
    return queue.handle({**req, 'action': 'status'})


def _unit_record(job):
    return (f"Id={job['unit']}\nDescription=Qrun {job['id']}\nLoadState=loaded\n"
            f"ActiveState=active\nSubState=running\nControlGroup=/test/{job['id']}\n")


def test_tick_batches_systemd_units_without_rewriting_steady_state(pool, monkeypatch):
    queue, _, work = pool
    for i in range(4):
        queue.handle(request(work, f'unit-{i}', cpus=1))
    queue.tick()
    jobs = queue.rows()
    queue.runtime = qrun.Systemd(queue.root)
    calls = []

    def show(argv):
        calls.append(argv)
        assert argv[:3] == ['systemctl', '--user', 'show']
        assert argv[3:-1] == [job['unit'] for job in jobs]
        assert 'Id' in argv[-1].split('=')[1].split(',')
        return subprocess.CompletedProcess(argv, 0, '\n'.join(map(_unit_record, reversed(jobs))), '')

    monkeypatch.setattr(queue.runtime, 'command', show)
    queue.tick()
    assert len(calls) == 1
    assert [job['state'] for job in queue.rows()] == ['running'] * 4
    for job in jobs:
        identity = qrun.read_json(queue.directory(job) / 'unit.json')
        assert identity['unit'] == job['unit']
        assert identity['group'] == '/test/' + job['id']
    writes = queue.connection.total_changes
    atomic_json = qrun.atomic_json

    def check_write(path, value):
        assert path.name != 'unit.json'
        atomic_json(path, value)

    monkeypatch.setattr(qrun, 'atomic_json', check_write)
    queue.tick()
    assert len(calls) == 2
    assert queue.connection.total_changes == writes


@pytest.mark.parametrize('fault', ['missing', 'duplicate', 'wrong-owner', 'timeout'])
def test_batch_observation_failure_retains_allocation_and_recovers(pool, monkeypatch, fault):
    queue, runtime, work = pool
    for i in range(3):
        queue.handle(request(work, f'unit-{i}'))
    queue.tick()
    first, second, _ = queue.rows()
    queue.runtime = qrun.Systemd(queue.root)
    records = [_unit_record(first), _unit_record(second)]

    def show(argv):
        if fault == 'timeout':
            raise subprocess.TimeoutExpired(argv, 15)
        lines = list(records)
        if fault == 'missing':
            lines.pop()
        elif fault == 'duplicate':
            lines.append(lines[1])
        elif fault == 'wrong-owner':
            lines[1] = lines[1].replace(second['id'], first['id'])
        return subprocess.CompletedProcess(argv, 0, '\n'.join(lines), '')

    monkeypatch.setattr(queue.runtime, 'command', show)
    queue.tick()
    assert [job['state'] for job in queue.rows()] == [
        'unknown' if fault == 'timeout' else 'running', 'unknown', 'queued']
    assert len(runtime.starts) == 2
    writes = queue.connection.total_changes
    queue.tick()
    assert queue.connection.total_changes == writes
    fault = None
    queue.tick()
    assert [job['state'] for job in queue.rows()] == ['running', 'running', 'queued']
    assert all(job['error'] is None for job in queue.rows())


def test_systemd_timeout_is_scoped_to_one_chunk(tmp_path, monkeypatch):
    runtime = qrun.Systemd(tmp_path)
    units = [f'test-{i}.service' for i in range(129)]
    calls = []

    def show(argv):
        calls.append(argv[3:-1])
        if len(calls) == 1:
            raise subprocess.TimeoutExpired(argv, 15)
        return subprocess.CompletedProcess(argv, 0, 'Id=test-128.service\nLoadState=not-found\n', '')

    monkeypatch.setattr(runtime, 'command', show)
    snapshot = runtime.unit_snapshot(units)
    assert calls == [units[:128], units[128:]]
    with pytest.raises(RuntimeError, match='TimeoutExpired') as caught:
        runtime.inspect({'unit': units[0]}, snapshot=snapshot)
    assert units[1] not in str(caught.value)
    assert runtime.inspect({'unit': units[-1], 'id': 'last'}, snapshot=snapshot) == {'state': 'missing'}


def test_batch_completion_rechecks_ownership_before_cleanup(pool, monkeypatch):
    queue, runtime, work = pool
    for i in range(2):
        queue.handle(request(work, f'unit-{i}'))
    queue.tick()
    first, second = queue.rows()
    runtime.finish(first)
    queue.runtime = qrun.Systemd(queue.root)
    calls = []

    def show(argv):
        assert argv[:3] == ['systemctl', '--user', 'show']
        calls.append(argv[3:-1])
        done = _unit_record(first).replace('SubState=running', 'SubState=exited')
        # A later ownership check must not reuse the polling snapshot.
        output = done + '\n' + _unit_record(second) if len(calls) == 1 else done.replace('Qrun ', 'Foreign ')
        return subprocess.CompletedProcess(argv, 0, output, '')

    monkeypatch.setattr(queue.runtime, 'command', show)
    monkeypatch.setattr(queue.runtime, 'group_empty', lambda group: True)
    queue.tick()
    assert calls == [[first['unit'], second['unit']], [first['unit']]]
    assert [(row['state'], row['cleaned']) for row in queue.rows()] == [('succeeded', 0), ('running', 0)]


def test_queue_socket_accepts_monitor_burst_between_ticks(tmp_path, monkeypatch):
    monkeypatch.setenv('XDG_RUNTIME_DIR', os.environ['CORAGENT_TEST_SOCKET_ROOT'])
    address = qrun.socket_path(tmp_path)
    clients = []
    try:
        with qrun.QueueServer(str(address), qrun.socketserver.BaseRequestHandler):
            for _ in range(24):
                client = socket.socket(socket.AF_UNIX)
                clients.append(client)
                client.setblocking(False)
                client.connect(str(address))
    finally:
        for client in clients:
            client.close()
        address.unlink(missing_ok=True)


def test_missing_submission_fence_survives_restart_prune_and_late_submit(pool):
    queue, runtime, work = pool
    req = request(work)
    assert queue.handle({**req, 'action': 'recover'}) == {'found': False}
    recovered = queue.handle({**req, 'action': 'recover', 'fence_if_missing': True})
    assert recovered['submission_fenced'] is True
    restored = qrun.Queue(queue.root, runtime=runtime)
    try:
        restored.handle({'schema_version': qrun.PROTOCOL, 'action': 'prune', 'keep_last': 0})
        assert restored.handle(req)['scheduler_id'] == recovered['scheduler_id']
        restored.tick()
        assert status(restored, req)['state'] == 'cancelled'
        assert status(restored, req)['started_at'] is None
        assert len(restored.rows()) == 1
        assert runtime.starts == runtime.stops == []
        with pytest.raises(qrun.RequestError, match='different content'):
            restored.handle({**req, 'resources': {'cpus': 1, 'memory_mb': 128}})
    finally:
        restored.close()


def test_prune_keep_last_does_not_count_submission_fences_against_real_jobs(pool):
    queue, runtime, work = pool
    real_req = request(work, 'real-job')
    real_submitted = queue.handle(real_req)
    queue.tick()
    runtime.finish(queue.rows()[0], code=0)
    queue.tick()
    assert status(queue, real_req)['state'] == 'succeeded'

    fence_req = request(work, 'fenced-job')
    fenced = queue.handle({**fence_req, 'action': 'recover', 'fence_if_missing': True})
    assert fenced['submission_fenced'] is True

    pruned = queue.handle({'schema_version': qrun.PROTOCOL, 'action': 'prune', 'keep_last': 1})
    assert pruned == {'pruned': 0, 'retained': 2}
    assert {row['request_id'] for row in queue.rows()} == {'real-job', 'fenced-job'}
    assert status(queue, real_req)['scheduler_id'] == real_submitted['scheduler_id']


def test_recovery_fence_preserves_an_already_accepted_job(pool):
    queue, runtime, work = pool
    req = request(work)
    submitted = queue.handle(req)
    recovered = queue.handle({**req, 'action': 'recover', 'fence_if_missing': True})
    assert recovered == {'found': True, 'scheduler_id': submitted['scheduler_id']}
    queue.tick()
    assert status(queue, req)['state'] in {'submitted', 'running'}
    assert len(runtime.starts) == 1


@pytest.mark.parametrize('accepted', [False, True])
def test_external_recovery_resolves_missing_receipt_without_dispatch_replay(pool, tmp_path, accepted):
    queue, runtime, work = pool
    platform = ExternalJobPlatform({'executor': 'qrun', 'transport': 'local',
                                   'work_root': str(work), 'handler': ['qrun', 'handler']})
    calls = []

    def invoke(req):
        calls.append(req['action'])
        if req['action'] == 'submit':
            if accepted:
                queue.handle(req)
            raise RuntimeError('lost response')
        return queue.handle(req)

    platform._invoke = invoke
    cwd = tmp_path / 'controller'
    cwd.mkdir()
    spec = JobSpec(command=('/bin/true',), cwd=cwd, job_id='job_1',
                   metadata={'resources': {'cpus': 1, 'memory_mb': 256}})
    with pytest.raises(RuntimeError, match='lost response'):
        platform.start(spec)
    receipt = platform.recover_receipt('job_1', cwd)
    assert platform.status(receipt).state == (JobState.QUEUED if accepted else JobState.CANCELLED)
    assert calls.count('submit') == 1
    assert len(queue.rows()) == 1
    assert platform.recover_receipt('job_1', cwd).metadata['scheduler_id'] == receipt.metadata['scheduler_id']


def test_client_retries_full_accept_queue_before_sending(tmp_path, monkeypatch):
    address = str(tmp_path / 'socket')
    monkeypatch.setattr(qrun, 'socket_path', lambda root: address)
    server = socket.socket(socket.AF_UNIX)
    blockers = []
    requests = []
    try:
        server.bind(address)
        server.listen(1)
        server.settimeout(3)
        for _ in range(2):
            peer = socket.socket(socket.AF_UNIX)
            peer.settimeout(1)
            peer.connect(address)
            blockers.append(peer)

        def drain():
            time.sleep(.1)
            for _ in blockers:
                peer, _ = server.accept()
                peer.close()
            peer, _ = server.accept()
            with peer, peer.makefile('rb') as stream:
                requests.append(json.loads(stream.readline()))
                peer.sendall(b'{"scheduler_id":"1"}\n')

        with ThreadPoolExecutor(max_workers=1) as executor:
            worker = executor.submit(drain)
            assert qrun.client(tmp_path, {'action': 'submit'}, timeout=2)['scheduler_id'] == '1'
            worker.result()
        assert requests == [{'action': 'submit'}]
    finally:
        for peer in blockers:
            peer.close()
        server.close()


def test_client_full_accept_queue_timeout_is_not_submitted(tmp_path, monkeypatch):
    address = str(tmp_path / 'socket')
    monkeypatch.setattr(qrun, 'socket_path', lambda root: address)
    with socket.socket(socket.AF_UNIX) as server:
        server.bind(address)
        server.listen(0)
        with socket.socket(socket.AF_UNIX) as blocker:
            blocker.connect(address)
            started = time.monotonic()
            with pytest.raises(qrun.QueryError) as failure:
                qrun.client(tmp_path, {'action': 'submit'}, timeout=.1)
            assert failure.value.error['action_outcome'] == 'not_submitted'
            assert time.monotonic() - started < 1


def test_handler_connection_failure_preserves_non_submission_evidence(tmp_path):
    reply = subprocess.run([sys.executable, '-B', qrun.__file__, '--state-dir', str(tmp_path), 'handler'],
                           input=json.dumps({'action': 'submit'}), capture_output=True, text=True, check=True)
    assert json.loads(reply.stdout)['error']['action_outcome'] == 'not_submitted'


def test_client_does_not_reconnect_after_request_sent(tmp_path, monkeypatch):
    address = str(tmp_path / 'socket')
    monkeypatch.setattr(qrun, 'socket_path', lambda root: address)
    with socket.socket(socket.AF_UNIX) as server:
        server.bind(address)
        server.listen(2)
        server.settimeout(.2)

        def lose_reply():
            peer, _ = server.accept()
            with peer, peer.makefile('rb') as stream:
                assert json.loads(stream.readline()) == {'action': 'submit'}

        with ThreadPoolExecutor(max_workers=1) as executor:
            worker = executor.submit(lose_reply)
            with pytest.raises(json.JSONDecodeError):
                qrun.client(tmp_path, {'action': 'submit'}, timeout=1)
            worker.result()
        with pytest.raises(TimeoutError):
            server.accept()


def test_fifo_reserves_cpu_and_memory_and_releases_only_after_exit(pool):
    queue, runtime, work = pool
    requests = [request(work, 'first', memory=3072), request(work, 'second', cpus=3),
                request(work, 'third', cpus=1)]
    for req in requests:
        queue.handle(req)
    queue.tick()
    assert len(runtime.starts) == 1
    assert status(queue, requests[1])['state'] == status(queue, requests[2])['state'] == 'queued'
    runtime.finish(queue.rows()[0])
    queue.tick()
    assert len(runtime.starts) == 3
    assert status(queue, requests[0])['execution_finished'] is True


@pytest.mark.parametrize('resources', [dict(cpus=5, memory_mb=1), dict(cpus=1, memory_mb=4097),
    dict(cpus=True, memory_mb=1), dict(cpus=1), dict(cpus=1, memory_mb=1, gpus=1),
    dict(cpus=1, memory_mb=1, select='1:ncpus=1')])
def test_invalid_allocation_is_conclusively_rejected(pool, resources):
    queue, runtime, work = pool
    answer = qrun.response(queue, {**request(work), 'resources': resources})
    assert answer['error']['action_outcome'] == 'not_submitted'
    assert queue.rows() == [] and runtime.starts == []


def test_response_loss_and_daemon_restart_do_not_resubmit(pool):
    queue, runtime, work = pool
    req = request(work)
    first = queue.handle(req)
    runtime.fail_start = True
    queue.tick()
    with qrun.lock(queue.root / 'test.lock'):
        restored = qrun.Queue(queue.root, runtime=runtime)
        try:
            assert restored.handle(req) == first
            recovered = restored.handle({**req, 'action': 'recover'})
            assert recovered['found'] and recovered['scheduler_id'] == first['scheduler_id']
            restored.tick()
            assert status(restored, req)['state'] == 'running'
            assert first['scheduler_id'] == '1'
            assert runtime.starts == [queue.rows()[0]['id']]
        finally:
            restored.close()


def test_missing_or_unreachable_unit_retains_capacity(pool):
    queue, runtime, work = pool
    first, second = request(work, cpus=4), request(work, 'second')
    queue.handle(first)
    queue.handle(second)
    queue.tick()
    runtime.units.clear()
    queue.tick()
    assert status(queue, first)['state'] == 'unknown'
    assert status(queue, second)['state'] == 'queued'
    runtime.unreachable = True
    queue.tick()
    assert len(runtime.starts) == 1


def test_finished_wrapper_with_live_descendant_retains_allocation(pool):
    queue, runtime, work = pool
    first, second = request(work, cpus=4), request(work, 'second')
    queue.handle(first)
    queue.handle(second)
    queue.tick()
    job = queue.rows()[0]
    qrun.atomic_json(queue.directory(job) / 'result.json', {'state': 'succeeded', 'exit_code': 0})
    queue.tick()
    assert runtime.stops == [job['id']]
    assert status(queue, second)['state'] == 'queued'
    queue.tick()
    assert status(queue, first)['state'] == 'succeeded'
    assert len(runtime.starts) == 2


def test_queued_cancel_and_duplicate_submit_never_launch(pool):
    queue, runtime, work = pool
    req = request(work)
    receipt = queue.handle(req)
    assert queue.handle({**req, 'action': 'cancel'})['accepted']
    assert queue.handle(req) == receipt
    queue.tick()
    assert status(queue, req)['state'] == 'cancelled'
    assert runtime.starts == []


def test_cancel_is_durable_and_requires_termination(pool):
    queue, runtime, work = pool
    req = request(work)
    queue.handle(req)
    queue.tick()
    queue.handle({**req, 'action': 'cancel'})
    assert not status(queue, req)['execution_finished']
    queue.tick()
    assert not status(queue, req)['execution_finished']
    queue.tick()
    assert status(queue, req)['state'] == 'cancelled'


def test_late_launch_is_fenced_after_cancellation(pool):
    queue, runtime, work = pool
    marker = work / 'must-not-exist'
    req = request(work, script='touch ' + str(marker))
    queue.handle(req)
    queue.tick()
    runtime.units.clear()
    queue.handle({**req, 'action': 'cancel'})
    queue.tick()
    assert status(queue, req)['state'] == 'cancelled'
    job = queue.rows()[0]
    completed = subprocess.run([sys.executable, '-B', qrun.__file__, '--state-dir', str(queue.root), '_run', job['id']])
    assert completed.returncode == 1
    assert not marker.exists()


def test_completion_wins_a_cancel_race(pool):
    queue, runtime, work = pool
    req = request(work)
    queue.handle(req)
    queue.tick()
    runtime.finish(queue.rows()[0])
    queue.handle({**req, 'action': 'cancel'})
    queue.tick()
    assert status(queue, req)['state'] == 'succeeded'


@pytest.mark.parametrize('native_result', ['portable-exit', 'success'])
@pytest.mark.parametrize('state,code,error', [
    ('succeeded', 0, None), ('failed', 7, 'worker failure'),
])
def test_result_published_during_inspection_is_used(pool, monkeypatch, native_result, state, code, error):
    queue, runtime, work = pool
    req = request(work)
    queue.handle(req)
    queue.tick()
    job = queue.rows()[0]
    result_path = queue.directory(job) / 'result.json'
    assert not result_path.exists()

    def inspect(current):
        assert current['id'] == job['id']
        qrun.atomic_json(result_path, {
            'state': state, 'exit_code': code, 'error': error, 'descendants_reaped': True,
        })
        return {'state': 'finished', 'result': native_result}

    monkeypatch.setattr(runtime, 'inspect', inspect)
    queue.tick()
    outcome = status(queue, req)
    assert outcome['execution_finished']
    assert outcome['state'] == state
    assert outcome['exit_code'] == code
    assert outcome['error'] == error


def test_reboot_fails_without_rerunning_and_releases_resources(pool, monkeypatch):
    queue, runtime, work = pool
    req = request(work)
    queue.handle(req)
    queue.tick()
    monkeypatch.setattr(qrun, 'boot_id', lambda: 'another-boot')
    queue.tick()
    assert status(queue, req)['state'] == 'failed'
    assert len(runtime.starts) == 1


def test_changed_payload_or_foreign_execution_id_cannot_cancel(pool):
    queue, runtime, work = pool
    req = request(work)
    queue.handle(req)
    for changed in ({'resources': {'cpus': 1, 'memory_mb': 1}}, {'scheduler_id': 'another'}):
        answer = qrun.response(queue, {**req, **changed, 'action': 'cancel'})
        assert answer['error']['action_outcome'] == 'unknown'
    assert queue.rows()[0]['cancel'] == 0


def test_simultaneous_duplicate_submissions_have_one_identity(pool):
    queue, runtime, work = pool
    req = request(work)
    # Daemon serializes requests; SQLite UNIQUE also protects accidental duplicate writers.
    def submit():
        other = qrun.Queue(queue.root, runtime=runtime)
        try:
            try:
                return other.handle(req)['scheduler_id']
            except qrun.sqlite3.IntegrityError:
                return other.handle(req)['scheduler_id']
        finally:
            other.close()
    with ThreadPoolExecutor(max_workers=4) as workers:
        identities = list(workers.map(lambda _: submit(), range(8)))
    assert len(set(identities)) == len(queue.rows()) == 1


@pytest.mark.parametrize('code,expected', [(0, 'succeeded'), (3, 'failed'), (124, 'failed')])
def test_real_wrapper_exit_is_saved_independently_of_unit(pool, code, expected):
    queue, runtime, work = pool
    req = request(work, script='exit ' + str(code))
    queue.handle(req)
    queue.tick()
    job = queue.rows()[0]
    subprocess.run([sys.executable, '-B', qrun.__file__, '--state-dir', str(queue.root), '_run', job['id']], check=False)
    runtime.units[job['id']] = {'state': 'finished', 'result': 'success'}
    queue.tick()
    assert status(queue, req)['state'] == expected
    assert status(queue, req)['exit_code'] == code


def test_real_timeout_terminates_job(pool):
    queue, runtime, work = pool
    req = request(work, script='sleep 60', timeout=0.1)
    queue.handle(req)
    queue.tick()
    job = queue.rows()[0]
    subprocess.run([sys.executable, '-B', qrun.__file__, '--state-dir', str(queue.root), '_run', job['id']], check=False, timeout=5)
    runtime.units[job['id']] = {'state': 'finished', 'result': 'success'}
    queue.tick()
    assert status(queue, req)['state'] == 'timed_out'


@pytest.mark.parametrize('transport', ['local', 'ssh'])
def test_unified_configuration_normalizes_qrun(transport):
    target = {'handler': ['qrun', 'handler'], 'executor': 'qrun', 'transport': transport, 'work_root': '/srv/jobs',
              'submission': {'resources': {'cpus': 2, 'memory_mb': 1024}}}
    if transport == 'ssh':
        target['ssh_host'] = 'agent.com30'
    document = {'execution': execution_config('compute', {'compute': target})}
    Draft202012Validator(job_config_schema()).validate(document)
    settings = validate_job_config(document)
    selected = settings['targets']['compute/main']
    assert selected['executor'] == 'qrun' and selected['scheduler_entry'] == 'main'
    assert selected['handler'] == ['qrun', 'handler']
    restored = validate_job_config(configuration_document(settings))
    assert binding_digest(restored['targets']) == binding_digest(settings['targets'])


@pytest.mark.parametrize('field', [{'queue': 'batch'}, {'resources': {'select': '1:ncpus=1'}}])
def test_qrun_resource_capabilities_are_validated_by_the_adapter(field, pool):
    document = {'execution': execution_config('compute', {'compute': {'handler': ['qrun', 'handler'],
        'executor': 'qrun', 'transport': 'local', 'work_root': '/srv/jobs', 'submission': field}})}
    Draft202012Validator(job_config_schema()).validate(document)
    validate_job_config(document)
    queue, runtime, work = pool
    with pytest.raises(qrun.RequestError, match='Qrun'):
        queue.validate_request({**request(work), **field})


def test_qrun_gpu_configuration_is_accepted_by_schema():
    document = {'execution': execution_config('compute', {'compute': {'handler': ['qrun', 'handler'],
        'executor': 'qrun', 'transport': 'local', 'work_root': '/srv/jobs',
        'submission': {'resources': {'cpus': 2, 'memory_mb': 1024, 'gpus': 1}}}})}
    Draft202012Validator(job_config_schema()).validate(document)
    settings = validate_job_config(document)
    assert settings['targets']['compute/main']['submission']['resources']['gpus'] == 1


@pytest.mark.parametrize('fields', [
    {'driver': 'process', 'type': 'local'}, {'driver': 'systemd', 'type': 'local'},
    {'driver': 'local', 'type': 'local'}, {'driver': 'external', 'transport': 'local'},
    {'executor': 'process', 'transport': 'local'}, {'executor': 'systemd', 'transport': 'local'},
    {'handler': ['qrun', 'handler'], 'executor': 'qrun', 'transport': 'local', 'supervisor': 'systemd'},
    {'handler': ['qrun', 'handler'], 'executor': 'qrun', 'transport': 'local', 'scheduler': 'qrun'},
])
def test_removed_execution_configuration_is_rejected(fields):
    document = {'execution': execution_config('local', {'local': {**fields, 'work_root': '/srv/jobs'}})}
    assert not Draft202012Validator(job_config_schema()).is_valid(document)
    with pytest.raises(ValueError):
        validate_job_config(document)


def test_multiple_local_qrun_targets():
    target = {'handler': ['qrun', 'handler'], 'executor': 'qrun', 'transport': 'local', 'work_root': '/srv/jobs'}
    document = {'execution': execution_config('first', {'first': target, 'second': target})}
    assert len(validate_job_config(document)['targets']) == 2


@pytest.mark.parametrize('executor', ['pbs', 'torque', 'slurm', 'tri', 'external'])
@pytest.mark.parametrize('transport', ['local', 'ssh'])
def test_executor_selection_uses_one_public_configuration(executor, transport):
    target = {'transport': transport, 'work_root': '/srv/jobs', 'handler': ['fixture', executor]}
    if transport == 'ssh':
        target['ssh_host'] = 'fixture'
    def document(fields):
        return {'execution': execution_config('target', {'target': fields})}
    new = document({**target, 'executor': executor})
    Draft202012Validator(job_config_schema()).validate(new)
    settings = validate_job_config(new)
    assert settings['targets']['target/main']['executor'] == executor
    assert validate_job_config(configuration_document(settings))['targets'] == settings['targets']


def test_example_and_installer_publication_keep_qrun_selection(tmp_path):
    import tomllib
    from coragent_packaging.installer import _job_install
    example = Path(__file__).resolve().parents[2] / 'config/job.qrun.example.toml'
    settings = validate_job_config(tomllib.loads(example.read_text()))
    raw = _job_install.toml_bytes(configuration_document(settings))
    document = tomllib.loads(raw.decode())
    Draft202012Validator(job_config_schema()).validate(document)
    assert document['execution']['platforms']['local']['schedulers']['qrun']['executor'] == 'qrun'
    assert document['execution']['platforms']['com30']['transport'] == 'ssh'
    assert validate_job_config(document)['targets'] == settings['targets']


def test_target_installation_is_standalone_and_does_not_start_without_flag(tmp_path, monkeypatch):
    monkeypatch.setenv('XDG_CONFIG_HOME', str(tmp_path / 'config'))
    root, work = tmp_path / 'queue', tmp_path / 'jobs'
    installed = qrun.install(root, 4, 4096, [str(work)], start=False)
    assert Path(installed['program']).read_bytes() == Path(qrun.__file__).read_bytes()
    assert 'Restart=on-failure' in Path(installed['unit_path']).read_text()
    result = subprocess.run([sys.executable, '-B', installed['program'], '--help'], capture_output=True, text=True)
    assert result.returncode == 0 and 'usage: qrun ' in result.stdout
    assert Path(installed['program']).name not in result.stdout
    internal = subprocess.run([sys.executable, '-B', installed['program'], 'handler', '--help'], capture_output=True, text=True)
    assert internal.returncode == 0 and 'qrun handler' in internal.stdout
    assert not (root / 'queue.sqlite3').exists()


@pytest.mark.parametrize("legacy", [False, True])
def test_external_job_staging_collection_and_restart_use_qrun(pool, tmp_path, legacy):
    queue, runtime, work = pool
    config = {'executor': 'qrun', 'transport': 'local',
              'work_root': str(work), 'handler': ['qrun', 'handler']}
    platform = ExternalJobPlatform(config)
    platform._invoke = queue.handle
    cwd = tmp_path / 'controller'
    cwd.mkdir()
    (cwd / 'input.txt').write_text('real staged input')
    spec = JobSpec(command=('/bin/sh', '-c', 'cat input.txt > output.txt'), cwd=cwd, job_id='job_1',
        outputs=(JobOutput('output.txt', required=True),), metadata={'resources': {'cpus': 1, 'memory_mb': 256}})
    probe = platform.probe(spec)
    assert probe['queue']['capacity'] == {'cpus': 4, 'memory_mb': 4096}
    schema = json.loads((Path(__file__).resolve().parents[2] / 'contracts/commands/results.json').read_text())
    Draft202012Validator(schema['definitions']['JobExecutionProbe']).validate(probe)
    receipt = platform.start(spec)
    assert platform.status(receipt).state == JobState.QUEUED
    queue.tick()
    job = queue.rows()[0]
    subprocess.run([sys.executable, '-B', qrun.__file__, '--state-dir', str(queue.root), '_run', job['id']], check=True)
    runtime.units[job['id']] = {'state': 'finished', 'result': 'success'}
    queue.tick()
    if legacy:
        # Simulate upgrading the daemon after the calculation but before collection.
        original = json.loads(job['request'])
        with queue.connection:
            queue.connection.execute('UPDATE jobs SET fingerprint=? WHERE id=?',
                                     (qrun.Queue.fingerprint(original, legacy=True), job['id']))
    restored = ExternalJobPlatform(config)
    restored._invoke = queue.handle
    recovered = restored.recover_receipt('job_1', cwd)
    assert recovered.metadata['scheduler_id'] == receipt.metadata['scheduler_id']
    collected = restored.collect(recovered)
    assert collected['output_validation']['complete']
    assert (cwd / 'output.txt').read_text() == 'real staged input'


def test_cancel_invalidates_launch_plan_and_fences_inflight_start(pool, monkeypatch):
    queue, runtime, work = pool
    service = qrun.QueueService(queue)
    first, second = request(work), request(work, 'second')
    for req in (first, second):
        service.handle(req)
    entered, release = threading.Event(), threading.Event()
    start = runtime.start

    def slow_start(job):
        entered.set()
        assert release.wait(10)
        start(job)

    monkeypatch.setattr(runtime, 'start', slow_start)
    with ThreadPoolExecutor(1) as executor:
        tick = executor.submit(queue.tick)
        try:
            assert entered.wait(5)
            assert status(service, first)['state'] == 'submitted'
            for req in (first, second):
                assert service.handle({**req, 'action': 'cancel'})['accepted']
            assert status(service, second)['state'] == 'cancelled'
            assert (queue.directory(queue.rows()[0]) / 'cancel.json').exists()
        finally:
            release.set()
        tick.result(timeout=5)
    queue.tick()
    queue.tick()
    assert runtime.starts == [queue.rows()[0]['id']]
    assert not (queue.directory(queue.rows()[1]) / 'run.json').exists()
    assert all(status(service, req)['state'] == 'cancelled' for req in (first, second))


def test_daemon_overview_counts_history_and_preserves_live_wait_reasons(pool):
    queue, runtime, work = pool
    service = qrun.QueueService(queue)
    active, waiting, done = [request(work, name, cpus=4) for name in ('active', 'waiting', 'done')]
    for req in (active, waiting, done):
        service.handle(req)
    service.handle({**done, 'action': 'cancel'})
    queue.tick()
    runtime.unreachable = True
    queue.tick()
    overview = service.handle({**active, 'action': 'overview'})
    assert overview['states'] == {'unknown': 1, 'queued': 1, 'cancelled': 1}
    assert overview['reserved']['cpus'] == 4
    assert status(service, waiting)['diagnostics']['wait_reason']['code'] == 'insufficient_resources'
    assert status(service, done)['execution_finished']


def test_daemon_batch_reads_one_snapshot_despite_concurrent_commit(pool, monkeypatch):
    queue, _, work = pool
    service = qrun.QueueService(queue)
    req = request(work)
    service.handle(req)
    original = qrun.LedgerSnapshot.status

    def read_then_cancel(snapshot, item, view):
        result = original(snapshot, item, view)
        service.handle({**req, 'action': 'cancel'})
        return result

    monkeypatch.setattr(qrun.LedgerSnapshot, 'status', read_then_cancel)
    item = {**req, 'action': 'status'}
    results = service.handle({**req, 'action': 'status_many',
        'requests': [item, item, {**item, 'scheduler_id': '999'}]})['results']
    assert [row['state'] for row in results[:2]] == ['queued', 'queued']
    assert 'identity mismatch' in results[2]['error']['message']
    assert service.handle({**req, 'action': 'overview'})['states'] == {'cancelled': 1}
    assert status(service, req)['state'] == 'cancelled'


def test_daemon_health_is_cached_fails_closed_and_keeps_status_readable(pool, monkeypatch):
    queue, runtime, work = pool
    req = request(work)
    queue.handle(req)
    queue.config = {**queue.config, 'gpus': 1, 'gpu_ids': ['0']}
    calls = []
    monkeypatch.setattr(qrun, 'detect_gpus', lambda ids: calls.append(ids) or {'vendor': 'test'})
    service = qrun.QueueService(queue)
    probe = {**req, 'action': 'probe'}
    runtime.unreachable = True
    for _ in range(10):
        assert service.handle(probe)['gpu_probe']['vendor'] == 'test'
    assert calls == [['0']]
    service.health.sampled -= qrun.RuntimeHealth.max_age
    with pytest.raises(RuntimeError, match='stale'):
        service.handle(probe)
    service.health = qrun.RuntimeHealth(queue)
    with pytest.raises(RuntimeError, match='unreachable'):
        service.handle(probe)
    assert status(service, req)['state'] == 'queued'
    assert service.handle({**req, 'action': 'resources'})['gpu_probe']['warnings']
    assert calls == [['0']]
    runtime.unreachable = False
    service.health = qrun.RuntimeHealth(queue)
    service.last_tick -= qrun.RuntimeHealth.max_age
    with pytest.raises(RuntimeError, match='heartbeat'):
        service.handle(probe)
    assert status(service, req)['state'] == 'queued'


def test_configuration_invalidates_cached_probe_and_refreshes_in_background(pool, monkeypatch):
    queue, _, _ = pool
    service = qrun.QueueService(queue)
    probe = {'schema_version': qrun.PROTOCOL, 'action': 'probe'}
    calls = []
    monkeypatch.setattr(qrun, 'detect_gpus', lambda ids: calls.append(ids) or {'vendor': 'test'})
    service.handle({**probe, 'action': 'configure', 'gpus': 1})
    assert not calls
    with pytest.raises(RuntimeError, match='stale'):
        service.handle(probe)
    with ThreadPoolExecutor(1) as executor:
        worker = executor.submit(service.sample)
        try:
            wait_until(lambda: service.health.config is queue.config)
            assert service.handle(probe)['gpu_probe']['vendor'] == 'test'
            assert calls == [['0']]
        finally:
            service.stop.set()
            service.refresh.set()
        worker.result(timeout=5)


def test_partial_request_has_absolute_deadline(monkeypatch):
    peer, client = socket.socketpair()
    with peer, client:
        client.sendall(b'{')
        times = iter([0, 1, 6])
        monkeypatch.setattr(qrun.time, 'monotonic', lambda: next(times))
        with pytest.raises(TimeoutError, match='request timed out'):
            qrun.read_message(peer)


class BlockingRuntime(Runtime):
    def inspect(self, job):
        (self.root / 'observing').touch()
        deadline = time.monotonic() + 15
        while not (self.root / 'release').exists():
            if time.monotonic() >= deadline:
                raise AssertionError('observation was never released')
            time.sleep(.01)
        return super().inspect(job)


def wait_until(predicate):
    deadline = time.monotonic() + 5
    while not predicate():
        assert time.monotonic() < deadline, 'daemon did not reach expected state'
        time.sleep(.02)


@contextmanager
def daemon(root, runtime=Runtime):
    program = ('import sys; sys.path[:0]=' + repr(sys.path) + '; '
               'from pathlib import Path; from tests.support.qrun_module import qrun; '
               f'from tests.unit.test_qrun import {runtime.__name__}; qrun.Systemd={runtime.__name__}; '
               'qrun.serve(Path(' + repr(str(root)) + '))')
    process = subprocess.Popen([sys.executable, '-B', '-c', program])
    try:
        wait_until(lambda: qrun.socket_path(root).exists() or process.poll() is not None)
        assert process.poll() is None
        yield
    finally:
        if runtime is BlockingRuntime:
            (root / 'release').touch()
        if qrun.socket_path(root).exists():
            process.terminate()
        try:
            assert process.wait(timeout=5) == 0
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
            raise
        assert not qrun.socket_path(root).exists()


def test_daemon_serves_mixed_burst_while_observation_and_one_client_stall(tmp_path, monkeypatch):
    monkeypatch.setenv('XDG_RUNTIME_DIR', os.environ['CORAGENT_TEST_SOCKET_ROOT'])
    root, work = tmp_path / 'queue', tmp_path / 'work'
    qrun.initialize(root, 1, 512, [str(work)])
    first, second, race = [request(work, name, cpus=1, memory=256) for name in ('one', 'two', 'race')]

    def rpc(req):
        answer = qrun.client(root, req, timeout=4)
        assert not isinstance(answer.get('error'), dict), answer
        return answer

    with daemon(root, BlockingRuntime), socket.socket(socket.AF_UNIX) as idle:
        receipt = rpc(first)
        wait_until((root / 'observing').exists)
        idle.connect(str(qrun.socket_path(root)))
        idle.sendall(b'{')
        second_id = rpc(second)['scheduler_id']
        item = {**first, 'action': 'status'}
        requests = [{'action': 'probe', 'schema_version': qrun.PROTOCOL},
                    item, {**item, 'action': 'status_many', 'requests': [item, item]},
                    {**first, 'action': 'recover'}, second, {**second, 'action': 'cancel'},
                    race, {**race, 'action': 'recover', 'fence_if_missing': True}]
        with ThreadPoolExecutor(36) as clients:
            answers = list(clients.map(rpc, requests * 16))
        assert not (root / 'release').exists()
        assert all(r['queue']['reserved']['cpus'] == 1 for r in answers[0::8])
        assert all(r['state'] == 'submitted' for r in answers[1::8])
        assert all(len(r['results']) == 2 for r in answers[2::8])
        assert all(r['scheduler_id'] == receipt['scheduler_id'] for r in answers[3::8])
        assert all(r['scheduler_id'] == second_id for r in answers[4::8] + answers[5::8])
        assert rpc({**second, 'action': 'status'})['state'] == 'cancelled'
        assert len({r['scheduler_id'] for r in answers[6::8] + answers[7::8]}) == 1
        fenced = any(r.get('submission_fenced') for r in answers[7::8])
        assert rpc({**race, 'action': 'status'})['state'] == ('cancelled' if fenced else 'queued')
        assert rpc({**item, 'action': 'jobs', 'all': True})['total'] == 3
        (root / 'release').touch()
        wait_until(lambda: rpc(item)['state'] == 'running')


def test_shutdown_during_observation_keeps_accepted_work_queued(tmp_path, monkeypatch):
    monkeypatch.setenv('XDG_RUNTIME_DIR', os.environ['CORAGENT_TEST_SOCKET_ROOT'])
    root, work = tmp_path / 'queue', tmp_path / 'work'
    qrun.initialize(root, 2, 512, [str(work)])
    with daemon(root, BlockingRuntime):
        qrun.client(root, request(work, cpus=1, memory=256))
        wait_until((root / 'observing').exists)
        pending = request(work, 'pending', cpus=1, memory=256)
        receipt = qrun.client(root, pending)
        assert qrun.client(root, {'schema_version': qrun.PROTOCOL, 'action': '_shutdown'})['stopped']
        (root / 'release').touch()
        wait_until(lambda: not qrun.socket_path(root).exists())
    queue = qrun.Queue(root, runtime=Runtime(root))
    try:
        assert status(queue, pending)['state'] == 'queued'
        assert queue.handle(pending)['scheduler_id'] == receipt['scheduler_id']
    finally:
        queue.close()


def test_real_daemon_socket_handler_and_restart_preserve_accepted_jobs(tmp_path, monkeypatch):
    monkeypatch.setenv('XDG_RUNTIME_DIR', os.environ['CORAGENT_TEST_SOCKET_ROOT'])
    root, work = tmp_path / 'queue', tmp_path / 'work'
    qrun.initialize(root, 1, 512, [str(work)])
    req = request(work, cpus=1, memory=256)
    def state():
        return qrun.client(root, {**req, 'action': 'status'}).get('state')

    with daemon(root):
        # Close the connection before reading the submission reply.
        with socket.socket(socket.AF_UNIX) as connection:
            connection.connect(str(qrun.socket_path(root)))
            connection.sendall(json.dumps(req).encode() + b'\n')
        wait_until(lambda: state() == 'running')
        recovered = qrun.client(root, {**req, 'action': 'recover'})
        assert recovered['found']
        identifier = recovered['scheduler_id']
    with daemon(root):
        # Execute the actual standalone JSON handler, as the SSH transport does.
        handler = subprocess.run([sys.executable, '-B', qrun.__file__, '--state-dir', str(root), 'handler'],
            input=json.dumps(req), text=True, capture_output=True, check=True)
        assert json.loads(handler.stdout)['scheduler_id'] == identifier
        wait_until(lambda: state() == 'unknown')
        assert qrun.client(root, {**req, 'action': 'cancel'})['accepted']
        wait_until(lambda: state() == 'cancelled')


def test_ssh_qrun_stages_inputs_and_uses_same_handler_contract(pool, tmp_path, monkeypatch):
    from research_agent.jobs import transport as transport_module
    queue, runtime, work = pool
    calls = []
    original = transport_module._capture
    def capture(argv, *, timeout, **kwargs):
        calls.append(argv[0])
        if argv[0] == 'ssh':
            return original(['/bin/sh', '-c', shlex.split(argv[-1])[2]], timeout=timeout, **kwargs)
        local = list(argv)
        index = local.index('-e')
        del local[index:index+2]
        return original([value.removeprefix('fixture:') for value in local], timeout=timeout, **kwargs)
    original_init = transport_module.SSHTransport.__init__
    monkeypatch.setattr(transport_module.SSHTransport, '__init__',
        lambda self, config: original_init(self, config, capture=capture))
    platform = ExternalJobPlatform({'executor': 'qrun', 'transport': 'ssh',
        'ssh_host': 'fixture', 'work_root': str(work), 'handler': ['qrun', 'handler']})
    platform._invoke = queue.handle
    cwd = tmp_path / 'controller'
    cwd.mkdir()
    (cwd / 'input').write_text('transport fixture')
    spec = JobSpec(command=('/bin/sh', '-c', 'cat input > output'), cwd=cwd, job_id='job_1',
        outputs=(JobOutput('output', required=True),), metadata={'resources': {'cpus': 1, 'memory_mb': 128}})
    receipt = platform.start(spec)
    queue.tick()
    job = queue.rows()[0]
    subprocess.run([sys.executable, '-B', qrun.__file__, '--state-dir', str(queue.root), '_run', job['id']], check=True)
    runtime.units[job['id']] = {'state': 'finished', 'result': 'success'}
    queue.tick()
    assert platform.collect(receipt)['output_validation']['complete']
    assert (cwd / 'output').read_text() == 'transport fixture'
    assert {'ssh', 'rsync'} <= set(calls)


def test_unknown_started_job_cancel_does_not_loop_and_resolve_releases_budget(pool):
    queue, runtime, work = pool
    first, second = request(work, 'first', cpus=4), request(work, 'second', cpus=2)
    queue.handle(first)
    queue.handle(second)
    queue.tick()
    job = queue.rows()[0]
    qrun.atomic_json(queue.directory(job) / 'started.json', {'boot': qrun.boot_id(), 'started_at': qrun.now()})
    runtime.units.clear()
    queue.handle({**first, 'action': 'cancel'})
    queue.tick()
    assert status(queue, first)['state'] == 'unknown'
    assert runtime.stops == []
    assert status(queue, second)['state'] == 'queued'
    # Repeated ticks must stay in unknown without calling stop().
    queue.tick()
    assert status(queue, first)['state'] == 'unknown'
    assert runtime.stops == []
    queue.schedule_changed.clear()
    resolved = queue.handle({'schema_version': qrun.PROTOCOL, 'action': 'resolve_job',
                             'identifier': '1', 'state': 'failed', 'reason': 'verified gone'})
    assert resolved['resolved'] is True
    assert queue.schedule_changed.is_set()
    assert resolved['job']['state'] == 'failed'
    assert resolved['job']['error'] == 'verified gone'
    queue.tick()
    assert len(runtime.starts) == 2


def test_gpu_pool_allocates_cuda_visible_devices_and_enforces_slots(tmp_path):
    root, work = tmp_path / 'gpu-queue', tmp_path / 'work'
    qrun.initialize(root, 4, 4096, [str(work)], gpus=2, gpu_ids=['0', '2'])
    runtime = Runtime(root)
    queue = qrun.Queue(root, runtime=runtime)
    try:
        r1 = {**request(work, 'g1', cpus=1, memory=512, script='echo "$CUDA_VISIBLE_DEVICES" > gpu.txt'),
              'resources': {'cpus': 1, 'memory_mb': 512, 'gpus': 1}}
        r2 = {**request(work, 'g2', cpus=1, memory=512),
              'resources': {'cpus': 1, 'memory_mb': 512, 'gpus': 2}}
        queue.handle(r1)
        queue.handle(r2)
        queue.tick()
        assert len(runtime.starts) == 1
        job1 = queue.rows()[0]
        assert json.loads(job1['gpu_ids']) == ['0']
        subprocess.run([sys.executable, '-B', qrun.__file__, '--state-dir', str(root), '_run', job1['id']], check=True)
        assert (work / 'g1/gpu.txt').read_text().strip() == '0'
        runtime.units[job1['id']] = {'state': 'finished', 'result': 'success'}
        queue.tick()
        assert len(runtime.starts) == 2
        assert json.loads(queue.rows()[1]['gpu_ids']) == ['0', '2']
    finally:
        queue.close()


def test_backfill_and_fifo_skip_unfit_policies(tmp_path):
    root, work = tmp_path / 'bf-queue', tmp_path / 'work'
    qrun.initialize(root, 4, 4096, [str(work)], scheduling_policy='backfill')
    runtime = Runtime(root)
    queue = qrun.Queue(root, runtime=runtime)
    try:
        queue.handle(request(work, 'a', cpus=2))
        queue.handle(request(work, 'b', cpus=3))
        queue.handle(request(work, 'c', cpus=2))
        queue.tick()
        assert len(runtime.starts) == 2
        rows = queue.rows()
        assert rows[0]['state'] == 'starting' and rows[1]['state'] == 'queued' and rows[2]['state'] == 'starting'
    finally:
        queue.close()

    root2, work2 = tmp_path / 'skip-queue', tmp_path / 'work2'
    qrun.initialize(root2, 4, 4096, [str(work2)], scheduling_policy='fifo-skip-unfit')
    runtime2 = Runtime(root2)
    queue2 = qrun.Queue(root2, runtime=runtime2)
    try:
        queue2.handle(request(work2, 'big', cpus=4))
        queue2.handle(request(work2, 'small', cpus=1))
        queue2.handle({'schema_version': qrun.PROTOCOL, 'action': 'configure', 'cpus': 2})
        queue2.tick()
        rows = queue2.rows()
        assert rows[0]['state'] == 'queued' and rows[1]['state'] == 'starting'
    finally:
        queue2.close()


def test_prune_removes_old_cleaned_terminal_jobs(pool):
    queue, runtime, work = pool
    for idx in range(4):
        req = request(work, f'j{idx}', cpus=1, memory=128)
        queue.handle(req)
        queue.tick()
        runtime.finish(queue.rows()[-1])
        queue.tick()
    res = queue.handle({'schema_version': qrun.PROTOCOL, 'action': 'prune', 'keep_last': 1})
    assert res == {'pruned': 3, 'retained': 1}
    assert len(queue.rows()) == 1


def test_portable_sigterm_grace_runs_trap_before_exit(tmp_path):
    root, work = tmp_path / 'p-queue', tmp_path / 'work'
    qrun.initialize(root, 2, 1024, [str(work)], runtime='portable')
    runtime = Runtime(root)
    queue = qrun.Queue(root, runtime=runtime)
    try:
        marker = work / 'trapped'
        req = request(work, 'sig', cpus=1, memory=256,
                      script=f'trap "echo ok > {marker}; exit 0" TERM; sleep 30', timeout=0.3)
        queue.handle(req)
        queue.tick()
        job = queue.rows()[0]
        qrun.atomic_json(queue.directory(job) / 'allocation.json',
                         {'affinity': list(os.sched_getaffinity(0))[:1], 'boot': qrun.boot_id()})
        subprocess.run([sys.executable, '-B', qrun.__file__, '--state-dir', str(root), '_portable-run', job['id']],
                       check=False, timeout=10)
        assert marker.read_text().strip() == 'ok'
        result = json.loads((queue.directory(job) / 'result.json').read_text())
        assert result['state'] == 'timed_out' and result['descendants_reaped'] is True
    finally:
        queue.close()


def test_standalone_install_creates_stable_wrappers_and_upgrade_preserves_config(tmp_path, monkeypatch):
    monkeypatch.setenv('XDG_CONFIG_HOME', str(tmp_path / 'config'))
    root, work = tmp_path / 'queue', tmp_path / 'jobs'
    installed = qrun.install(root, 4, 4096, [str(work)], start=False, gpus=1, scheduling_policy='backfill')
    assert Path(installed['cli']).is_file()
    assert 'handler.py' in installed['handler'][2]
    upgraded = qrun.upgrade(root, start=False)
    assert upgraded['handler'] == installed['handler']
    config = json.loads((root / 'config.json').read_text())
    assert config['gpus'] == 1 and config['scheduling_policy'] == 'backfill'


def test_backfill_reserve_after_seconds_prevents_large_job_starvation(tmp_path):
    root, work = tmp_path / 'reserve-queue', tmp_path / 'work'
    qrun.initialize(root, 4, 4096, [str(work)], scheduling_policy='backfill', reserve_after_seconds=60)
    runtime = Runtime(root)
    queue = qrun.Queue(root, runtime=runtime)
    try:
        j1 = queue.handle(request(work, 'j1', cpus=2, memory=1024))
        queue.tick()
        assert queue.rows()[0]['state'] == 'starting'

        j2 = queue.handle(request(work, 'j2-large', cpus=4, memory=1024))
        j3 = queue.handle(request(work, 'j3-small', cpus=2, memory=1024))
        old_ts = (datetime.now(timezone.utc) - timedelta(seconds=120)).isoformat()
        with queue.connection:
            queue.connection.execute('UPDATE jobs SET created_at=? WHERE seq=?', (old_ts, int(j2['scheduler_id'])))

        view = queue.view()
        rows = queue.rows()
        assert view.waiting[rows[1]['id']].get('reserving') is True
        assert view.waiting[rows[2]['id']] == {'code': 'reserved_for_starving', 'blocked_by': str(j2['scheduler_id'])}
        assert view.overview()['reserve_after_seconds'] == 60

        queue.tick()
        rows = queue.rows()
        assert rows[1]['state'] == 'queued'
        assert rows[2]['state'] == 'queued'

        # Disabling reservation lets the smaller job backfill immediately.
        queue.handle({'schema_version': qrun.PROTOCOL, 'action': 'configure', 'reserve_after_seconds': 0})
        queue.tick()
        rows = queue.rows()
        assert rows[1]['state'] == 'queued'
        assert rows[2]['state'] == 'starting'

        with pytest.raises(qrun.RequestError):
            queue.handle({'schema_version': qrun.PROTOCOL, 'action': 'configure', 'reserve_after_seconds': -5})
    finally:
        queue.close()


def test_gpu_dual_env_probe_and_systemd_allowed_cpus_pinning(tmp_path, monkeypatch):
    # Verify detect_gpus returns structured probe without failing on any host.
    probe_result = qrun.detect_gpus(configured_ids=['999'])
    assert set(probe_result) >= {'vendor', 'detected_count', 'nvidia_devices', 'amd_render_devices', 'gpu_ids_valid', 'warnings'}
    assert isinstance(probe_result['detected_count'], int)

    # Verify spawn_script injects both CUDA_VISIBLE_DEVICES and ROCR_VISIBLE_DEVICES.
    for assigned, expected in ((['0', '1'], '0,1|0,1'), ([], '|')):
        job_dir = tmp_path / f'gpu-env-{len(assigned)}'
        work_dir = tmp_path / f'gpu-work-{len(assigned)}'
        job_dir.mkdir()
        work_dir.mkdir()
        script = work_dir / 'env.sh'
        script.write_text('#!/bin/sh\nprintf "%s|%s\\n" "$CUDA_VISIBLE_DEVICES" "$ROCR_VISIBLE_DEVICES"\n')
        script.chmod(0o700)
        proc = qrun.spawn_script(job_dir, {
            'cwd': str(work_dir),
            'script': str(script),
            '_assigned_gpu_ids': assigned,
        })
        assert proc.wait(timeout=10) == 0
        assert (job_dir / 'stdout.log').read_text().strip() == expected

    # Verify pin_cpus allocates disjoint CPU sets and Systemd emits AllowedCPUs.
    allowed_cpus = sorted(os.sched_getaffinity(0))
    pool_cpus = min(2, len(allowed_cpus))
    root, work = tmp_path / 'pin-queue', tmp_path / 'pin-work'
    qrun.initialize(root, pool_cpus, 2048, [str(work)], gpus=2, pin_cpus=True)
    runtime = Runtime(root)
    queue = qrun.Queue(root, runtime=runtime)
    try:
        queue.handle(request(work, 'pin-a', cpus=1, memory=512))
        if pool_cpus >= 2:
            queue.handle(request(work, 'pin-b', cpus=1, memory=512))
        queue.tick()
        rows = queue.rows()
        assigned_sets = []
        for row in rows:
            detail = queue.view().job(row, detail=True)
            assert detail['cpu_ids'] and len(detail['cpu_ids']) == 1
            assigned_sets.append(set(detail['cpu_ids']))
        if len(assigned_sets) == 2:
            assert assigned_sets[0].isdisjoint(assigned_sets[1])
        overview = queue.view().overview()
        assert overview['pin_cpus'] is True
        assert 'gpu_probe' in overview

        captured = []
        sd = qrun.Systemd(root)
        def fake_command(args):
            captured.append(args)
            return subprocess.CompletedProcess(args, 0, '', '')
        monkeypatch.setattr(sd, 'command', fake_command)
        sd.start(rows[0])
        assert captured
        expected_cpu_prop = '--property=AllowedCPUs=' + ','.join(str(c) for c in json.loads(rows[0]['cpu_ids']))
        assert expected_cpu_prop in captured[0]
    finally:
        queue.close()


def test_human_qrun_sub_and_wait_end_to_end(tmp_path, monkeypatch, capsys):
    assert qrun.parse_memory_mb(256) == 256
    assert qrun.parse_memory_mb('512M') == 512
    assert qrun.parse_memory_mb('4G') == 4096
    with pytest.raises(ValueError):
        qrun.parse_memory_mb('not-a-size')

    root, work = tmp_path / 'cli-queue', tmp_path / 'cli-work'
    work.mkdir()
    qrun.initialize(root, 2, 1024, [str(work)], runtime='portable')

    address = qrun.socket_path(root)
    stop_event = threading.Event()
    ready_event = threading.Event()
    server_errors = []

    def serve_loop():
        queue = qrun.Queue(root)
        if isinstance(address, Path):
            address.unlink(missing_ok=True)
        server = qrun.socketserver.UnixStreamServer(str(address), _make_test_handler(queue))
        server.timeout = 0.05
        ready_event.set()
        try:
            while not stop_event.is_set():
                queue.tick()
                server.handle_request()
        except Exception as exc:  # pragma: no cover - surfaced in test assertion
            server_errors.append(exc)
        finally:
            server.server_close()
            if isinstance(address, Path):
                address.unlink(missing_ok=True)
            queue.close()

    thread = threading.Thread(target=serve_loop, daemon=True)
    thread.start()
    assert ready_event.wait(timeout=5)
    try:
        rc = qrun.main([
            '--state-dir', str(root),
            'sub', '--cpus', '1', '--mem', '128M',
            '--chdir', str(work), '--wait', '--wait-timeout', '20', '--interval', '0.2',
            '--json', '--', '/bin/echo', 'qrun-sub-ok',
        ])
        assert rc == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload['ok'] is True
        assert payload['command'] == 'sub'
        assert payload['timed_out'] is False
        assert payload['job']['state'] == 'succeeded'

        # Check logs contain stdout from the submitted command.
        rc_logs = qrun.main(['--state-dir', str(root), 'logs', payload['scheduler_id'], '--json'])
        assert rc_logs == 0
        logs_payload = json.loads(capsys.readouterr().out)
        assert 'qrun-sub-ok' in logs_payload['text']

        # Failing command propagates non-zero exit code via qrun sub --wait.
        rc_fail = qrun.main([
            '--state-dir', str(root),
            'sub', '--cpus', '1', '--memory-mb', '128',
            '--chdir', str(work), '--wait', '--wait-timeout', '20', '--interval', '0.2',
            '--json', '--', '/bin/sh', '-c', 'exit 7',
        ])
        assert rc_fail == 7
        fail_payload = json.loads(capsys.readouterr().out)
        assert fail_payload['job']['state'] == 'failed'

        # Pause queue, submit without --wait, and confirm qrun wait returns 124 on timeout.
        assert qrun.main(['--state-dir', str(root), 'pause', '--json']) == 0
        capsys.readouterr()
        assert qrun.main([
            '--state-dir', str(root),
            'sub', '--cpus', '1', '--mem', '128M', '--chdir', str(work),
            '--json', '--', '/bin/echo', 'held',
        ]) == 0
        sub_only = json.loads(capsys.readouterr().out)
        rc_timeout = qrun.main([
            '--state-dir', str(root),
            'wait', sub_only['scheduler_id'], '--timeout', '0.5', '--interval', '0.2', '--json',
        ])
        assert rc_timeout == 124
        wait_payload = json.loads(capsys.readouterr().out)
        assert wait_payload['timed_out'] is True
        assert wait_payload['job']['state'] == 'queued'
    finally:
        stop_event.set()
        thread.join(timeout=5)
    assert not server_errors


def _make_test_handler(queue):
    class Handler(qrun.socketserver.StreamRequestHandler):
        def handle(self):
            raw = self.rfile.readline(qrun.MAX_MESSAGE + 1)
            if not raw:
                return
            try:
                answer = queue.handle(json.loads(raw))
                queue.tick()
            except qrun.RequestError as exc:
                answer = {'schema_version': qrun.PROTOCOL, 'error': exc.payload}
            self.wfile.write(json.dumps(answer).encode() + b'\n')
    return Handler


def test_qrun_sub_never_reuses_request_id_for_a_different_command(tmp_path, monkeypatch):
    work = tmp_path / 'work'
    work.mkdir()
    submitted = []

    def accepted(root, request):
        submitted.append(request)
        return {'scheduler_id': '1'}

    monkeypatch.setattr(qrun, 'query', accepted)

    def run(*command, request_id='same-id'):
        return qrun.main(['--state-dir', str(tmp_path / 'state'), 'sub', '--cpus', '1', '--memory-mb', '64',
                          '--chdir', str(work), '--request-id', request_id, '--json', '--', *command])

    assert run('/bin/echo', 'first') == 0
    script = work / '.qrun-sub-same-id.sh'
    body = script.read_bytes()
    # Identical resubmission is idempotent and keeps the original script.
    assert run('/bin/echo', 'first') == 0
    assert script.read_bytes() == body
    # A different command under the same id is refused and the script is untouched.
    assert run('/bin/echo', 'second') == 1
    assert script.read_bytes() == body
    assert len(submitted) == 2
    # Unsafe ids are rejected locally instead of being silently rewritten.
    assert run('/bin/true', request_id='a/b') == 1


def test_qrun_sub_discards_inline_script_only_when_not_submitted(tmp_path, monkeypatch):
    work = tmp_path / 'work'
    work.mkdir()

    def reject(outcome):
        def query(root, request):
            raise qrun.QueryError({'code': 'qrun_error', 'message': 'rejected', 'retryable': False,
                                   'action_outcome': outcome})
        return query

    for request_id, outcome, kept in (('rejected', 'not_submitted', False), ('lost', 'unknown', True)):
        monkeypatch.setattr(qrun, 'query', reject(outcome))
        assert qrun.main(['--state-dir', str(tmp_path / 'state'), 'sub', '--cpus', '1', '--memory-mb', '64',
                          '--chdir', str(work), '--request-id', request_id, '--json', '--', '/bin/true']) == 1
        assert (work / f'.qrun-sub-{request_id}.sh').exists() is kept


def test_legacy_receipt_survives_upgrade_without_loosening_identity(pool):
    queue, runtime, work = pool
    req = request(work)
    receipt = queue.handle(req)
    # Reproduce the original on-disk format independently of the current writer.
    fields = {k: req.get(k) for k in ('request_id', 'job_id', 'cwd', 'script', 'resources',
                                      'queue', 'gres', 'timeout_seconds')}
    old = hashlib.sha256(json.dumps(fields, sort_keys=True, allow_nan=False).encode()).hexdigest()
    assert queue.rows()[0]['fingerprint'] != old
    with queue.connection:
        queue.connection.execute('UPDATE jobs SET fingerprint=?', (old,))
    item = {**req, **receipt, 'action': 'status'}
    assert queue.handle(item)['state'] == 'queued'
    assert queue.handle({**req, 'action': 'recover', 'fence_if_missing': True}) == {'found': True, **receipt}
    assert queue.handle(req) == receipt
    for key, changed in [('account', 'a'), ('qos', 'fast'), ('constraint', 'gpu'),
                         ('extra_args', ['--flag']), ('resources', {}), ('script', '/other')]:
        for action in ('status', 'submit', 'recover', 'cancel'):
            with pytest.raises(qrun.RequestError, match='different content'):
                queue.handle({**item, 'action': action, key: changed})
    with pytest.raises(qrun.RequestError, match='execution identity'):
        queue.handle({**item, 'scheduler_id': '99'})
    assert len(queue.rows()) == 1 and not runtime.starts
    assert queue.handle({**item, 'action': 'cancel'})['accepted']
    other = request(work, 'current')
    current = {**other, **queue.handle(other), 'action': 'status'}
    batch = queue.handle({'schema_version': qrun.PROTOCOL, 'action': 'status_many',
                          'requests': [item, current, {**item, 'account': 'wrong'}]})
    assert [r.get('state') for r in batch['results']] == ['cancelled', 'queued', None]
    assert 'different content' in batch['results'][2]['error']['message']
    assert queue.rows()[0]['fingerprint'] == old
    with queue.connection:
        queue.connection.execute('UPDATE jobs SET fingerprint=? WHERE request_id=?', ('invalid', req['request_id']))
    with pytest.raises(qrun.RequestError, match='different content'):
        queue.handle(item)


@pytest.mark.parametrize('stored', [None, '{broken', 'null', '{"resources": NaN}'])
def test_corrupt_legacy_submission_only_fails_its_own_status(pool, stored):
    queue, _, work = pool
    broken, good = request(work, 'broken'), request(work, 'good')
    items = [{**req, **queue.handle(req), 'action': 'status'} for req in (broken, good)]
    # Inject a bad read without relaxing the ledger's NOT NULL constraint.
    factory = queue.connection.row_factory

    def corrupt_row(cursor, values):
        row = dict(factory(cursor, values))
        if row.get('request_id') == broken['request_id']:
            row.update(request=stored, fingerprint=queue.fingerprint(broken, legacy=True))
        return row

    queue.connection.row_factory = corrupt_row
    with pytest.raises(qrun.RequestError, match='different content'):
        queue.handle(items[0])
    batch = queue.handle({'schema_version': qrun.PROTOCOL, 'action': 'status_many', 'requests': items})
    failed, healthy = batch['results']
    assert 'different content' in failed['error']['message']
    assert healthy['scheduler_id'] == items[1]['scheduler_id']
    assert healthy['state'] == 'queued'


def test_status_many_preserves_identity_checks_and_uses_one_view(pool, monkeypatch):
    queue, runtime, work = pool
    requests = [request(work, f'batch-{index}') for index in range(3)]
    for req in requests:
        queue.handle(req)
    assert 'status_many' in queue.handle({'schema_version': qrun.PROTOCOL, 'action': 'probe'})['capabilities']
    queries = [{**req, 'action': 'status'} for req in requests]
    queries[1]['scheduler_id'] = 'wrong'
    original, calls = queue.view, []
    def view():
        calls.append(True)
        return original()
    monkeypatch.setattr(queue, 'view', view)
    result = queue.handle({'schema_version': qrun.PROTOCOL, 'action': 'status_many', 'requests': queries})
    assert len(calls) == 1
    assert result['results'][0]['state'] == 'queued'
    assert result['results'][1]['error']['message'] == 'execution identity mismatch'
    assert result['results'][2]['state'] == 'queued'
    assert not runtime.starts
    with pytest.raises(qrun.RequestError):
        queue.handle({'schema_version': qrun.PROTOCOL, 'action': 'status_many', 'requests': [requests[0]]})


def test_installed_transport_runs_without_loading_daemon_program(tmp_path, monkeypatch):
    monkeypatch.setenv('XDG_RUNTIME_DIR', os.environ['CORAGENT_TEST_SOCKET_ROOT'])
    monkeypatch.setenv('XDG_CONFIG_HOME', str(tmp_path / 'config'))
    root, work = tmp_path / 'queue', tmp_path / 'work'
    installed = qrun.install(root, 1, 512, [str(work)], start=False)
    req = request(work, cpus=1, memory=256)
    # A transport request must never import or exec the CLI/daemon.
    Path(installed['program']).write_text('raise RuntimeError("loaded daemon")')

    def invoke(value):
        return json.loads(subprocess.run(installed['handler'], input=json.dumps(value), text=True,
                                         capture_output=True, check=True, timeout=5).stdout)

    assert invoke(req)['error']['action_outcome'] == 'not_submitted'
    with daemon(root):
        identifier = invoke(req)['scheduler_id']
        assert invoke(req)['scheduler_id'] == identifier
        item = {**req, 'action': 'status', 'scheduler_id': identifier}
        assert invoke(item)['diagnostics']['status_many'] is True
        answers = invoke({**item, 'action': 'status_many', 'requests': [item, item]})
        assert [row['scheduler_id'] for row in answers['results']] == [identifier, identifier]
        assert invoke({**item, 'action': 'cancel'})['accepted']


def test_saturated_server_returns_to_supervision_before_accept(tmp_path, monkeypatch):
    monkeypatch.setenv('XDG_RUNTIME_DIR', os.environ['CORAGENT_TEST_SOCKET_ROOT'])
    address = qrun.socket_path(tmp_path)
    accepted = threading.Event()

    class Handler(qrun.socketserver.BaseRequestHandler):
        def handle(self):
            accepted.set()

    monkeypatch.setattr(qrun.QueueServer, 'worker_count', 1)
    try:
        with qrun.QueueServer(str(address), Handler) as server, socket.socket(socket.AF_UNIX) as peer:
            server.timeout = .05
            server.slots.acquire()
            peer.connect(str(address))
            with ThreadPoolExecutor(1) as executor:
                try:
                    executor.submit(server.handle_request).result(timeout=2)
                    assert not accepted.is_set()
                finally:
                    server.slots.release()
            server.handle_request()
            assert accepted.wait(2)
            assert server.slots.acquire(timeout=2)
            assert peer.recv(1) == b''
            server.slots.release()
    finally:
        address.unlink(missing_ok=True)


def test_repeated_cancel_and_deactivation_keep_one_durable_state(pool, monkeypatch):
    queue, runtime, work = pool
    service = qrun.QueueService(queue)
    req = request(work)
    service.handle(req)
    assert queue.schedule_changed.is_set()
    queue.schedule_changed.clear()
    queue.tick()
    service.handle({**req, 'action': 'probe'})
    assert not queue.schedule_changed.is_set()
    monkeypatch.setattr(runtime, 'stop', lambda job: None)
    cancel = {**req, 'action': 'cancel'}
    service.handle(cancel)
    assert queue.schedule_changed.is_set()
    queue.tick()
    job = queue.rows()[0]
    assert job['state'] == 'stopping'
    fence = queue.directory(job) / 'cancel.json'
    body = fence.read_bytes()
    writes = queue.connection.total_changes
    queue.schedule_changed.clear()
    service.handle(cancel)
    queue.tick()
    assert not queue.schedule_changed.is_set()
    assert queue.connection.total_changes == writes
    assert fence.read_bytes() == body
    assert queue.rows()[0]['state'] == 'stopping'


def test_configuration_publishes_pin_setting_before_new_identity(pool, monkeypatch):
    queue, _, _ = pool
    old_config = queue.config
    updates = []

    class RuntimeWithPin:
        @property
        def pin_cpus(self):
            return False

        @pin_cpus.setter
        def pin_cpus(self, value):
            updates.append((value, queue.config is old_config))

    monkeypatch.setattr(qrun, 'Systemd', RuntimeWithPin)
    queue.runtime = RuntimeWithPin()
    queue.config['pin_cpus'] = True
    queue.handle({'schema_version': qrun.PROTOCOL, 'action': 'configure', 'pin_cpus': False})
    assert updates == [(False, True)]
    assert queue.config is not old_config
