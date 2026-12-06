"""The operator-owned configuration; stdlib only so installation can use it."""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import tempfile
import tomllib

SCHEMA = 1
SECTIONS = {'schema_version', 'paths', 'service', 'models', 'execution',
            'plugins', 'web', 'remote_host', 'phone', 'runtime'}


def _thinking_levels(value, *, encode):
    """TOML false represents Pi's null (unsupported) thinking level."""
    if isinstance(value, list):
        return [_thinking_levels(item, encode=encode) for item in value]
    if not isinstance(value, dict):
        return value
    result = {}
    for key, item in value.items():
        if key == 'thinkingLevelMap' and isinstance(item, dict):
            result[key] = {level: (False if mapped is None else mapped) if encode
                           else (None if mapped is False else mapped)
                           for level, mapped in item.items()}
        else:
            result[key] = _thinking_levels(item, encode=encode)
    return result


def atomic_write(path: Path, content: str | bytes):
    if path.is_symlink():
        raise ValueError(f'configuration cannot be a symbolic link: {path}')
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor, name = tempfile.mkstemp(prefix='.' + path.name + '.', dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, 'wb') as stream:
            stream.write(content.encode() if isinstance(content, str) else content)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _toml_string(text):
    out = ['"']
    for ch in text:
        code = ord(ch)
        if 0xD800 <= code <= 0xDFFF:
            raise ValueError('configuration strings cannot contain UTF-16 surrogates')
        if ch == '\\': out.append('\\\\')
        elif ch == '"': out.append('\\"')
        elif ch == '\b': out.append('\\b')
        elif ch == '\t': out.append('\\t')
        elif ch == '\n': out.append('\\n')
        elif ch == '\f': out.append('\\f')
        elif ch == '\r': out.append('\\r')
        elif code < 0x20 or code == 0x7F: out.append(f'\\u{code:04x}')
        else: out.append(ch)
    out.append('"')
    return ''.join(out)


def toml_text(document):
    """Encode JSON-shaped configuration, including inline tables in arrays."""
    def value(item):
        if isinstance(item, str): return _toml_string(item)
        if isinstance(item, bool): return str(item).lower()
        if isinstance(item, (int, float)): return repr(item)
        if isinstance(item, list): return '[' + ', '.join(value(v) for v in item) + ']'
        if isinstance(item, dict):
            return '{' + ', '.join(_toml_string(k) + ' = ' + value(v) for k, v in item.items() if v is not None) + '}'
        raise ValueError('configuration values must be strings, numbers, booleans, arrays or tables')
    lines = []
    def table(keys, obj):
        if keys: lines.append('[' + '.'.join(_toml_string(k) for k in keys) + ']')
        for key, item in obj.items():
            if item is not None and not isinstance(item, dict): lines.append(_toml_string(key) + ' = ' + value(item))
        for key, item in obj.items():
            if isinstance(item, dict):
                lines.append('')
                table([*keys, key], item)
    table([], document)
    return '\n'.join(lines) + '\n'


class Configuration:
    def __init__(self, path):
        self.path = Path(path).expanduser().absolute()
        if self.path.is_symlink(): raise ValueError('configuration must be a regular file')

    @property
    def credentials_path(self): return self.path.parent / 'credentials.json'

    def read(self, *, required=True):
        if not self.path.exists():
            if required: raise ValueError(f'configuration is missing: {self.path}')
            return {'schema_version': SCHEMA}
        try:
            value = tomllib.loads(self.path.read_text())
        except tomllib.TOMLDecodeError as exc:
            raise ValueError(f'invalid configuration: {self.path}') from exc
        if value.get('schema_version') != SCHEMA:
            raise ValueError(f"unsupported configuration schema_version: {value.get('schema_version')!r} (expected {SCHEMA})")
        unknown_sections = sorted(set(value) - SECTIONS)
        if unknown_sections:
            raise ValueError(f"unsupported configuration section(s): {', '.join(unknown_sections)}")
        for key in set(value) - {'schema_version'}:
            if not isinstance(value[key], dict): raise ValueError(f'{key} must be a table')
        path_keys = set(value.get('paths', {}))
        unknown_paths = sorted(path_keys - {'software_root', 'state_root', 'workspace_root'})
        if unknown_paths:
            raise ValueError(f"unsupported paths setting(s): {', '.join(unknown_paths)}")
        for name, path in value.get('paths', {}).items():
            if not isinstance(path, str) or not Path(path).expanduser().is_absolute():
                raise ValueError(f'paths.{name} must be absolute')
        validate_settings(value)
        if _contains_plaintext_secret(value) and self.path.stat().st_mode & 0o077:
            raise ValueError(f'config.toml contains plaintext secret(s) and must have mode 0600: {self.path}')
        if 'models' in value:
            value['models'] = _thinking_levels(value['models'], encode=False)
        return value

    def write(self, value):
        unknown = set(value) - SECTIONS
        if unknown:
            raise ValueError(f'unsupported configuration section(s): {sorted(unknown)}')
        validate_settings(value)
        if 'models' in value:
            value = {**value, 'models': _thinking_levels(value['models'], encode=True)}
        atomic_write(self.path, toml_text(value))

    def update(self, **sections):
        document = self.read(required=False)
        document.update(sections)
        self.write(document)

    def credentials(self):
        path = self.credentials_path
        if not path.exists(): return {'models': {}, 'secrets': {}}
        if path.is_symlink() or path.stat().st_mode & 0o077:
            raise ValueError('credentials.json must be a private regular file (0600)')
        value = json.loads(path.read_text())
        if not isinstance(value, dict) or set(value) - {'models', 'secrets'}:
            raise ValueError('invalid credentials.json structure')
        if 'models' not in value or any(not isinstance(v, dict) for v in value.values()):
            raise ValueError('credentials sections must be objects')
        return value

    def resolve_credentials(self, value):
        """Resolve explicit credential references only in generated runtime files."""
        secrets = self.credentials().get('secrets', {})
        def resolve(item):
            if isinstance(item, dict): return {key: resolve(v) for key, v in item.items()}
            if isinstance(item, list): return [resolve(v) for v in item]
            if isinstance(item, str) and item.startswith('credential:'):
                key = item.removeprefix('credential:')
                if key not in secrets or not isinstance(secrets[key], str):
                    raise ValueError(f'missing credential reference: {key}')
                return secrets[key]
            return item
        return resolve(copy.deepcopy(value))


