from pathlib import Path
from types import SimpleNamespace

import json
import pytest

from research_agent.bootstrap import agent_cli, launcher


def test_agent_help_does_not_resolve_an_installation(monkeypatch, capsys):
    monkeypatch.setattr(launcher, "resolve_installation", lambda *_: pytest.fail("Help must be offline"))
    with pytest.raises(SystemExit) as result:
        launcher.main(["agent", "--help"], package_root=Path("/package"), install_root="/installation")
    assert result.value.code == 0
    assert "submit" in capsys.readouterr().out


@pytest.mark.parametrize("args", [
    ["submit", "--workspace", "work", "--request-id", "key"],
    ["reply", "--workspace", "work", "--request-id", "key", "--text", "hi"],
    ["cancel", "--workspace", "work", "--request-id", "key", "--task-id", "task", "--message-id", "cancel", "--expected-revision", "1"],
    ["status", "--workspace", "work", "--request-id", "key", "--text", "bad"],
    ["submit", "--workspace", "../escape", "--request-id", "key", "--text", "hi"],
    ["submit", "--workspace", "work", "--request-id", "key", "--text", "   "],
    ["status", "--workspace", "work", "--request-id", "key", "--timeout-ms", "0"],
    ["status", "--workspace", "work", "--request-id", "key", "--limit", "101"],
    ["status", "--workspace", "work", "--request-id", "key", "--remote-host", "-oProxyCommand=evil", "--remote-host-socket", "/r.sock", "--remote-proxy-path", "/p.mjs"],
])
def test_invalid_invocations_emit_json_without_starting_services(args, monkeypatch, capsys):
    monkeypatch.setattr(launcher, "resolve_installation", lambda *_: pytest.fail("Invalid arguments must be rejected first"))
    assert agent_cli.main(args, package_root=Path("/package"), install_root="/installation") == 2
    result = json.loads(capsys.readouterr().out)
    assert result["schema_version"] == "coragent-delegation/1"
    assert result["ok"] is False
    assert result["error"]["code"] == "invalid_request"


def test_local_command_preserves_text_and_pins_release(monkeypatch):
    monkeypatch.setattr(launcher, "_node_binary", lambda: "/node")
    args = agent_cli.parse_arguments(["submit", "--workspace", "work", "--request-id", "key", "--text", "- hello\n$(literal)"])
    installation = SimpleNamespace(package_root=Path("/install/releases/release-a/agent"))
    command = agent_cli.build_agent_command(installation, agent_cli.connection_request(args), args, socket_path=Path("/host.sock"))
    assert command[command.index("--text") + 1] == "- hello\n$(literal)"
    assert command[command.index("--expected-release-id") + 1] == "release-a"
    assert command[command.index("--socket-path") + 1] == "/host.sock"
    assert "--session-id" not in command


def test_remote_command_keeps_direct_ssh_transport(monkeypatch):
    monkeypatch.setattr(launcher, "_node_binary", lambda: "/node")
    args = agent_cli.parse_arguments(["status", "--workspace", "work", "--request-id", "key", "--remote-host", "compute",
                                      "--remote-host-socket", "/remote.sock", "--remote-proxy-path", "/proxy.mjs",
                                      "--ssh-option", "-i", "--ssh-option", "/path/key"])
    command = agent_cli.build_agent_command(SimpleNamespace(package_root=Path("/package")), agent_cli.connection_request(args), args)
    assert "--socket-path" not in command
    assert command[command.index("--remote-host") + 1] == "compute"
    ssh_opts = [command[i + 1] for i, tok in enumerate(command) if tok == "--ssh-option"]
    assert ssh_opts == ["-i", "/path/key"]


def test_result_cursor_and_long_rpc_wait_are_forwarded(monkeypatch):
    monkeypatch.setattr(launcher, "_node_binary", lambda: "/node")
    args = agent_cli.parse_arguments(["result", "--workspace", "work", "--request-id", "key",
                                      "--cursor", "opaque-page", "--timeout-ms", "900000"])
    command = agent_cli.build_agent_command(SimpleNamespace(package_root=Path("/package")),
        agent_cli.connection_request(args), args, socket_path=Path("/host.sock"))
    assert command[command.index("--cursor") + 1] == "opaque-page"
    assert command[command.index("--timeout-ms") + 1] == "900000"


def test_fleet_list_is_read_only_and_forwards_repeatable_filters(monkeypatch):
    monkeypatch.setattr(launcher, "_node_binary", lambda: "/node")
    args = agent_cli.parse_arguments(["list", "--workspace", "work-a", "--workspace", "work-b",
                                      "--states", "waiting", "--include-usage"])
    command = agent_cli.build_agent_command(SimpleNamespace(package_root=Path("/package")),
        agent_cli.connection_request(args), args, socket_path=Path("/host.sock"))
    assert command.count("--workspace") == 2
    assert command[command.index("--states") + 1] == "waiting"
    assert "--include-usage" in command
    assert "--request-id" not in command


def test_fleet_list_rejects_invalid_states_and_valued_include_usage():
    with pytest.raises(launcher.CoRAgentHostError) as err:
        agent_cli.parse_arguments(["list", "--states", "bogus"])
    assert err.value.code == "invalid_request"
    with pytest.raises(launcher.CoRAgentHostError) as err:
        agent_cli.parse_arguments(["list", "--include-usage=true"])
    assert err.value.code == "invalid_request"
    with pytest.raises(launcher.CoRAgentHostError) as err:
        agent_cli.parse_arguments(["list", "--include-usage", "--include-usage"])
    assert err.value.code == "invalid_request"


def test_session_and_list_help_are_discoverable_offline(monkeypatch, capsys):
    monkeypatch.setattr(launcher, "resolve_installation", lambda *_: pytest.fail("Help must be offline"))
    assert launcher.main(["--help"], package_root="/unused", install_root="/unused") == 0
    usage = capsys.readouterr().out
    assert "coragent agent <submit|status|reply|result|cancel|list>" in usage
    assert "coragent session <status|send|receipt|interrupt>" in usage
    with pytest.raises(SystemExit) as result:
        launcher.main(["session", "send", "--help"], package_root="/unused", install_root="/unused")
    assert result.value.code == 0
    help_text = capsys.readouterr().out
    assert "--message-id" in help_text and "--stdin" in help_text


@pytest.mark.parametrize("operation, session_id, flags", [
    ("status", "s", ["--request-id", "delegation"]),
    ("status", "../other", []),
    ("send", "s", ["--text", "missing message key"]),
    ("send", "s", ["--message-id", "m", "--stdin", "--text", "both"]),
    ("interrupt", "s", ["--request-id", "r"]),
])
def test_session_invalid_arguments_are_json_before_startup(operation, session_id, flags, monkeypatch, capsys):
    monkeypatch.setattr(launcher, "resolve_installation", lambda *_: pytest.fail("invalid command started Host"))
    code = launcher.main(["session", operation, "--workspace", "w", "--session-id", session_id, *flags],
                         package_root="/unused", install_root="/unused")
    assert code == 2
    result = json.loads(capsys.readouterr().out)
    assert result["schema_version"] == "coragent-session-cli/1"
    assert result["error"]["code"] == "invalid_request"
