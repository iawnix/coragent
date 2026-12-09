"""The command deadline includes pipe pressure in both directions."""
import sys
import time
from pathlib import Path

import pytest
from research_agent.public import plugins


@pytest.mark.parametrize('mode', ['ignore_input', 'fill_output'])
def test_deadline_covers_stdin_and_reaps_child(tmp_path, monkeypatch, mode):
    script = tmp_path / 'command.py'
    script.write_text('import os,time\n'
                      + ('os.write(1, b"x" * 100000)\n' if mode == 'fill_output' else '')
                      + 'time.sleep(60)\n')
    monkeypatch.setattr(plugins, 'resolve_command', lambda *_: (
        {'root': tmp_path}, {'command': [sys.executable, str(script)], 'timeout_seconds': 0.3}))
    monkeypatch.setattr(plugins, '_command_environment', lambda *_: {})
    children = []
    popen = plugins.subprocess.Popen
    def launch(*args, **kwargs):
        child = popen(*args, **kwargs); children.append(child); return child
    monkeypatch.setattr(plugins.subprocess, 'Popen', launch)
    started = time.monotonic()
    with pytest.raises(plugins.PluginCommandError) as caught:
        plugins.invoke_plugin_command('fixture', 'fixture_v1', {'text': 'x' * 2_000_000}, workspace=tmp_path)
    assert time.monotonic() - started < 5
    assert caught.value.payload['retry_disposition'] == 'reconcile_only'
    assert children[0].poll() is not None
