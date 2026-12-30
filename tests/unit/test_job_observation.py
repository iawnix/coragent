import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from research_agent.application import job_manager
from research_agent.jobs.command_scope import ObservationTimeout, observation_deadline
from research_agent.jobs.environment import _capture
from tests.unit.test_external_jobs import queue, spec
from tests.unit.test_job_recovery import workspace
from tests.unit.test_job_tracking import binding_record


def monitor(root, number, platform):
    directory = root / 'operations/monitors' / f'monitor_{number}'
    directory.mkdir(parents=True)
    binding = {**binding_record(), 'monitor_id': f'monitor_{number}', 'job_id': f'job_{number}'}
    (directory / 'binding.json').write_text(json.dumps(binding))
    intents = root / 'operations/jobs'
    intents.mkdir(exist_ok=True)
    (intents / f'job_{number}.json').write_text(json.dumps({
        'schema_version': 'job_intent/4', 'job_id': f'job_{number}', 'platform': platform,
    }))
    return directory


def test_observation_inventory_uses_recorded_routes_without_reading_event_history(tmp_path):
    workspace(tmp_path)
    first = monitor(tmp_path, 1, 'Com30/qrun')
    monitor(tmp_path, 2, 'FEDCluster/tri')
    (first / 'events').mkdir()
    (first / 'events/event_1.json').write_text('unavailable event history')
    result = job_manager.command(tmp_path, 'observations', {})
    assert all(row.get('endpoint') for row in result['observations'])
    assert {**result, 'observations': [{k: v for k, v in row.items() if k != 'endpoint'} for row in result['observations']]} == {'observations': [
        {'monitor_id': 'monitor_1', 'platform': 'Com30/qrun'},
        {'monitor_id': 'monitor_2', 'platform': 'FEDCluster/tri'},
    ], 'registration_errors': []}
    (first / 'binding.json').write_text('{}')
    result = job_manager.command(tmp_path, 'observations', {})
    assert [{k: v for k, v in row.items() if k != 'endpoint'} for row in result['observations']] == [{'monitor_id': 'monitor_2', 'platform': 'FEDCluster/tri'}]
    assert result['registration_errors'] == ['monitor_1: monitor_binding_schema_invalid']


def test_observation_inventory_exposes_transport_and_local_cancel_hint(tmp_path):
    workspace(tmp_path)
    monitor(tmp_path, 1, 'compute/main')
    path = tmp_path / 'operations/jobs/job_1.json'
    cwd = tmp_path / 'runs/jobs/job_1'
    cwd.mkdir(parents=True)
    intent = {**json.loads(path.read_text()), 'cwd': str(cwd),
              'route': {'transport': 'ssh', 'ssh_host': 'private-host'}}
    path.write_text(json.dumps(intent))
    item, = job_manager.command(tmp_path, 'observations', {})['observations']
    assert item['transport'] == 'ssh' and 'ssh_host' not in item and 'cancelling' not in item
    (cwd / 'cancel.request').touch()
    assert job_manager.command(tmp_path, 'observations', {})['observations'] == [{**item, 'cancelling': True}]


def test_one_observation_budget_covers_multiple_subprocesses_and_resets_afterwards(tmp_path):
    import research_agent.jobs.command_scope as scope
    # Advance a deterministic clock between two real commands. The second
    # command must never start after the first has exhausted the shared budget.
    clock = [100.0]
    from unittest.mock import patch
    marker = tmp_path / 'must-not-run'
    with patch.object(scope.time, 'monotonic', side_effect=lambda: clock[0]):
        with observation_deadline(5):
            assert _capture(['/bin/true'], timeout=60).returncode == 0
            clock[0] = 106.0
            with pytest.raises(ObservationTimeout, match='job_observation_timed_out'):
                _capture([sys.executable, '-c', 'import pathlib,sys;pathlib.Path(sys.argv[1]).touch()', str(marker)], timeout=60)
    assert not marker.exists()
    assert _capture(['/bin/true'], timeout=60).returncode == 0


