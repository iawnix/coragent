import json
import pytest
from pathlib import Path
from jsonschema import Draft202012Validator
from research_agent.research.workspace import initialize_workspace, admit_research_workspace
from research_agent.research.web import handle_request, register_sources, PROVIDER_PROTOCOL, ResearchWebError
from research_agent.research.records import record_source
from research_agent.research.nodes import create

ROOT = Path(__file__).resolve().parents[2]


def test_web_exposes_snapshot_search_and_full_original(tmp_path):
    root=tmp_path/'workspace'; state=tmp_path/'catalog'
    initialize_workspace(root,'web_one','research');admit_research_workspace(root)
    register_sources(state,[root])
    source=record_source(root,{'session_id':'s','message_id':'u','text':'计算路径并比较不确定性'})
    node=create(root,{'goal':'Planned comparison'})['node']
    def request(route,query=None):
        return handle_request(state,{'schema_version':PROVIDER_PROTOCOL,'request_id':'r','operation':'route','workspace_id':'web_one','route':route,'query':query or {}})
    payload=request('snapshot')
    contracts = Path(__file__).resolve().parents[2] / 'contracts/coragent-web'
    validator = Draft202012Validator(json.loads((contracts / 'research-memory-response.schema.json').read_text()))
    validator.validate(payload)
    validator.validate(json.loads((ROOT / 'tests/fixtures/contracts/research-memory-response.json').read_text()))
    assert payload['schema_version']=='research-memory-response/1'
    assert payload['snapshot']['tasks'][0]['content']=='计算路径并比较不确定性'
    assert request('records',{'query':'路径'})['total']==1
    record=request('record/'+source['source_ref'])
    assert json.loads(record['text'])['content']=='计算路径并比较不确定性'
    assert request('nodes')['records'][0]['ref']==node['id']
    assert request('record/'+node['id'])['node']['goal']=='Planned comparison'
    with pytest.raises((ResearchWebError,ValueError)):request('record/../../secret')


def test_web_snapshot_includes_persisted_job_observations(tmp_path):
    root = tmp_path / 'workspace'
    state = tmp_path / 'catalog'
    initialize_workspace(root, 'web_jobs', 'research')
    admit_research_workspace(root)
    register_sources(state, [root])
    (root / 'operations/jobs').mkdir(parents=True, exist_ok=True)
    (root / 'operations/executions').mkdir(parents=True, exist_ok=True)
    for job_id in ('job_10', 'job_2', 'job_1'):
        (root / 'operations/jobs' / f'{job_id}.json').write_text(json.dumps({
            'job_id': job_id, 'node_id': None, 'node_revision': None,
            'state': 'running', 'collection_state': 'not_collected',
        }), encoding='utf-8')
    (root / 'operations/executions/job_1.json').write_text(json.dumps({
        'schema_version': 'job-execution/1', 'job_id': 'job_1',
        'state': 'running', 'platform': 'fixture',
        'collection_state': 'not_collected',
    }), encoding='utf-8')
    (root / 'operations/executions/job_10.json').write_text(json.dumps({
        'schema_version': 'job-execution/1', 'job_id': 'job_10',
        'state': 'succeeded', 'platform': 'fixture',
        'collection_state': 'not_collected',
    }), encoding='utf-8')
    # job_2 intentionally has no execution file yet and should degrade to unknown/not_collected.

    payload = handle_request(
        state,
        {'schema_version': PROVIDER_PROTOCOL, 'request_id': 'job-snapshot',
         'operation': 'route', 'workspace_id': 'web_jobs', 'route': 'snapshot', 'query': {}},
    )

    contracts = ROOT / 'contracts/coragent-web'
    validator = Draft202012Validator(json.loads((contracts / 'research-memory-response.schema.json').read_text()))
    validator.validate(payload)
    assert [(job['job_id'], job['state']) for job in payload['snapshot']['running_jobs']] == [
        ('job_1', 'running'),
        ('job_2', 'unknown'),
    ]
    assert [(job['job_id'], job['state']) for job in payload['snapshot']['uncollected_jobs']] == [
        ('job_10', 'succeeded'),
    ]


def test_web_snapshot_rejects_dangling_execution_symlink(tmp_path):
    root = tmp_path / 'workspace'
    state = tmp_path / 'catalog'
    initialize_workspace(root, 'web_symlink', 'research')
    admit_research_workspace(root)
    register_sources(state, [root])
    (root / 'operations/jobs').mkdir(parents=True, exist_ok=True)
    (root / 'operations/executions').mkdir(parents=True, exist_ok=True)
    (root / 'operations/jobs/job_1.json').write_text(json.dumps({
        'job_id': 'job_1', 'node_id': None, 'node_revision': None,
    }), encoding='utf-8')
    (root / 'operations/executions/job_1.json').symlink_to(tmp_path / 'missing_target.json')

    from research_agent.application.job_state import execution, list_execution_summaries
    with pytest.raises(ValueError, match='execution_path_symlink'):
        execution(root, 'job_1')
    with pytest.raises(ValueError, match='execution_path_symlink'):
        list_execution_summaries(root)
    with pytest.raises(ResearchWebError, match='execution_path_symlink'):
        handle_request(
            state,
            {'schema_version': PROVIDER_PROTOCOL, 'request_id': 'job-symlink',
             'operation': 'route', 'workspace_id': 'web_symlink', 'route': 'snapshot', 'query': {}},
        )
