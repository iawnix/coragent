"""Runtime-owned Job observations and automatic research journal entries."""
from pathlib import Path
import re
from research_agent.foundation.transactions import TransactionCoordinator, read_json, write_json, workspace_transaction
from research_agent.foundation.path_safety import path_has_symlink
from datetime import datetime, timezone
from research_agent.jobs.models import ACTIVE_JOB_STATES, JobState, TERMINAL_JOB_STATES
from research_agent.research.operational_ids import allocate_id

TERMINAL = TERMINAL_JOB_STATES
KNOWN_JOB_STATES = frozenset(JobState) | {'started'}
PRE_RUNNING_STATES = frozenset({'created', 'started', 'submitted', 'queued', 'held'})
_JOB_ID_PATTERN = re.compile(r'^job_[1-9][0-9]*$')


def execution(root, job_id):
    path = Path(root) / 'operations/executions' / (job_id + '.json')
    if path_has_symlink(path):
        raise ValueError('reference_symlink')
    return read_json(path)


def list_execution_summaries(root):
    """Read local observations, including interrupted dispatches, for research views."""
    root = Path(root)
    jobs_dir = root / 'operations/jobs'
    executions_dir = root / 'operations/executions'
    if path_has_symlink(jobs_dir) or path_has_symlink(executions_dir):
        raise ValueError('reference_symlink')
    if not jobs_dir.is_dir():
        return []
    rows = []
    for path in sorted(jobs_dir.glob('*.json')):
        if path_has_symlink(path):
            raise ValueError('reference_symlink')
        intent = read_json(path)
        if not isinstance(intent, dict):
            continue
        job_id = intent.get('job_id')
        if not isinstance(job_id, str) or not job_id:
            continue
        try:
            current = execution(root, job_id)
        except FileNotFoundError:
            current = {}
        row = {key: current.get(key, intent.get(key)) for key in (
            'job_id', 'node_id', 'node_revision', 'state', 'collection_state',
            'latest_result_receipt_ref', 'error', 'execution_conflict')}
        row['state'] = current.get('state', 'unknown')
        row['collection_state'] = current.get('collection_state', 'not_collected')
        rows.append(row)
    rows.sort(key=lambda item: (0, int(item['job_id'].split('_')[1]), item['job_id'])
              if _JOB_ID_PATTERN.fullmatch(item['job_id']) else (1, 0, item['job_id']))
    return rows


def list_executions(root, *, session_id=None, user_task_id=None, limit=50, cursor=None):
    """Read persisted Job observations and ownership without polling a platform."""
    from .job_manager import read_binding
    root = Path(root)
    with TransactionCoordinator(root).locked():
        bindings = {row['job_id']: row for path in (root / 'operations/monitors').glob('*/binding.json')
                    for row in [read_binding(path)]}
        rows = []
        for path in sorted((root / 'operations/executions').glob('*.json'), key=lambda p: int(p.stem.split('_')[1])):
            if cursor is not None and int(path.stem.split('_')[1]) <= int(cursor.split('_')[1]):
                continue
            binding = bindings.get(path.stem, {})
            if session_id is not None and binding.get('session_id') != session_id:
                continue
            if user_task_id is not None and binding.get('user_task_id') != user_task_id:
                continue
            rows.append({**execution(root, path.stem), 'session_id': binding.get('session_id'),
                         'user_task_id': binding.get('user_task_id')})
            if len(rows) > limit:
                break
        return {'jobs': rows[:limit], 'next_cursor': rows[limit - 1]['job_id'] if len(rows) > limit else None}


def register_execution(root, spec, platform):
    value = {'schema_version': 'job-execution/1', 'job_id': spec.job_id, 'state': 'submitted',
             'platform': platform, 'command': list(spec.command), 'metadata': dict(spec.metadata),
             'collection_state': 'not_collected',
             **({'execution_item': spec.metadata['execution_item']} if 'execution_item' in spec.metadata else {}),
             **spec.metadata.get('research_binding', {'node_id': None, 'node_revision': None})}
    write_json(Path(root) / 'operations/executions' / (spec.job_id + '.json'), value)
    persist_event(root, kind='job', title='Calculation submitted',
                  content=f'Job {spec.job_id} submitted on {platform}.', references=[spec.job_id],
                  data=value, node_id=value['node_id'], node_revision=value['node_revision'], identity=['job', spec.job_id, 'submitted'])


