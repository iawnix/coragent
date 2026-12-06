"""Manage one owned marker file. Never recursively remove a user directory."""
import json
import os
from pathlib import Path
import sys


def main():
    request = json.load(sys.stdin)
    if request.get('schema_version') != 'coragent-resource-request/1':
        raise ValueError('Unsupported resource request schema_version')
    action, context = request['action'], request['context']
    path = Path(request['spec']['path'])
    if not path.is_absolute() or not path.parent.is_dir():
        raise ValueError('Resource path must be absolute inside an existing directory')
    if any(p.is_symlink() for p in [path, *path.parents]):
        raise ValueError('Resource path cannot contain symlinks')
    identity = {'owner': context['owner'], 'resource_id': context['resource_id'],
                'creation_operation_id': context['creation_operation_id']}
    if action == 'plan':
        result = {'ready': False, 'path': str(path), 'exists': path.exists()}
    else:
        if path.exists():
            if not path.is_file() or json.loads(path.read_text()) != identity:
                raise ValueError('Resource belongs to another owner')
        if action in {'apply', 'update'} and not path.exists():
            # Exclusive create: a lost response is reconciled by reading this identity.
            with path.open('x') as stream:
                os.fchmod(stream.fileno(), 0o600)
                json.dump(identity, stream)
                stream.flush()
                os.fsync(stream.fileno())
        elif action == 'destroy':
            path.unlink(missing_ok=True)
        elif action not in {'apply', 'update', 'inspect', 'reconcile'}:
            raise ValueError('Unsupported resource action')
        result = {'ready': path.exists(), 'removed': action == 'destroy' and not path.exists()}
    print(json.dumps({'schema_version': 'coragent-resource-response/1', 'ok': True, 'result': result}))


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        print(json.dumps({'schema_version': 'coragent-resource-response/1', 'ok': False, 'error': str(exc)}))
