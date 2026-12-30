"""Runtime ownership survives research edits and unavailable Memory projections."""
import json
import sys
import time
import pytest
from research_agent.research.nodes import create, update
from research_agent.research.records import journal
from research_agent.application.execution import dispatch
from research_agent.application.evidence import dispatch as material
from research_agent.application.job_state import execution, project_events
from research_agent.application.job_manager import command
from tests.unit.test_job_recovery import workspace


def finish(root, job):
    for _ in range(100):
        value = dispatch('status', {'workspace_root':str(root), 'job_id':job})
        if value['state'] in {'succeeded','failed','cancelled','timed_out'}:
            return dispatch('collect', {'workspace_root':str(root), 'job_id':job})
        time.sleep(.02)
    pytest.fail('fixture job did not finish')


@pytest.mark.usefixtures("execution_target_fixture")
def test_job_binds_one_node_revision_and_retries_do_not_rebind(tmp_path):
    workspace(tmp_path)
    created = create(tmp_path, {'goal':'Validate candidate', 'plan':'First plan'})
    node = created['node']
    request = {'workspace_root':str(tmp_path), 'request_id':'job_bound', 'node_id':node['id'], 'session_id':'original',
        'command':[sys.executable,'-c',"print('evidence')"]}
    from research_agent.research import basis, retrieval
    current = retrieval.read(tmp_path, ref=node['id'], session_id='original')
    basis.observe(tmp_path, {'session_id': 'original', 'read_basis': current['read_basis']})
    first = dispatch('start', request)
    update(tmp_path, {'node_id':node['id'], 'note':'Revise after new information',
        'plan':'Second plan', 'status':'closed', 'read_basis':created['read_basis']})
    second = dispatch('start', request)
    assert first['job_id'] == second['job_id']
    assert second['metadata']['research_binding'] == {'node_id':node['id'], 'node_revision':1}
    result = finish(tmp_path, first['job_id'])
    assert result['result_receipt']['node_revision'] == 1
    assert execution(tmp_path, first['job_id'])['node_id'] == node['id']
    command(tmp_path, 'tick', {})
    delivery = command(tmp_path, 'pending', {})['deliveries'][0]
    event = command(tmp_path, 'event', {'event_id':delivery['event_id']})
    assert event['node_id'] == node['id'] and event['node_revision'] == 1
    assert event['session_id'] == 'original'
    import jsonschema
    from pathlib import Path
    contract = Path(__file__).resolve().parents[2]/'contracts/monitor/jobs'
    binding = json.loads((tmp_path/'operations/monitors'/event['monitor_id']/'binding.json').read_text())
    for name, value in [('binding', binding), ('event', event), ('delivery', delivery)]:
        jsonschema.validate(value, json.loads((contract/(name+'.schema.json')).read_text()))
    other = create(tmp_path, {'goal':'A different question'})['node']
    with pytest.raises(ValueError, match='reused with different parameters'):
        dispatch('start', {**request, 'node_id':other['id']})
    assert not project_events(tmp_path)
    records = [json.loads(p.read_text()) for p in (tmp_path/'research/records').glob('*.json')]
    assert any(r['origin']=='runtime' and r['node_id']==node['id'] and r['node_revision']==1 for r in records)


@pytest.mark.usefixtures("execution_target_fixture")
def test_projection_failure_does_not_prevent_execution_collection_or_monitor(tmp_path, monkeypatch):
    from research_agent.research import records
    workspace(tmp_path)
    def unavailable(*args, **kwargs):
        raise OSError('Memory temporarily unavailable')
    with monkeypatch.context() as patch:
        patch.setattr(records, 'record_event', unavailable)
        job = dispatch('start', {'workspace_root':str(tmp_path), 'request_id':'job_no_projection', 'session_id':'s',
            'command':[sys.executable,'-c',"print('retained output')"]})
        result = finish(tmp_path, job['job_id'])
        assert result['result_receipt']['collection_state']=='complete'
        assert result['result_receipt']['node_id'] is None
        assert project_events(tmp_path)
        command(tmp_path, 'tick', {})
        assert len(command(tmp_path, 'pending', {})['deliveries']) == 1
    assert not project_events(tmp_path)
    before = journal(tmp_path)['sequence']
    assert not project_events(tmp_path)
    assert journal(tmp_path)['sequence'] == before
    events = list((tmp_path/'operations/events').glob('*.json'))
    receipts = list((tmp_path/'operations/event-projections').glob('*.json'))
    assert len(events) == len(receipts) > 0


