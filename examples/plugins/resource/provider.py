"""Manage one owned marker file. Never recursively remove a user directory."""
import json
import os
from pathlib import Path
import sys

request = json.load(sys.stdin)
assert request['schema_version'] == 'coragent-resource-request/1'
action, context = request['action'], request['context']
path = Path(request['spec']['path'])
assert path.is_absolute() and path.parent.is_dir()
assert not any(p.is_symlink() for p in [path, *path.parents])
identity = {'owner': context['owner'], 'resource_id': context['resource_id'],
            'creation_operation_id': context['creation_operation_id']}
if action == 'plan':
    result = {'ready': False, 'path': str(path), 'exists': path.exists()}
else:
    if path.exists():
        assert path.is_file() and json.loads(path.read_text()) == identity, 'Resource belongs to another owner'
    if action == 'apply' and not path.exists():
        # Exclusive create: a lost response is reconciled by reading this identity.
        with path.open('x') as stream:
            os.fchmod(stream.fileno(), 0o600)
            json.dump(identity, stream)
            stream.flush()
            os.fsync(stream.fileno())
    elif action == 'destroy':
        path.unlink(missing_ok=True)
    elif action not in {'apply', 'inspect', 'reconcile'}:
        raise ValueError('Unsupported resource action')
    result = {'ready': path.exists(), 'removed': action == 'destroy' and not path.exists()}
print(json.dumps({'schema_version': 'coragent-resource-response/1', 'ok': True, 'result': result}))
