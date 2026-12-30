"""Durable, domain-neutral Job wake outbox. Never sends notifications."""
import hashlib
import json
import re
import time
import uuid
from dataclasses import dataclass
from types import SimpleNamespace
from research_agent.jobs import JobState, TERMINAL_JOB_STATES
from datetime import datetime, timezone
from pathlib import Path
from importlib.resources import files
from jsonschema import Draft202012Validator
from research_agent.foundation.transactions import TransactionCoordinator, workspace_transaction, write_json, read_json
from .execution import _recorded_job_manager, _receipt
from research_agent.research.operational_ids import allocate_id

_CONTRACTS = json.loads(files(__package__).joinpath('monitor_contracts.json').read_text())
_VALIDATORS = {name: Draft202012Validator(schema) for name, schema in _CONTRACTS.items()}
JOB_EVENT_IDS_LIMIT = json.loads(files(__package__).joinpath('monitor_limits.json').read_text())['max_event_ids']
_TERMINAL_STATES = frozenset(state.value for state in TERMINAL_JOB_STATES)


def validate_record(kind, value):
    if not _VALIDATORS[kind].is_valid(value):
        raise ValueError(f'monitor_{kind}_schema_invalid')
    return value


def now():return datetime.now(timezone.utc).isoformat()
def read(path):return read_json(path)
def write(path,value):
    write_json(path, value)
def digest(value):return 'sha256:'+hashlib.sha256(json.dumps(value,sort_keys=True).encode()).hexdigest()


def read_binding(path):
    return validate_record('binding', read(path))


def read_delivery(path):
    return validate_record('delivery', read(path))


def monitor_view(path):
    """Project existing observations and outbox facts for Host clients."""
    binding = read_binding(path)
    pending = [row for p in sorted((path.parent / 'deliveries').glob('*.json'))
               if not (row := read_delivery(p)).get('delivered')]
    events = [validate_event(read(p)) for p in (path.parent / 'events').glob('*.json')]
    latest = max(events, key=lambda event: event['sequence'], default={})
    errors = [row['error'] for row in pending if row.get('error')]
    return {**binding, 'pending_count': len(pending),
            'last_observed_at': latest.get('observed_at'),
            'last_error': errors[-1] if errors else latest.get('error')}


def bind(root, intent, session_id):
    if not session_id:return
    job=intent['job_id'];mid=allocate_id(root, 'monitor', job)
    path=root/'operations/monitors'/mid/'binding.json'
    if path.exists():
        read_binding(path)
        return
    manifest=read(root/'workspace_manifest.json')
    write(path,{'schema_version':'coragent-job-monitor/2','monitor_id':mid,'workspace_id':manifest['workspace_id'],
        'job_id':job,'node_id':intent.get('node_id'),'node_revision':intent.get('node_revision'),
        'user_task_id':intent.get('user_task_id'),
        'job_digest':digest(intent),'session_id':session_id,'wake_policy':'next_run','notify_policy':'none',
        'created_at':now(),'sequence':0,'last_state':None})


def command(root, action, args):
    root=Path(root).resolve();base=root/'operations/monitors'
    if action == 'tick':
        return _tick(root, base, args)
    if action == 'tick_batch':
        return _tick_batch(root, args)
    if action == 'settle_orphan':
        from .execution import settle_orphan
        return settle_orphan(root, {**args, 'workspace_root': str(root)})
    with TransactionCoordinator(root).locked():
        return _command(root,base,action,args)


def _endpoint(intent):
    return digest([intent['platform'], intent.get('route'), intent.get('target_config_digest')])