@pytest.mark.usefixtures("execution_target_fixture")
def test_failed_job_with_missing_declared_output_has_complete_collection(tmp_path):
    workspace(tmp_path)
    job = dispatch('start', {
        'workspace_root': str(tmp_path), 'request_id': 'job_failed_missing_output',
        'command': [sys.executable, '-c', 'raise SystemExit(23)'],
        'outputs': [{'path': 'result.json', 'required': True}],
    })
    result = finish(tmp_path, job['job_id'])
    assert result['status']['state'] == 'failed'
    assert result['output_validation']['complete'] is False
    assert result['result_receipt']['collection_state'] == 'complete'


@pytest.mark.usefixtures("execution_target_fixture")
def test_succeeded_job_with_missing_declared_output_stays_partial(tmp_path):
    workspace(tmp_path)
    job = dispatch('start', {
        'workspace_root': str(tmp_path), 'request_id': 'job_succeeded_missing_output',
        'command': [sys.executable, '-c', 'pass'],
        'outputs': [{'path': 'result.json', 'required': True}],
    })
    result = finish(tmp_path, job['job_id'])
    assert result['status']['state'] == 'succeeded'
    assert result['output_validation']['complete'] is False
    assert result['result_receipt']['collection_state'] == 'partial'


def test_collection_state_keeps_transport_failures_blocking():
    from research_agent.application.execution import _collection_state

    assert _collection_state({'status': {'state': 'failed'},
                              'output_validation': {'errors': [{'path': 'result.json', 'error': 'missing'}]}}) == 'complete'
    assert _collection_state({'status': {'state': 'failed'},
                              'output_validation': {'errors': [{'path': 'result.json', 'error': 'transport'}]}}) == 'partial'
    assert _collection_state({'status': {'state': 'succeeded'},
                              'output_validation': {'complete': False, 'errors': [{'path': 'result.json', 'error': 'missing'}]}}) == 'partial'


@pytest.mark.usefixtures("execution_target_fixture")
def test_job_input_shape_and_digest_are_checked_before_dispatch(tmp_path):
    workspace(tmp_path)
    source = tmp_path / 'input.txt'
    source.write_text('input')
    base = {'workspace_root': str(tmp_path), 'request_id': 'job_bad_input',
            'command': [sys.executable, '-c', 'pass']}
    with pytest.raises(ValueError, match='job_inputs_invalid'):
        dispatch('start', {**base, 'inputs': [{'source': str(source), 'unexpected': True}]})
    with pytest.raises(ValueError, match='job_inputs_invalid'):
        dispatch('start', {**base, 'request_id': 'job_bad_digest',
                           'inputs': [{'source': str(source), 'sha256': '0' * 63}]})
    with pytest.raises(ValueError, match='prepared_input_changed'):
        dispatch('start', {**base, 'request_id': 'job_fake_digest',
                           'inputs': [{'source': str(source), 'sha256': '0' * 64}]})
    assert not list((tmp_path / 'operations/jobs').glob('*.json'))