_SECRET_KEY_EXACT = frozenset({
    'apikey', 'api_key', 'password', 'passwd', 'secret', 'token',
    'private_key', 'authorization', 'client_secret', 'access_token', 'refresh_token',
})
_SECRET_KEY_SUFFIXES = (
    '_api_key', '_apikey', '_secret', '_token', '_password', '_passwd',
    '_private_key', '_credential',
)
_SAFE_SECRET_REF_SUFFIXES = (
    '_env', '_file', '_path', '_dir', '_mode', '_header', '_name', 'tokens',
)


def _is_secret_key(key: str) -> bool:
    lower = key.lower()
    if lower.endswith(_SAFE_SECRET_REF_SUFFIXES):
        return False
    return lower in _SECRET_KEY_EXACT or lower.endswith(_SECRET_KEY_SUFFIXES)


def _contains_plaintext_secret(value) -> bool:
    if isinstance(value, dict):
        for key, item in value.items():
            if isinstance(key, str) and _is_secret_key(key) and isinstance(item, str) and item.strip() and not item.startswith('credential:'):
                return True
            if _contains_plaintext_secret(item):
                return True
    elif isinstance(value, list):
        return any(_contains_plaintext_secret(item) for item in value)
    return False


def validate_settings(document):
    """Reject malformed operator settings before any installation mutation."""
    fields = {
        'service': {'scope', 'user', 'runtime_dir', 'schema_version', 'pass_environment'},
        'web': {'enabled', 'host', 'port', 'allow_remote', 'base_path'},
        'runtime': {'env_root', 'conda_root', 'http_proxy'},
        'phone': {'access', 'relay_url'},
    }
    for section, allowed in fields.items():
        unknown = sorted(set(document.get(section, {})) - allowed)
        if unknown:
            raise ValueError(f"unsupported {section} setting(s): {', '.join(unknown)}")
    if document.get('service', {}).get('scope', 'user') not in {'none', 'user', 'system'}:
        raise ValueError('service.scope must be none, user or system')
    pass_env = document.get('service', {}).get('pass_environment')
    if pass_env is not None and (not isinstance(pass_env, list) or any(not isinstance(item, str) or not item.strip() for item in pass_env)):
        raise ValueError('service.pass_environment must be an array of environment variable names')
    http_proxy = document.get('runtime', {}).get('http_proxy')
    if http_proxy is not None and not isinstance(http_proxy, str):
        raise ValueError('runtime.http_proxy must be a string')
    for section, keys in {'web': ('enabled', 'allow_remote')}.items():
        for key in keys:
            if key in document.get(section, {}) and type(document[section][key]) is not bool:
                raise ValueError(f'{section}.{key} must be a boolean')
    packs_table = document.get('plugins')
    if packs_table is not None:
        if not isinstance(packs_table, dict):
            raise ValueError('plugins must be a table')
        for pack_id, pack_cfg in packs_table.items():
            if not isinstance(pack_id, str) or not pack_id.strip() or not isinstance(pack_cfg, dict):
                raise ValueError(f'plugins.{pack_id} must be a table')