def _command(root,base,action,args):
    manifest=read(root/'workspace_manifest.json');workspace_id=manifest['workspace_id']
    bindings=sorted(base.glob('*/binding.json'))
    if args.get('monitor_id'):bindings=[p for p in bindings if p.parent.name==args['monitor_id']]
    if action == 'observations':
        observations, errors = [], []
        for path in bindings:
            try:
                binding = read_binding(path)
                # Terminal Jobs with committed wake events do not need periodic
                # polling; delivery of their outbox events is tracked by pending.
                if binding['last_state'] in _TERMINAL_STATES and binding['sequence'] > 0:
                    continue
                intent = read(root / 'operations/jobs' / (binding['job_id'] + '.json'))
                if intent['schema_version'] != 'job_intent/4' or intent['job_id'] != binding['job_id']:
                    raise ValueError('monitor_job_intent_mismatch')
                item = {'monitor_id': binding['monitor_id'], 'platform': intent['platform'],
                        'endpoint': _endpoint(intent)}
                transport = (intent.get('route') or {}).get('transport')
                if transport in ('local', 'ssh'):
                    item['transport'] = transport
                # A cancel can be acknowledged between two long-running polls.
                # This local hint only changes timing; status still verifies the receipt.
                if intent.get('cwd'):
                    cwd = Path(intent['cwd']).resolve()
                    if (cwd.is_relative_to(root / 'runs/jobs' / binding['job_id'])
                            and (cwd / 'cancel.request').is_file()):
                        item['cancelling'] = True
                observations.append(item)
            except Exception as error:
                errors.append(f'{path.parent.name}: {error}')
        return {'observations': observations, 'registration_errors': errors}
    if action in {'list','status'}:
        result = {'workspace_id':workspace_id,'monitors':[monitor_view(p) for p in bindings]}
        if action == 'status':
            # Observation must not claim, batch or retry the delivery outbox.
            result['pending_deliveries'] = [
                {key: row.get(key) for key in ('session_id', 'request_id', 'event_id', 'error')}
                for binding in bindings for path in sorted((binding.parent/'deliveries').glob('*.json'))
                if not (row := read_delivery(path)).get('delivered')]
        return result
    if action=='health':
        write(base/'health.json',{'checked_at':now(),'error':args.get('error')});return {'ok':True}
    if action=='tick':
        raise ValueError('tick must observe outside the workspace transaction')
    return _delivery_command(root,base,action,args)


def _valid_monitor_id(value):
    return (isinstance(value, str) and value and value not in {'.', '..'}
            and '/' not in value and '\\' not in value and '\0' not in value)


def _tick(root, base, args):
    selected = args.get('monitor_ids')
    if selected is not None:
        if (not isinstance(selected, list) or not 1 <= len(selected) <= 256
                or not all(map(_valid_monitor_id, selected))):
            raise ValueError('monitor_ids must contain 1–256 monitor identities')
        bindings = [base / value / 'binding.json' for value in dict.fromkeys(selected)]
        bindings = [path for path in bindings if path.is_file()]
    else:
        bindings = sorted(base.glob('*/binding.json'))
    result = {'monitors': [], 'registration_errors': []}
    _observe([(root, path, result) for path in bindings], args.get('timeout_seconds', 0))
    return result


