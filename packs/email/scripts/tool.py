"""CoRAgent process-tool adapter; credentials and delivery state stay local."""
import json
import os
from pathlib import Path
import sys
from notify_lib import delivery
from notify_lib.artifacts import workspace_path


def main():
    request = json.load(sys.stdin)
    if not isinstance(request, dict) or request.get('schema_version') != 'coragent-plugin-tool-request/1':
        raise ValueError('unsupported plugin tool request schema')
    context = request['context']
    root = Path(context['workspace_root'])
    config_dir = context.get('config_dir')
    if isinstance(config_dir, str) and config_dir and not os.environ.get('CORAGENT_PLUGIN_EMAIL_CONFIG', '').strip():
        os.environ['CORAGENT_PLUGIN_EMAIL_CONFIG'] = str(Path(config_dir) / 'smtp.toml')
    args = request['arguments']
    if request['tool'] == 'check':
        config = delivery.load_notification_config()
        result = {'enabled': config.enabled, 'recipient': config.recipient, 'transport': config.provider}
    elif request['tool'] in ('prepare', 'send'):
        _, path = workspace_path(root, args['request_file'], must_exist=True)
        result = (delivery.prepare_email(root, json.loads(path.read_text())) if request['tool'] == 'prepare'
                  else delivery.send_email(root, path))
    else:
        raise ValueError('unknown email tool')
    print(json.dumps({'schema_version': 'coragent-plugin-tool-response/1', 'ok': True, 'result': result}))


if __name__ == '__main__':
    try:
        main()
    except Exception:
        print(json.dumps({'schema_version': 'coragent-plugin-tool-response/1', 'ok': False,
                          'error': 'Email operation failed; inspect the local configuration or delivery receipt before retrying.'}))