def test_observation_timeout_leaves_last_job_state_and_other_jobs_observable(tmp_path, monkeypatch):
    workspace(tmp_path)
    first = monitor(tmp_path, 1, 'slow/qrun')
    monitor(tmp_path, 2, 'healthy/qrun')
    before = (first / 'binding.json').read_bytes()
    monkeypatch.setattr(job_manager, '_receipt', lambda root, params, runtime: SimpleNamespace(job_id=params['job_id'], platform='test'))
    def runtime(_root, job_id):
        def status(_receipt):
            if job_id == 'job_1':
                _capture([sys.executable, '-c', 'import time;time.sleep(60)'], timeout=60)
            return SimpleNamespace(state=SimpleNamespace(value='running'), exit_code=None)
        return SimpleNamespace(_platform=lambda _: SimpleNamespace(status=status))
    monkeypatch.setattr(job_manager, '_recorded_job_manager', runtime)
    committed = []
    monkeypatch.setattr(job_manager, '_commit_observation', lambda root, value: committed.append(value) or value)
    result = job_manager.command(tmp_path, 'tick', {'timeout_seconds': .2})
    assert result['registration_errors'] == ['job_observation_timed_out']
    assert [row['monitor_id'] for row in committed] == ['monitor_2']
    assert (first / 'binding.json').read_bytes() == before
    assert not list(first.glob('events/*'))


def test_external_status_timeout_is_not_converted_to_an_unknown_job(queue, tmp_path):
    from research_agent.jobs import JobState
    from research_agent.jobs.external import ExternalJobPlatform

    config, state = queue
    platform = ExternalJobPlatform(config)
    receipt = platform.start(spec(tmp_path, command=('/bin/true',)))
    hang = state / 'hang-status'
    hang.touch()
    with observation_deadline(.2), pytest.raises(ObservationTimeout, match='job_observation_timed_out'):
        platform.status(receipt)
    assert not (Path(receipt.cwd) / 'status.json').exists()
    hang.unlink()
    assert platform.status(receipt).state == JobState.QUEUED


@pytest.mark.parametrize('stop', ['timeout', 'signal'])
def test_observation_stop_reaps_query_process_group(tmp_path, stop):
    child_file = tmp_path / 'child.pid'
    command = ['/bin/bash', '-c', 'sleep 60 & echo $! > "$1"; wait', 'observation', str(child_file)]
    supervisor = None
    try:
        if stop == 'timeout':
            with observation_deadline(.3), pytest.raises(ObservationTimeout):
                _capture(command, timeout=60)
        else:
            script = (
                'import sys\n'
                'from research_agent.jobs.command_scope import cancel_observation_on_signal, observation_deadline\n'
                'from research_agent.jobs.environment import _capture\n'
                'with cancel_observation_on_signal(), observation_deadline(30):\n'
                '    _capture(sys.argv[1:], timeout=60)\n'
            )
            supervisor = subprocess.Popen([sys.executable, '-c', script, *command])
            deadline = time.monotonic() + 5
            while not child_file.exists() and time.monotonic() < deadline:
                time.sleep(.01)
            assert child_file.exists()
            supervisor.terminate()
            assert supervisor.wait(timeout=5) == 128 + signal.SIGTERM
        pid = int(child_file.read_text())
        deadline = time.monotonic() + 3
        while Path('/proc', str(pid)).exists() and time.monotonic() < deadline:
            time.sleep(.01)
        assert not Path('/proc', str(pid)).exists()
    finally:
        if supervisor is not None and supervisor.poll() is None:
            supervisor.terminate()
            supervisor.wait(timeout=5)
        if child_file.exists():
            try:
                os.kill(int(child_file.read_text()), signal.SIGKILL)
            except ProcessLookupError:
                pass