def _tick_batch(root, args):
    """The trusted Host sends only workspace paths, monitor ids and a route digest."""
    from research_agent.foundation.path_safety import path_has_symlink
    from research_agent.research.workspace import validate_workspace_manifest
    items, endpoint = args.get('items'), args.get('endpoint')
    if (not isinstance(items, list) or not 1 <= len(items) <= 256
            or not isinstance(endpoint, str) or not re.fullmatch(r'sha256:[a-f0-9]{64}', endpoint)):
        raise ValueError('invalid observation batch')
    entries, results, seen, identities = [], [], set(), {}
    for item in items:
        if not isinstance(item, dict) or not _valid_monitor_id(item.get('monitor_id')):
            raise ValueError('invalid monitor identity')
        workspace, mid = item.get('workspace'), item['monitor_id']
        if not isinstance(workspace, str) or not Path(workspace).is_absolute() or '..' in Path(workspace).parts:
            raise ValueError('invalid observation workspace')
        target = Path(workspace)
        if (not results and target != root) or (target, mid) in seen:
            raise ValueError('invalid or duplicate observation target')
        seen.add((target, mid))
        result = {'workspace': workspace, 'monitor_id': mid, 'monitors': [], 'registration_errors': []}
        results.append(result)
        try:
            binding = target / 'operations/monitors' / mid / 'binding.json'
            if path_has_symlink(binding):
                raise ValueError('monitor_path_symlink')
            if not binding.is_file():
                continue
            if target not in identities:
                manifest = validate_workspace_manifest(read(target / 'workspace_manifest.json'), target,
                                                       require_ready=True, validate_documents=False)
                identities[target] = manifest['workspace_id']
            entries.append((target, binding, result))
        except Exception as exc:
            result['registration_errors'].append(str(exc))
    _observe(entries, args.get('timeout_seconds', 0), endpoint=endpoint, identities=identities)
    return {'items': results}


def _record_status(root, result, row, receipt, status):
    value = {key: getattr(status, key, None) for key in ('exit_code', 'started_at', 'finished_at', 'error', 'diagnostics')}
    value['state'] = status.state.value
    observed = _commit_observation(root, {'monitor_id': row['monitor_id'],
        'status': value, 'receipt': receipt.__dict__ if receipt else None})
    if value['state'] == JobState.UNKNOWN.value and value['error']:
        observed['error'] = value['error']
    diagnostics = value.get('diagnostics') or {}
    if diagnostics.get('cancel_requested') is True or diagnostics.get('cancellation_acknowledged') is True:
        observed['cancelling'] = True
    status_many = diagnostics.get('status_many')
    if isinstance(status_many, bool):
        observed['status_many'] = status_many
    result['monitors'].append(observed)


@dataclass(frozen=True)
class _Observation:
    root: Path
    result: dict
    binding: dict
    receipt: object
    platform: object


def _observe(entries, timeout, *, endpoint=None, identities=None):
    from research_agent.jobs.command_scope import observation_deadline
    groups = {}
    for root, path, result in entries:
        try:
            try:
                row = read_binding(path)
            except FileNotFoundError:
                # The inventory may have changed since discovery or is_file().
                continue
            if row['monitor_id'] != path.parent.name:
                raise ValueError('monitor_binding_mismatch')
            intent = read(root / 'operations/jobs' / (row['job_id'] + '.json'))
            route = _endpoint(intent)
            if endpoint is not None and (route != endpoint or row['workspace_id'] != identities[root]
                                         or intent['workspace_id'] != identities[root]
                                         or intent['job_id'] != row['job_id']):
                raise ValueError('monitor_route_or_workspace_changed')
            runtime = _recorded_job_manager(root, row['job_id'])
            try:
                receipt = _receipt(root, {'job_id': row['job_id']}, runtime=runtime)
            except FileNotFoundError:
                from .execution import _operator_settled_execution
                from .execution_staging import is_dispatch_active
                if _operator_settled_execution(root, row['job_id']) is not None:
                    result['monitors'].append({'monitor_id': row['monitor_id'], 'state': 'failed'})
                    continue
                if is_dispatch_active(root, row['job_id']):
                    result['monitors'].append({'monitor_id': row['monitor_id'], 'state': JobState.SUBMITTED.value})
                    continue
                try:
                    receipt = _receipt(root, {'job_id': row['job_id']}, runtime=runtime)
                except FileNotFoundError:
                    if _operator_settled_execution(root, row['job_id']) is not None:
                        result['monitors'].append({'monitor_id': row['monitor_id'], 'state': 'failed'})
                        continue
                    _record_status(root, result, row, None, SimpleNamespace(state=JobState.UNKNOWN, exit_code=None,
                        error='dispatch intent has no receipt; reconcile required'))
                    continue
            if endpoint is not None and (receipt.workspace_id != identities[root] or receipt.job_id != row['job_id']
                                         or receipt.platform != intent['platform']
                                         or Path(receipt.cwd).resolve() != Path(intent['cwd']).resolve()
                                         or not Path(receipt.cwd).resolve().is_relative_to(root / 'runs/jobs' / row['job_id'])):
                raise ValueError('monitor_receipt_mismatch')
            platform = runtime._platform(receipt.platform)
            groups.setdefault(route, []).append(_Observation(root, result, row, receipt, platform))
        except Exception as exc:
            result['registration_errors'].append(str(exc))
    for group in groups.values():
        with observation_deadline(timeout):
            platform = group[0].platform
            for offset in range(0, len(group), 256):
                batch = group[offset:offset + 256]
                try:
                    receipts = [entry.receipt for entry in batch]
                    if len(receipts) == 1 or not hasattr(platform, 'statuses'):
                        statuses = [platform.status(r) for r in receipts]
                    elif endpoint is not None:
                        statuses = platform.statuses(receipts, batch_confirmed=True)
                    else:
                        statuses = platform.statuses(receipts)
                    if len(statuses) != len(batch):
                        raise ValueError('incomplete batch status response')
                except Exception as exc:
                    # Single-workspace ticks share one response. Host batches
                    # carry a separate response for every workspace/monitor.
                    for entry in (batch if endpoint else batch[:1]):
                        entry.result['registration_errors'].append(str(exc))
                    continue
                for entry, status in zip(batch, statuses):
                    try:
                        _record_status(entry.root, entry.result, entry.binding, entry.receipt, status)
                    except Exception as exc:
                        entry.result['registration_errors'].append(f"{entry.binding['monitor_id']}: {exc}")