@pytest.mark.usefixtures("execution_target_fixture")
def test_equal_bytes_from_another_material_do_not_prove_input_origin(tmp_path):
    workspace(tmp_path)
    first = material('create', {'workspace_root':str(tmp_path), 'name':'first', 'content':'identical'})
    second = material('create', {'workspace_root':str(tmp_path), 'name':'second', 'content':'identical'})
    assert first['artifact_id'] != second['artifact_id']
    with pytest.raises(ValueError, match='job_input_not_staged'):
        dispatch('start', {'workspace_root':str(tmp_path), 'request_id':'job_false_origin',
            'command':[sys.executable,'-c','pass'],
            'inputs':[{'source':first['location'], 'destination':'input'}],
            'input_artifact_ids':[second['artifact_id']]})
    assert not (tmp_path/'operations/jobs/job_false_origin.json').exists()
    node = create(tmp_path, {'goal':'Use an exact input'})['node']
    job = dispatch('start', {'workspace_root':str(tmp_path), 'request_id':'job_exact_origin', 'node_id':node['id'],
        'command':[sys.executable,'-c','pass'],
        'inputs':[{'source':first['location'], 'destination':'input'}],
        'input_artifact_ids':[first['artifact_id']]})
    finish(tmp_path, job['job_id'])
    assert not project_events(tmp_path)
    from research_agent.research.relations import graph
    links = list(graph(tmp_path)['relations'].values())
    assert any(link['source']==node['id'] and link['kind']=='uses' and link['target']==first['artifact_id'] for link in links)
    assert all(link['target'] != second['artifact_id'] for link in links)


@pytest.mark.usefixtures("execution_target_fixture")
def test_session_job_rejects_missing_or_stale_plan_before_dispatch(tmp_path, monkeypatch):
    from research_agent.application import execution_environment, validators
    from research_agent.research import basis, retrieval

    def unexpected(*args, **kwargs):
        pytest.fail("unread plans must fail before validator preparation or binding probes")

    monkeypatch.setattr(validators, "prepare", unexpected)
    monkeypatch.setattr(execution_environment, "check_binding", unexpected)
    workspace(tmp_path)
    created = create(tmp_path, {"goal": "Check revision", "plan": "First plan"})
    node_id = created["node"]["id"]
    request = {"workspace_root": str(tmp_path), "request_id": "stale", "node_id": node_id,
               "session_id": "reader", "command": ["true"]}
    with pytest.raises(ValueError, match="node_read_required"):
        dispatch("start", request)
    validator = {key: value for key, value in request.items() if key != "command"}
    validator.update(validator_id="site.test", validator_version="1", input_artifact_ids=["art_1"])
    with pytest.raises(ValueError, match="node_read_required"):
        dispatch("start", validator)
    read = retrieval.read(tmp_path, ref=node_id, session_id="reader")
    basis.observe(tmp_path, {"read_basis": read["read_basis"], "session_id": "reader"})
    update(tmp_path, {"node_id": node_id, "note": "change", "plan": "Second plan",
                      "read_basis": created["read_basis"]})
    with pytest.raises(ValueError, match="node_revision_conflict"):
        dispatch("start", request)
    assert not list((tmp_path / "operations/jobs").glob("*.json"))
    assert not list((tmp_path / "runs/jobs").glob("*"))


@pytest.mark.usefixtures("execution_target_fixture")
def test_session_job_rechecks_plan_after_unlocked_probe(tmp_path, monkeypatch):
    from research_agent.application import execution_environment
    from research_agent.research import basis, retrieval

    workspace(tmp_path)
    created = create(tmp_path, {"goal": "Check revision", "plan": "First plan"})
    node_id = created["node"]["id"]
    read = retrieval.read(tmp_path, ref=node_id, session_id="reader")
    basis.observe(tmp_path, {"session_id": "reader", "read_basis": read["read_basis"]})

    def change_during_probe(params, *, probe):
        assert probe
        update(tmp_path, {"node_id": node_id, "note": "change", "plan": "Second plan",
                          "read_basis": created["read_basis"]})

    monkeypatch.setattr(execution_environment, "check_binding", change_during_probe)
    with pytest.raises(ValueError, match="node_revision_conflict"):
        dispatch("start", {"workspace_root": str(tmp_path), "request_id": "changed", "node_id": node_id,
                           "session_id": "reader", "command": ["true"]})
    assert not list((tmp_path / "operations/jobs").glob("*.json"))
    assert not list((tmp_path / "operations/staging").glob("*.json"))
    assert not list((tmp_path / "runs/jobs").glob("*"))
