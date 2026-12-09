"""Versioned JSON command protocol for optional, session-pinned plugin services."""
from __future__ import annotations
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import selectors
import time
import tomllib

from research_agent.foundation.path_safety import path_has_symlink
from research_agent.foundation.plugin_snapshot import _CONFIG_ENV_VAR_PATTERN, _is_restricted_config_env
from research_agent.foundation.plugins import _is_restricted_pass_env

__all__ = ("PluginCommandError", "resolve_command", "invoke_plugin_command")

_MAX_RESULT_BYTES = 1024 * 1024
_SAFE_BASE_ENV = frozenset({
    'PATH', 'HOME', 'USER', 'LOGNAME', 'LANG', 'TMPDIR', 'TEMP', 'TMP',
    'SSL_CERT_FILE', 'SSL_CERT_DIR', 'REQUESTS_CA_BUNDLE',
    'CORAGENT_INSTALL_ROOT', 'CORAGENT_PACKAGE_ROOT', 'CORAGENT_PLUGIN_DIRS',
    'CORAGENT_PLUGIN_CONFIG_ROOT', 'CORAGENT_SESSION_PLUGIN_LOCK',
})


class PluginCommandError(ValueError):
    def __init__(self, payload):
        self.payload = payload
        super().__init__(payload.get("error", {}).get("message", "Plugin command failed"))


def resolve_command(plugin_id, command):
    """Resolve declared commands only; session locks take precedence over live selection."""
    from research_agent.foundation.plugins import discover_plugins
    plugin = next((p for p in discover_plugins(strict=False) if p['id'] == plugin_id), None)
    if plugin is None or command not in plugin['commands']:
        raise ValueError(f"Plugin command unavailable: {plugin_id}/{command}; install and enable its compatible plugin")
    return plugin, plugin['commands'][command]


def _command_environment(plugin, declaration, plugin_id):
    env = {'PYTHONDONTWRITEBYTECODE': '1', 'PYTHONNOUSERSITE': '1'}
    plugin_config_override = f"CORAGENT_PLUGIN_{re.sub(r'[^A-Za-z0-9]+', '_', plugin_id).upper()}_CONFIG"
    for key, value in os.environ.items():
        if key in _SAFE_BASE_ENV or key.startswith('LC_') or key == plugin_config_override:
            env[key] = value
    config_root = env.get('CORAGENT_PLUGIN_CONFIG_ROOT')
    if not config_root and env.get('CORAGENT_INSTALL_ROOT'):
        config_root = str(Path(env['CORAGENT_INSTALL_ROOT']) / 'generated/plugins')
    config_dir = str(Path(config_root) / plugin_id) if config_root else None
    if config_dir:
        env['CORAGENT_PLUGIN_CONFIG_DIR'] = config_dir
    for name in declaration.get('pass_environment', []):
        if _is_restricted_pass_env(name):
            raise ValueError(f"Plugin command cannot request restricted environment variable: {name}")
        if name in os.environ:
            env[name] = os.environ[name]
    for reference in declaration.get('config_environment', []):
        section, field = reference.split('.')
        section_info = plugin.get('config_sections', {}).get(section)
        if not section_info:
            continue
        candidates = []
        override = env.get(plugin_config_override, '').strip()
        if override:
            candidates.append(Path(override))
        if config_dir:
            candidates.append(Path(config_dir) / section_info['generated_filename'])
        for path in candidates:
            if not path.exists() and not path.is_symlink():
                continue
            if path_has_symlink(path) or not path.is_file() or path.stat().st_mode & 0o077:
                raise ValueError('plugin configuration must be a private regular file')
            variable = tomllib.loads(path.read_text(encoding='utf-8')).get(field)
            if variable is not None:
                if (not isinstance(variable, str)
                        or not _CONFIG_ENV_VAR_PATTERN.fullmatch(variable)
                        or _is_restricted_config_env(variable)):
                    raise ValueError('invalid configured credential environment variable')
                if variable in os.environ:
                    env[variable] = os.environ[variable]
            break
    return env


def _kill_group(pid):
    try:
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def invoke_plugin_command(plugin_id, command, request, *, workspace):
    """Invoke a declared v1 JSON command once. Never automatically retry side effects.

    The command accepts one JSON stdin request and emits one JSON stdout response.
    Its version is part of the declared command name (for example service_v1).
    """
    plugin, declaration = resolve_command(plugin_id, command)
    argv = [sys.executable if arg == '{python}' else str(plugin['root'] / arg[9:])
            if arg.startswith('{plugin}/') else arg for arg in declaration['command']]
    env = _command_environment(plugin, declaration, plugin_id)
    timeout = declaration.get('timeout_seconds', 180)
    payload_bytes = json.dumps(request).encode('utf-8')
    deadline = time.monotonic() + timeout
    child = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                             cwd=workspace, env=env, start_new_session=True)
    chunks = []
    total = 0
    remaining_input = memoryview(payload_bytes)
    selector = selectors.DefaultSelector()
    try:
        for pipe, event in ((child.stdin, selectors.EVENT_WRITE), (child.stdout, selectors.EVENT_READ)):
            os.set_blocking(pipe.fileno(), False)
            selector.register(pipe, event)
        while selector.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(argv, timeout)
            for key, event in selector.select(remaining):
                pipe = key.fileobj
                if event & selectors.EVENT_WRITE:
                    try:
                        written = os.write(pipe.fileno(), remaining_input)
                        remaining_input = remaining_input[written:]
                    except BlockingIOError:
                        continue
                    except BrokenPipeError:
                        remaining_input = memoryview(b'')
                    if not remaining_input:
                        selector.unregister(pipe)
                        pipe.close()
                else:
                    try:
                        chunk = os.read(pipe.fileno(), 65536)
                    except BlockingIOError:
                        continue
                    if not chunk:
                        selector.unregister(pipe)
                        pipe.close()
                        continue
                    total += len(chunk)
                    if total > _MAX_RESULT_BYTES:
                        raise PluginCommandError({'ok': False, 'state': 'unknown', 'retry_disposition': 'reconcile_only',
                            'error': {'code': 'PLUGIN_COMMAND_RESULT_LIMIT', 'class': 'ValueError',
                                      'message': 'Plugin command response too large; reconcile before retrying'}})
                    chunks.append(chunk)
        child.wait(timeout=max(0, deadline - time.monotonic()))
    except (subprocess.TimeoutExpired, OSError) as exc:
        raise PluginCommandError({'ok': False, 'state': 'unknown', 'retry_disposition': 'reconcile_only',
            'error': {'code': 'PLUGIN_COMMAND_OUTCOME_UNKNOWN', 'class': type(exc).__name__,
                      'message': 'Plugin command interrupted; reconcile before retrying'}}) from exc
    finally:
        selector.close()
        if child.poll() is None:
            _kill_group(child.pid)
            child.wait()
        child.stdin.close()
        child.stdout.close()
    raw = b''.join(chunks)
    try:
        result = json.loads(raw)
        if not isinstance(result, dict):
            raise ValueError('object required')
    except (ValueError, UnicodeError) as exc:
        raise PluginCommandError({'ok': False, 'state': 'unknown', 'retry_disposition': 'reconcile_only',
            'error': {'code': 'PLUGIN_COMMAND_INVALID_RESPONSE', 'class': type(exc).__name__,
                      'message': 'Invalid plugin command result; reconcile before retrying'}}) from exc
    if child.returncode or result.get('ok') is False:
        raise PluginCommandError(result)
    return result