@workspace_transaction('job.monitor_observation')
def _commit_observation(root, request):
    p=root/'operations/monitors'/request['monitor_id']/'binding.json'
    row=read_binding(p)
    status=SimpleNamespace(**request['status'])
    if not request['receipt']:
        from .execution import _operator_settled_execution
        if _operator_settled_execution(root, row['job_id']) is not None:
            return {'monitor_id': row['monitor_id'], 'state': 'failed'}
    receipt=SimpleNamespace(**request['receipt']) if request['receipt'] else SimpleNamespace(
        job_id=row['job_id'], workspace_id=row['workspace_id'], metadata={})
    if receipt:
        if receipt.job_id!=row['job_id']:
            raise ValueError('monitor_binding_mismatch')
        from .job_state import observe_execution
        conflict = observe_execution(root, receipt, request['status'], receipt_missing=not request['receipt'])
        if conflict:
            status.state = "unknown"
            status.error = "job_terminal_conflict: explicit reconciliation required"
    state=status.state
    result={'monitor_id':row['monitor_id'],'state':state}
    diagnostics = getattr(status, 'diagnostics', {}) or {}
    threshold = receipt.metadata.get('queue_wait_seconds') if receipt is not None else None
    queue_wait = (state in {'queued','held'} and threshold and
                  (diagnostics.get('wait_seconds') or 0) >= threshold and not row.get('queue_wait_reported'))
    if state==row.get('last_state') and not queue_wait:return result
    if queue_wait: row['queue_wait_reported'] = True
    previous=row.get('last_state');row['last_state']=state
    # Queue/running transitions are retained without waking the Agent.
    if state not in {'succeeded','failed','timed_out','cancelled','unknown'} and not queue_wait:
        write(p,row);return result
    row['sequence']+=1
    eid=allocate_id(root, 'event', [row['monitor_id'], row['sequence'], state])
    event={**row,'schema_version':'coragent-job-monitor-event/2','event_id':eid,'state':state,
        'previous_state':previous,'status_digest':digest({'state':state,'exit_code':status.exit_code}),
        'program_status':None,'exit_status':status.exit_code,'error_class':None,
        'error':status.error,'observed_at':now(),'status':{'state':state,'exit_code':status.exit_code,'diagnostics':diagnostics, 'reason':'queue_wait_exceeded' if queue_wait else 'state_changed'}}
    write(p.parent/'events'/f'{eid}.json',event)
    write(p.parent/'deliveries'/f'{eid}.json',{'schema_version':'coragent-job-monitor-delivery/2','event_id':eid,'session_id':row['session_id'],
        'request_id':'job-wake:'+eid,'delivered':False})
    write(p,row)
    return result



