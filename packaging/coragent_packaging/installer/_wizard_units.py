"""Systemd unit rendering and parsing helpers for the CoRAgent installer."""

from __future__ import annotations

import argparse
import json
import os
import pwd
from pathlib import Path

from research_agent.bootstrap.layout import paths as app_paths
from research_agent.integrations.email_config import parse_notification_config


def app_server_unit(args: argparse.Namespace) -> str:
    root = Path(args.install_root)
    workspace_root = Path(args.workspace_root)
    search_path = os.environ.get("PATH", os.defpath)
    if any(ord(char) < 32 for char in search_path):
        raise ValueError("service PATH cannot contain control characters")
    service_user = getattr(args, "service_user", None) or pwd.getpwuid(os.getuid()).pw_name
    service_home = Path(pwd.getpwnam(service_user).pw_dir)
    service_uid = pwd.getpwnam(service_user).pw_uid
    runtime_dir = (
        f"/run/user/{service_uid}"
        if args.service_scope == "system"
        else (os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{service_uid}")
    )
    if not Path(runtime_dir).is_absolute():
        raise ValueError("service XDG_RUNTIME_DIR must be an absolute path")
    extra_env_lines: list[str] = []
    config_doc = app_paths(root).configuration.read(required=False)
    pass_vars = config_doc.get("service", {}).get("pass_environment") or []
    if pass_vars:
        extra_env_lines.append("PassEnvironment=" + " ".join(_systemd_value(name) for name in pass_vars))
    http_proxy = (config_doc.get("runtime", {}).get("http_proxy") or "").strip()
    if http_proxy:
        extra_env_lines.append(f"Environment={_systemd_quote('HTTP_PROXY=' + http_proxy)}")
        extra_env_lines.append(f"Environment={_systemd_quote('HTTPS_PROXY=' + http_proxy)}")
    extra_env_block = "\n".join(extra_env_lines)
    socket_runtime_dir = Path("/run/coragent") if args.service_scope == "system" else Path(runtime_dir) / "coragent"
    private_tmp_line = "" if str(socket_runtime_dir.resolve()).startswith("/tmp") else "PrivateTmp=yes"
    # Host is an internal service entrypoint. Ordinary users manage this unit
    # through systemctl and never need to invoke the Host process directly.
    command = _systemd_quote(root / "current/agent/libexec/coragent-host")
    wanted_by = "multi-user.target" if args.service_scope == "system" else "default.target"
    return f"""[Unit]
Description=CoRAgent Agent Server (Host API and Pi SDK Harness)
After=network-online.target

[Service]
Type=simple
WorkingDirectory={_systemd_value(root)}
ExecStart={command}
Environment={_systemd_quote('PATH=' + search_path)}
Environment={_systemd_quote('HOME=' + str(service_home))}
Environment={_systemd_quote('XDG_RUNTIME_DIR=' + runtime_dir)}
Environment={_systemd_quote('PI_CODING_AGENT_DIR=' + str(app_paths(root).pi_config))}
Environment=CORAGENT_SYSTEMD_HOST=1
Environment={_systemd_quote("CORAGENT_INSTALL_ROOT=" + str(root))}
Environment={_systemd_quote("CORAGENT_CONFIG=" + str(app_paths(root).config_file))}
Environment={_systemd_quote('CORAGENT_WORKSPACE_ROOT=' + str(workspace_root))}
Environment={_systemd_quote('CORAGENT_APP_SERVER_RUNTIME_DIR=' + str(socket_runtime_dir))}
{f'User={_systemd_value(service_user)}' if args.service_scope == 'system' else ''}
{f'Group={_systemd_value(args.service_group)}' if getattr(args, 'service_group', None) and args.service_scope == 'system' else ''}
{_notification_environment_directive(args)}
{extra_env_block}
RuntimeDirectory=coragent
RuntimeDirectoryMode=0700
Restart=on-failure
RestartSec=3s
UMask=0077
NoNewPrivileges=yes
{private_tmp_line}
ProtectSystem=strict
ProtectHome=read-only
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6
ReadWritePaths={_systemd_quote(app_paths(root).cache)}
ReadWritePaths={_systemd_quote(app_paths(root).state)}
ReadWritePaths={_systemd_quote(app_paths(root).generated)}
ReadWritePaths={_systemd_quote(app_paths(root).jobs)}
ReadWritePaths={_systemd_quote(app_paths(root).log)}
ReadWritePaths={_systemd_quote(socket_runtime_dir)}
ReadWritePaths={_systemd_quote(app_paths(root).pi_config)}
ReadWritePaths={_systemd_quote(app_paths(root).config)}
ReadWritePaths={_systemd_quote(workspace_root)}

[Install]
WantedBy={wanted_by}
"""


def web_unit(args: argparse.Namespace) -> str:
    root = Path(args.install_root)
    workspace_root = Path(args.workspace_root)
    working_directory = _systemd_value(root)
    wanted_by = "multi-user.target" if args.service_scope == "system" else "default.target"
    command_values: list[object] = [
        root / "coragent-web",
        "--provider",
        root / "current/agent/apps/cli/research_web_bridge.py",
        "serve",
        "--state-dir",
        app_paths(root).state / "web",
        "--auth-token-file",
        Path(args.web_auth_token_file).expanduser() if args.web_auth_token_file else app_paths(root).generated / "web/auth.token",
        "--host",
        args.web_host,
    ]
    if args.allow_remote:
        command_values.append("--allow-remote")
    command_values.extend(("--port", str(args.web_port), "--workspace-root", workspace_root))
    command = " ".join(_systemd_quote(value) for value in command_values)
    return f"""[Unit]
Description=CoRAgent Web read-only server
After=network-online.target

[Service]
Type=simple
WorkingDirectory={working_directory}
Environment={_systemd_quote("CORAGENT_INSTALL_ROOT=" + str(root))}
Environment={_systemd_quote("CORAGENT_CONFIG=" + str(app_paths(root).config_file))}
ExecStart={command}
{f'User={_systemd_value(args.service_user)}' if args.service_scope == 'system' else ''}
{f'Group={_systemd_value(args.service_group)}' if getattr(args, 'service_group', None) and args.service_scope == 'system' else ''}
{f'Environment={_systemd_quote("HOME=" + str(pwd.getpwnam(args.service_user).pw_dir))}' if args.service_scope == 'system' else ''}
Restart=on-failure
RestartSec=3s
UMask=0077
NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=strict
ProtectHome=read-only
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6
ReadWritePaths={_systemd_quote(app_paths(root).state / 'web')}
ReadWritePaths={_systemd_quote(app_paths(root).generated / 'web')}
ReadOnlyPaths={_systemd_quote(workspace_root)}
ReadWritePaths={_systemd_quote(workspace_root / '.coragent-catalog')}

[Install]
WantedBy={wanted_by}
"""


def _notification_environment_directive(args: argparse.Namespace) -> str:
    layout = app_paths(args.install_root)
    document = layout.configuration.read(required=False)
    if "notifications" not in document:
        return ""
    email = parse_notification_config({"notifications": document["notifications"]}, base_dir=layout.config)
    return f"PassEnvironment={email['password_env']}" if "password_env" in email else ""


def _systemd_quote(value: object) -> str:
    escaped = _systemd_value(value).replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _systemd_value(value: object) -> str:
    text = str(value)
    if any(ord(character) < 32 or ord(character) == 127 for character in text):
        raise ValueError("systemd values cannot contain control characters")
    return text.replace("%", "%%")


def _selected_service_names(args: argparse.Namespace) -> list[str]:
    names = ["coragent.service"]
    if args.with_web:
        names.append("coragent-web.service")
    return names


def _service_working_directory(content: str) -> str | None:
    for line in content.splitlines():
        key, separator, raw_value = line.partition("=")
        if separator and key.strip() == "WorkingDirectory":
            value = raw_value.strip()
            if value.startswith('"'):
                try:
                    decoded = json.loads(value)
                except json.JSONDecodeError:
                    return None
                return decoded if isinstance(decoded, str) else None
            return value
    return None
