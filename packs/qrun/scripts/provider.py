"""Qrun resource provider. All queue-specific lifecycle policy stays in this package."""
from __future__ import annotations
import base64
import json
from pathlib import Path
import shlex
import subprocess
import sys

import qrun


def validate(spec):
    allowed = {'state_dir', 'work_roots', 'cpus', 'memory_mb', 'gpus', 'scheduling_policy', 'runtime',
               'start', 'transport', 'ssh_host', 'ssh_config', 'python'}
    if not isinstance(spec, dict) or set(spec) - allowed:
        raise ValueError('invalid queue specification')
    if not isinstance(spec.get('work_roots'), list) or not spec['work_roots']:
        raise ValueError('queue work roots are required')
    for path in [spec.get('state_dir'), *spec['work_roots']]:
        if not isinstance(path, str) or not path.startswith('/') or path == '/' or '..' in Path(path).parts or any(c in path for c in '\0\n\r'):
            raise ValueError('queue requires explicit absolute paths')
    for field in ('cpus', 'memory_mb'):
        if type(spec.get(field)) is not int or spec[field] < 1:
            raise ValueError('queue capacity must be positive')
    if spec.get('transport', 'local') not in {'local', 'ssh'}:
        raise ValueError('invalid queue transport')
    if spec.get('transport') == 'ssh' and (not isinstance(spec.get('ssh_host'), str) or not spec['ssh_host'] or spec['ssh_host'].startswith('-')):
        raise ValueError('SSH host is required')
    if type(spec.get('gpus', 0)) is not int or spec.get('gpus', 0) < 0:
        raise ValueError('invalid GPU capacity')
    if spec.get('runtime', 'auto') not in {'auto', 'portable', 'systemd'}:
        raise ValueError('invalid queue runtime')
    if spec.get('scheduling_policy', 'fifo') not in {'fifo', 'fifo-skip-unfit', 'backfill'}:
        raise ValueError('invalid queue scheduling policy')
    for field in ('python', 'ssh_config'):
        if field in spec and (not isinstance(spec[field], str) or not spec[field] or any(c in spec[field] for c in '\0\n\r')):
            raise ValueError('invalid queue connection setting')
    if type(spec.get('start', True)) is not bool:
        raise ValueError('invalid queue start option')
    return spec


def local(request):
    spec = validate(request['spec'])
    state = Path(spec['state_dir'])
    action = request['action']
    owner = request['context']['owner']
    if action == 'plan':
        return {'state_dir': str(state), 'work_roots': spec['work_roots'], 'transport': spec.get('transport', 'local')}
    if action in {'inspect', 'reconcile'}:
        record = qrun.owned_record(state, owner) if state.exists() else None
        if not record or record.get('removed'):
            return {'ready': False, 'removed': True, 'state_retained': state.exists()}
        # An uncommitted install is not guessed successful after interruption.
        if (state / 'maintenance-snapshot.json').exists():
            if action == 'reconcile':
                qrun.maintain(state, {'operation': 'restore', 'owner': owner, 'cancel_jobs': False})
                return local({**request, 'action': 'inspect'})
            return {'ready': False, 'recovery_required': True, 'handler': record.get('handler')}
        return {'ready': True, 'handler': record['handler'], 'state_dir': str(state)}
    if action == 'destroy':
        return qrun.maintain(state, {'operation': 'remove', 'owner': owner,
                                   'cancel_jobs': request.get('cancel', False), 'purge': request.get('purge', False)})
    if action != 'apply':
        raise ValueError('unsupported queue operation')
    result = qrun.maintain(state, {'operation': 'install', 'owner': owner,
        **{key: spec[key] for key in ('cpus', 'memory_mb', 'gpus', 'scheduling_policy', 'runtime', 'work_roots') if key in spec},
        'start': spec.get('start', True), 'capacity_overrides': ['cpus', 'memory_mb', 'gpus', 'scheduling_policy']})
    qrun.maintain(state, {'operation': 'commit', 'owner': owner})
    return {'ready': True, **result}


def run(request):
    spec = validate(request['spec'])
    if request['action'] == 'plan' or spec.get('transport', 'local') == 'local':
        return local(request)
    # Only this plugin's standalone implementation and explicit resource spec
    # cross SSH. The controller package and configuration are not required there.
    bootstrap = ("import sys,json,base64,tempfile,pathlib,subprocess; p=json.load(sys.stdin); "
        "d=tempfile.TemporaryDirectory(prefix='coragent-provider-'); root=pathlib.Path(d.name); "
        "[(root/n).write_bytes(base64.b64decode(b)) for n,b in p['files'].items()]; "
        "r=subprocess.run([sys.executable,'-B',str(root/'provider.py')],input=json.dumps(p['request']).encode()); "
        "d.cleanup();sys.exit(r.returncode)")
    command = ['ssh', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=15']
    if spec.get('ssh_config'):
        command += ['-F', spec['ssh_config']]
    command += [spec['ssh_host'], shlex.quote(spec.get('python', 'python3')) + ' -B -c ' + shlex.quote(bootstrap)]
    forwarded = {**request, 'spec': {**spec, 'transport': 'local'}}
    files = {name: base64.b64encode(Path(__file__).with_name(name).read_bytes()).decode() for name in ('qrun.py', 'provider.py')}
    completed = subprocess.run(command, input=json.dumps({'files': files, 'request': forwarded}), text=True, capture_output=True, timeout=150)
    response = json.loads(completed.stdout)
    if completed.returncode or not response.get('ok'):
        raise RuntimeError('remote queue operation failed')
    return response['result']


if __name__ == '__main__':
    try:
        print(json.dumps({'schema_version': 'coragent-resource-response/1', 'ok': True, 'result': run(json.load(sys.stdin))}))
    except Exception:
        print(json.dumps({'schema_version': 'coragent-resource-response/1', 'ok': False, 'error': 'Queue operation failed; reconcile the owned instance.'}))
        raise SystemExit(2)