def test_batch_observation_groups_durable_routes_and_selects_requested_monitors(tmp_path, monkeypatch):
    workspace(tmp_path)
    for index, platform in enumerate(['same/qrun', 'same/qrun', 'other/qrun', 'same/qrun'], 1):
        monitor(tmp_path, index, platform)
    calls, committed = [], []
    def runtime(_root, job_id):
        def statuses(receipts):
            calls.append([r.job_id for r in receipts])
            return [SimpleNamespace(state=SimpleNamespace(value='running'), exit_code=None) for _ in receipts]
        return SimpleNamespace(_platform=lambda _: SimpleNamespace(statuses=statuses, status=lambda receipt: statuses([receipt])[0]))
    monkeypatch.setattr(job_manager, '_recorded_job_manager', runtime)
    monkeypatch.setattr(job_manager, '_receipt', lambda root, params, runtime:
                        SimpleNamespace(job_id=params['job_id'], platform='test'))
    monkeypatch.setattr(job_manager, '_commit_observation', lambda root, value: committed.append(value) or value)
    result = job_manager.command(tmp_path, 'tick', {'monitor_ids': ['monitor_1', 'monitor_2', 'monitor_3']})
    assert result['registration_errors'] == []
    assert calls == [['job_1', 'job_2'], ['job_3']]
    assert [row['monitor_id'] for row in committed] == ['monitor_1', 'monitor_2', 'monitor_3']


def test_unset_observation_budget_preserves_platform_command_timeout():
    from research_agent.jobs.command_scope import remaining_timeout
    with observation_deadline(0):
        assert remaining_timeout('query', 180) == 180
    with observation_deadline(5):
        with observation_deadline(0):
            assert remaining_timeout('query', 180) <= 5


@pytest.mark.parametrize('state,observation_failed', [('failed', False), ('timed_out', False), ('unknown', True)])
def test_job_failure_is_not_misreported_as_monitor_failure(tmp_path, monkeypatch, state, observation_failed):
    from research_agent.jobs import JobState
    workspace(tmp_path)
    monitor(tmp_path, 1, 'local/qrun')
    monkeypatch.setattr(job_manager, '_receipt', lambda root, params, runtime:
                        SimpleNamespace(job_id=params['job_id'], platform='local/qrun'))
    status = SimpleNamespace(state=JobState(state), exit_code=1, error='execution diagnostic')
    monkeypatch.setattr(job_manager, '_recorded_job_manager', lambda *_:
                        SimpleNamespace(_platform=lambda _: SimpleNamespace(status=lambda _: status)))
    committed = []
    monkeypatch.setattr(job_manager, '_commit_observation', lambda root, value:
                        committed.append(value) or {'monitor_id': value['monitor_id'], 'state': value['status']['state']})
    result = job_manager.command(tmp_path, 'tick', {})
    assert result['registration_errors'] == []
    assert ('error' in result['monitors'][0]) == observation_failed
    assert committed[0]['status']['error'] == 'execution diagnostic'


def test_observations_skip_committed_terminal_monitors_but_keep_active_and_unknown(tmp_path):
    workspace(tmp_path)
    cases = [
        (1, 'succeeded', 1),
        (2, 'failed', 2),
        (3, 'cancelled', 1),
        (4, 'timed_out', 1),
        (5, 'running', 0),
        (6, 'unknown', 1),
        (7, 'succeeded', 0),
        (8, None, 0),
    ]
    for number, last_state, sequence in cases:
        directory = monitor(tmp_path, number, 'local/qrun')
        binding = json.loads((directory / 'binding.json').read_text())
        binding['last_state'] = last_state
        binding['sequence'] = sequence
        (directory / 'binding.json').write_text(json.dumps(binding))
    broken = tmp_path / 'operations/monitors/monitor_9'
    broken.mkdir(parents=True)
    (broken / 'binding.json').write_text('{}')

    result = job_manager.command(tmp_path, 'observations', {})
    assert [row['monitor_id'] for row in result['observations']] == [
        'monitor_5', 'monitor_6', 'monitor_7', 'monitor_8',
    ]
    assert result['registration_errors'] == ['monitor_9: monitor_binding_schema_invalid']


