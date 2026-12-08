"""email_v1: one JSON request on stdin, one JSON response on stdout."""
import json
import os
from pathlib import Path
import sys
from notify_lib import delivery
from notify_lib.artifacts import workspace_path
from notify_lib.errors import notification_error_payload


def _resolve_request_file(root: Path, raw_path: object) -> Path:
    if not isinstance(raw_path, str) or not raw_path.strip() or '\x00' in raw_path:
        raise ValueError('request_file must be a non-empty path')
    candidate = Path(raw_path)
    if not candidate.is_absolute():
        if raw_path.replace('\\', '/').startswith(('reports/', 'artifacts/')):
            _, resolved = workspace_path(root, raw_path, must_exist=True)
            return resolved
        candidate = root / candidate
    if any(part == '..' for part in candidate.parts):
        raise ValueError('request_file cannot traverse outside workspace')
    resolved_root = root.resolve(strict=True)
    current = candidate
    while True:
        if current.is_symlink():
            raise ValueError('request_file cannot contain a symbolic link')
        if current == resolved_root or current.parent == current:
            break
        current = current.parent
    resolved = candidate.resolve(strict=False)
    if not resolved.is_relative_to(resolved_root):
        raise ValueError('request_file must reside within the workspace')
    if not resolved.is_file():
        raise ValueError('request_file does not exist')
    return resolved


def main():
    try:
        config_dir = os.environ.get('CORAGENT_PLUGIN_CONFIG_DIR', '').strip()
        if config_dir and not os.environ.get('CORAGENT_PLUGIN_EMAIL_CONFIG', '').strip():
            os.environ['CORAGENT_PLUGIN_EMAIL_CONFIG'] = str(Path(config_dir) / 'smtp.toml')
        request = json.load(sys.stdin)
        if not isinstance(request, dict):
            raise ValueError('email_v1 request must be an object')
        root = Path(request['root']).resolve(strict=True)
        action = request['action']
        if action == 'check':
            config = delivery.load_notification_config()
            result = {'enabled': config.enabled, 'recipient': config.recipient, 'transport': config.provider}
        elif action == 'prepare':
            result = delivery.prepare_email(root, request['message'])
        elif action == 'send':
            result = delivery.send_email(root, _resolve_request_file(root, request.get('request_file')))
        elif action == 'status':
            _, receipt = workspace_path(root, request['receipt_ref'], must_exist=True)
            result = json.loads(receipt.read_text(encoding='utf-8'))
            if not isinstance(result, dict):
                raise ValueError('delivery receipt must be a JSON object')
        else:
            raise ValueError('unsupported email_v1 action')
        code = 0
    except Exception as exc:
        result, code = notification_error_payload(exc), 2
    print(json.dumps(result, ensure_ascii=False))
    return code


if __name__ == '__main__':
    raise SystemExit(main())