@workspace_transaction('job.observe')
def _observe(root, request):
    job_id, value = request['job_id'], request['value']
    old = execution(root, job_id)
    status = value.get('status', value)
    state = status.get('state')
    if state not in KNOWN_JOB_STATES:
        return None
    if old['state'] in TERMINAL and state == 'collected':
        status = {**status, 'state': old['state']}
        state = old['state']
    if old['state'] in TERMINAL and state != old['state']:
        if state not in TERMINAL | {'unknown'}:
            return None
        if not value.get('_reconciled') or state == 'unknown':
            conflict = {'code': 'job_terminal_conflict', 'confirmed_state': old['state'],
                        'observed_state': state, 'recovery': 'job_reconcile'}
            if old.get('execution_conflict') != conflict:
                write_json(Path(root) / 'operations/executions' / (job_id + '.json'), {**old, 'execution_conflict': conflict})
                persist_event(root, kind='job', title='Calculation status conflict',
                              content=f'Job {job_id} requires reconciliation.', references=[job_id], data={**conflict, 'job_id': job_id}, node_id=old.get('node_id'), node_revision=old.get('node_revision'))
            return conflict
    if old['state'] == 'running' and state in PRE_RUNNING_STATES:
        return None
    updated = {**old, **{k: status.get(k) for k in ('state', 'exit_code', 'started_at', 'finished_at', 'error')}}
    # One identity per uninterrupted gap, even if the transport error changes.
    # The timestamp belongs to the local observer, independent of scheduler clocks.
    if state == 'unknown':
        gap = old.get('observation_gap') or {}
        updated['observation_gap'] = {
            'since': gap.get('since') or datetime.now(timezone.utc).isoformat(),
            'receipt_missing': request.get('receipt_missing', False),
        }
    else:
        updated.pop('observation_gap', None)
    if value.get('_reconciled') and state != 'unknown':
        updated['execution_conflict'] = None
    if 'output_validation' in value:
        updated['output_validation'] = value['output_validation']
    if 'result_receipt' in value:
        updated['latest_result_receipt_ref'] = value['result_receipt']['receipt_id']
        updated['collection_state'] = value['result_receipt']['collection_state']
        updated['artifact_refs'] = value['result_receipt']['artifact_refs']
    if updated == old:
        return None
    write_json(Path(root) / 'operations/executions' / (job_id + '.json'), updated)
    persist_event(root, kind='job', title='Calculation '+state,
                  content=f'Job {job_id}: {state}; outputs {updated["collection_state"]}. '+(updated.get('error') or ''),
                  references=[job_id, *updated.get('artifact_refs', [])], data=updated, node_id=old.get('node_id'), node_revision=old.get('node_revision'))


def observe_execution(root, receipt, value, *, receipt_missing=False):
    return _observe(root, {'job_id': receipt.job_id, 'value': value, 'receipt_missing': receipt_missing})


def execution_observation(root, receipt, status):
    observation = {key: status.get(key) for key in ('state', 'exit_code', 'started_at', 'finished_at', 'error')}
    observation.update(workspace_id=receipt.workspace_id, job_id=receipt.job_id,
                       source='job_manager', schema_version='execution-observation/2')
    observation['observation_id'] = allocate_id(root, 'obs', observation)
    return observation


def persist_event(root, *, kind, title, content, references=(), data=None, identity=None, node_id=None, node_revision=None):
    """Persist a runtime fact with the receipt transaction; Memory is a replayable projection."""
    value = {'kind': kind, 'title': title, 'content': content, 'references': list(references),
             'data': data or {}, 'node_id': node_id, 'node_revision': node_revision}
    key = identity if identity is not None else value
    event_id = allocate_id(root, 'runtime', key)
    path = Path(root) / 'operations/events' / (event_id + '.json')
    if not path.exists():
        write_json(path, {'schema_version': 'runtime-event/1', 'event_id': event_id,
                         'created_at': datetime.now(timezone.utc).isoformat(), **value})
    return event_id


def project_events(root):
    """Replay durable facts without putting Memory availability on the execution path."""
    errors = []
    for path in sorted((Path(root) / 'operations/events').glob('*.json')):
        receipt_path = Path(root) / 'operations/event-projections' / path.name
        if receipt_path.exists():
            continue
        try:
            from research_agent.research.records import record_event
            event = read_json(path)
            request = {key: value for key, value in event.items() if key not in {'schema_version', 'created_at'}}
            result = record_event(root, request)
            write_json(receipt_path, {'event_id': event['event_id'], 'record_ref': result.get('ref')})
        except Exception as exc:
            errors.append({'event_id': path.stem, 'error': str(exc)})
    return errors