def _delivery_command(root,base,action,args):
    deliveries=sorted(base.glob('*/deliveries/*.json'))
    if action=='pending':
        pending = [(p, row) for p in deliveries if not (row := read_delivery(p)).get('delivered')]
        for path, _ in pending:
            read_binding(path.parent.parent / 'binding.json')
        # Persist immutable batch membership before Host admission. Retries and
        # uncertain RPC outcomes must reuse both identity and message payload.
        sessions = {}
        for path, row in pending:
            if not row.get('batch_event_ids'):
                sessions.setdefault(row.get('session_id'), []).append((path, row))
        for rows in sessions.values():
            rows.sort(key=lambda item: _event_number(item[1]['event_id']))
            for offset in range(0, len(rows), JOB_EVENT_IDS_LIMIT):
                _assign_batch(root, rows[offset:offset + JOB_EVENT_IDS_LIMIT])
        # Task Controller owns admission policy; the outbox retains facts only.
        # Keep a partially acknowledged batch ahead of newer events by using
        # its full immutable membership, including already delivered members.
        return {'deliveries': sorted((row for _, row in pending), key=_delivery_order)}
    if action in {'claim', 'complete'}:
        return _batch_delivery(root, deliveries, action, args)
    eid=args.get('event_id')
    path=next((p for p in deliveries if p.stem==eid),None)
    if path is None:raise ValueError('unknown monitor event')
    if action=='event':
        return validate_event(read(path.parent.parent/'events'/f'{eid}.json'))
    raise ValueError('unknown monitor command')


def _batch_delivery(root, paths, action, args):
    if args.get('channel') != 'wake':
        return {'claimed': False}
    request_id = args.get('request_id')
    if not isinstance(request_id, str) or not request_id:
        raise ValueError('monitor_request_id_required: claim and complete select a fixed batch')
    rows = [(path, row) for path in paths if (row := read_delivery(path))['request_id'] == request_id]
    if not rows:
        raise ValueError('unknown monitor batch')
    for path, _ in rows:
        read_binding(path.parent.parent / 'binding.json')
    first = rows[0][1]
    members = first.get('batch_event_ids')
    if (not members or set(members) != {row['event_id'] for _, row in rows}
            or any(row['session_id'] != first['session_id'] or row.get('batch_event_ids') != members
                   for _, row in rows)):
        raise ValueError('monitor_batch_membership_invalid')
    pending = [(path, row) for path, row in rows if not row['delivered']]
    coordinator = TransactionCoordinator(root)
    if action == 'claim':
        if not pending:
            return {'claimed': False}
        if len(members) > JOB_EVENT_IDS_LIMIT:
            raise ValueError('monitor_batch_too_large: preserve the original request; '
                             'verify that Pi never accepted it before repairing the batch')
        if any(row.get('lease_until', 0) > time.time() for _, row in pending):
            return {'claimed': False}
        events = []
        for path, row in sorted(rows, key=lambda item: item[1]['event_id']):
            event = validate_event(read(path.parent.parent / 'events' / path.name))
            if event['event_id'] != row['event_id'] or event['session_id'] != row['session_id']:
                raise ValueError('monitor_delivery_binding_mismatch')
            events.append(event)
        token, lease_until = uuid.uuid4().hex, time.time() + 60
        writes = {str(path.relative_to(root)): {**row, 'claim_token': token, 'lease_until': lease_until}
                  for path, row in pending}
        result = {'claimed': True, 'request_id': request_id, 'session_id': first['session_id'],
                  'claim_token': token, 'lease_until': lease_until}
        committed = coordinator.commit_files('monitor-claim:' + token, 'job.monitor_claim',
            {'request_id': request_id, 'claim_token': token}, writes=writes, result=result)['result']
        # Immutable events and membership already live in the outbox. Return
        # them to the caller without copying them into every retry receipt.
        return {**committed, 'batch_event_ids': members, 'events': events}
    token = args.get('claim_token')
    if not isinstance(token, str) or not token:
        raise ValueError('stale wake claim')
    transaction_id = 'monitor-complete:' + token
    payload = {'request_id': request_id, 'claim_token': token,
               'delivered': bool(args.get('delivered')), 'error': args.get('error')}
    if coordinator.get(transaction_id):
        return coordinator.commit_files(transaction_id, 'job.monitor_complete', payload,
                                        writes={}, result={})['result']
    if not pending or any(row.get('claim_token') != token or row.get('lease_until', 0) <= time.time()
                          for _, row in pending):
        raise ValueError('stale wake claim')
    writes = {str(path.relative_to(root)): {**row, 'delivered': payload['delivered'],
              'error': payload['error'], 'lease_until': 0} for path, row in pending}
    return coordinator.commit_files(transaction_id, 'job.monitor_complete', payload,
                                    writes=writes, result={'ok': True})['result']


