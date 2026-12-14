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

from research_agent.foundation.plugins import expand_plugin_command, resolve_plugin_env_additions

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
    env.update(resolve_plugin_env_additions(plugin, declaration, plugin_id, config_dir=config_dir))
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
    argv = expand_plugin_command(declaration['command'], plugin['root'], python_executable=sys.executable)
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