def test_bridge_worker_job_manager_dispatch_and_sigterm_reaps_threaded_process_groups(tmp_path):
    from research_agent.application import bridge_worker

    workspace(tmp_path)
    monitor(tmp_path, 1, 'local/qrun')
    manifest_id = json.loads((tmp_path / 'workspace_manifest.json').read_text())['workspace_id']
    attached = bridge_worker.dispatch('workspace_attach', {
        'workspace_root': str(tmp_path),
        'workspace_id': manifest_id,
    })
    assert attached['workspace_id'] == manifest_id
    with pytest.raises(ValueError, match='research_workspace_id_mismatch'):
        bridge_worker.dispatch('workspace_attach', {
            'workspace_root': str(tmp_path),
            'workspace_id': 'other-workspace',
        })
    result = bridge_worker.dispatch('job_manager', {
        'workspace_root': str(tmp_path),
        'action': 'observations',
        'args': {},
    })
    assert [row['monitor_id'] for row in result['observations']] == ['monitor_1']

    with pytest.raises(ValueError, match='unsupported job_manager action'):
        bridge_worker.dispatch('job_manager', {
            'workspace_root': str(tmp_path),
            'action': 'bogus',
            'args': {},
        })

    link = tmp_path / 'symlink-ws'
    link.symlink_to(tmp_path)
    with pytest.raises(ValueError, match='workspace_root_symlink'):
        bridge_worker.dispatch('job_manager', {
            'workspace_root': str(link),
            'action': 'observations',
            'args': {},
        })

    child_file = tmp_path / 'worker-child.pid'
    command = ['/bin/bash', '-c', 'sleep 60 & echo $! > "$1"; wait', 'bridge-observation', str(child_file)]
    script = (
        'import json, sys\n'
        'from research_agent.application import bridge_worker\n'
        'from research_agent.jobs.environment import _capture\n'
        'cmd = json.loads(sys.argv[1])\n'
        'orig = bridge_worker.dispatch\n'
        'def fake_dispatch(method, payload):\n'
        '    if method == "job_manager" and payload.get("action") == "tick":\n'
        '        _capture(cmd, timeout=60)\n'
        '        return {"monitors": [], "registration_errors": []}\n'
        '    return orig(method, payload)\n'
        'bridge_worker.dispatch = fake_dispatch\n'
        'bridge_worker.main()\n'
    )
    proc = subprocess.Popen(
        [sys.executable, '-u', '-c', script, json.dumps(command)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdin is not None
        proc.stdin.write(json.dumps({
            'protocol_version': 'kernel_bridge_port_2',
            'id': 'req_1',
            'method': 'job_manager',
            'payload': {'workspace_root': str(tmp_path), 'action': 'tick', 'args': {}},
        }) + '\n')
        proc.stdin.flush()
        deadline = time.monotonic() + 5
        while not child_file.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert child_file.exists()
        proc.terminate()
        assert proc.wait(timeout=5) == 128 + signal.SIGTERM
        pid = int(child_file.read_text())
        deadline = time.monotonic() + 3
        while Path('/proc', str(pid)).exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert not Path('/proc', str(pid)).exists()
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        if child_file.exists():
            try:
                os.kill(int(child_file.read_text()), signal.SIGKILL)
            except ProcessLookupError:
                pass


def test_shared_endpoint_preserves_workspace_identity_and_isolates_bad_entries(tmp_path, monkeypatch):
    from research_agent.application import bridge_worker
    from research_agent.research.workspace import initialize_workspace, admit_research_workspace
    from research_agent.jobs.external import ExternalJobPlatform
    roots = [tmp_path / f'work-{index}' for index in range(5)]
    items = []
    calls, writes = [], []
    for index, root in enumerate(roots):
        identity = f'ws_jobs_{index}'
        initialize_workspace(root, identity, 'research')
        admit_research_workspace(root)
        folder = monitor(root, 1, 'same/main')
        cwd = root / 'runs/jobs/job_1'
        cwd.mkdir(parents=True)
        binding = json.loads((folder / 'binding.json').read_text())
        binding['workspace_id'] = identity
        (folder / 'binding.json').write_text(json.dumps(binding))
        intent = {'schema_version': 'job_intent/4', 'platform': 'same/main', 'job_id': 'job_1',
                  'workspace_id': identity, 'cwd': str(cwd), 'target_config_digest': 'target',
                  'target_scope': 'local', 'target_driver': 'external', 'cluster_name': None,
                  'route': {'handler': ['fixture'], 'transport': 'local', 'work_root': str(tmp_path / 'work')}}
        if index == 0:
            endpoint = job_manager._endpoint(intent)
        if index == 2:
            intent['route']['handler'] = ['different']
        (root / 'operations/jobs/job_1.json').write_text(json.dumps(intent))
        receipt = {'job_id': 'job_1', 'workspace_id': identity if index != 3 else 'stale',
                   'platform': intent['platform'], 'submitted_at': 'now', 'command': [], 'cwd': str(cwd),
                   'metadata': {'scheduler_id': str(index), 'target_config_digest': 'target',
                                'external_request': {'job_id': 'job_1', 'request_id': identity}}}
        (cwd / 'receipt.json').write_text(json.dumps(receipt))
        items.append({'workspace': str(root), 'monitor_id': 'monitor_1'})

    def invoke(platform, request):
        calls.append(request)
        return {'results': [{'scheduler_id': '0', 'state': 'running', 'diagnostics': {'status_many': True}},
                            {'scheduler_id': '1', 'state': 'queued'},
                            {'scheduler_id': 'wrong', 'state': 'running'}]}

    monkeypatch.setattr(ExternalJobPlatform, '_invoke', invoke)
    monkeypatch.setattr(job_manager, '_commit_observation', lambda root, req:
        writes.append((root, req['status']['state'])) or {'monitor_id': req['monitor_id']})
    payload = {'workspace_root': str(roots[0]), 'action': 'tick_batch',
               'args': {'items': items, 'endpoint': endpoint}}
    result = bridge_worker.dispatch('job_manager', payload)['items']
    assert [call['action'] for call in calls] == ['status_many']
    assert [req['scheduler_id'] for req in calls[0]['requests']] == ['0', '1', '4']
    assert writes == [(roots[0], 'running'), (roots[1], 'queued'), (roots[4], 'unknown')]
    assert result[0]['monitors'][0]['status_many'] is True
    assert result[1]['monitors'][0]['status_many'] is False
    assert 'status_many' not in result[4]['monitors'][0]
    assert result[2]['registration_errors'] == ['monitor_route_or_workspace_changed']
    assert result[3]['registration_errors'] == ['monitor_receipt_mismatch']
    assert 'identity mismatch' in result[4]['monitors'][0]['error']
    assert not result[0]['registration_errors'] and not result[1]['registration_errors']
    for bad in [items[:1] * 2, items * 60, [{**items[0], 'monitor_id': '../other'}]]:
        with pytest.raises(ValueError):
            bridge_worker.dispatch('job_manager', {**payload, 'args': {**payload['args'], 'items': bad}})
    assert len(calls) == 1


def test_removed_monitor_is_ignored_before_and_during_binding_read(tmp_path, monkeypatch):
    workspace(tmp_path)
    folder = monitor(tmp_path, 1, 'same/main')
    endpoint = job_manager.command(tmp_path, 'observations', {})['observations'][0]['endpoint']
    item = {'workspace': str(tmp_path), 'monitor_id': 'monitor_1'}
    batch = {'endpoint': endpoint, 'items': [item]}
    empty = {'monitors': [], 'registration_errors': []}
    binding = folder / 'binding.json'
    original = job_manager.read_binding

    def remove_on_read(path):
        path.unlink()
        return original(path)

    monkeypatch.setattr(job_manager, 'read_binding', remove_on_read)
    assert binding.is_file()
    for _ in range(2):
        assert job_manager.command(tmp_path, 'tick_batch', batch) == {'items': [{**item, **empty}]}
    assert job_manager.command(tmp_path, 'tick', {'monitor_ids': ['monitor_1']}) == empty
    bad_id = r'monitor_1\child'
    with pytest.raises(ValueError, match='monitor'):
        job_manager.command(tmp_path, 'tick_batch', {**batch, 'items': [{**item, 'monitor_id': bad_id}]})
    with pytest.raises(ValueError, match='monitor'):
        job_manager.command(tmp_path, 'tick', {'monitor_ids': [bad_id]})