def _event_number(event_id):
    return int(event_id.removeprefix('event_'))


def _delivery_order(row):
    members = row.get('batch_event_ids') or [row['event_id']]
    return row['session_id'], min(map(_event_number, members)), _event_number(row['event_id'])


def _assign_batch(root, rows):
    ids = sorted(row['event_id'] for _, row in rows)
    batch_digest = hashlib.sha256(':'.join(ids).encode()).hexdigest()
    request_id = 'job-wake-batch:' + batch_digest
    writes = {str(path.relative_to(root)): {**row, 'request_id': request_id, 'batch_event_ids': ids}
              for path, row in rows}
    # One redo decision owns every member. A crash during file replacement is
    # recovered before the next pending/claim observes this batch.
    TransactionCoordinator(root).commit_files('monitor-batch:' + batch_digest, 'job.monitor_batch',
        {'session_id': rows[0][1]['session_id'], 'event_ids': ids}, writes=writes,
        result={'request_id': request_id, 'event_ids': ids})
    for path, row in rows:
        row.update(writes[str(path.relative_to(root))])


def validate_event(event):
    return validate_record('event', event)


def assess(root, event_id, session_id):
    if not isinstance(event_id, str) or not re.fullmatch(r"event_[1-9][0-9]*", event_id):
        raise ValueError("invalid monitor event identity")
    root = Path(root)
    with TransactionCoordinator(root).locked():
        paths = list((root / "operations/monitors").glob(f"*/events/{event_id}.json"))
        if len(paths) != 1:
            raise ValueError("unknown monitor event")
        event = validate_event(read(paths[0]))
        if event["workspace_id"] != read(root / "workspace_manifest.json")["workspace_id"] or event["session_id"] != session_id:
            raise ValueError("monitor event belongs to another workspace or session")
        delivery = read_delivery(paths[0].parent.parent / "deliveries" / paths[0].name)
        if delivery['event_id'] != event_id or delivery['session_id'] != session_id:
            raise ValueError("monitor_delivery_binding_mismatch")
        obsolete = bool(delivery.get("delivered"))
        read_binding(paths[0].parent.parent / "binding.json")
        return {"event_id": event_id, "event": event, "obsolete": obsolete,
                "admitted": not obsolete, "reason": "already_delivered" if obsolete else "attention_required",
                "delivery_token": digest({"event_id": event_id, "request_id": delivery["request_id"], "delivered": obsolete})}
