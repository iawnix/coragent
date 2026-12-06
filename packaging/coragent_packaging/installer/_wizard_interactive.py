"""Interactive menus, prompts, plan display, dry-run output, and installation summaries."""

from __future__ import annotations

import argparse
import getpass
import json
import os
import shlex
import sys
from pathlib import Path

from research_agent.bootstrap.layout import paths as app_paths

from coragent_packaging.installer import _job_install
from coragent_packaging.installer._installation_metadata import read_workspace_root
from coragent_packaging.installer._terminal_ui import (
    ask_secret,
    ask_text as ask,
    ask_yes_no,
    field,
    note,
    section,
)
from coragent_packaging.installer._wizard_config import (
    DEFAULT_SERVICE_SCOPE,
    WEB_TOKEN_PATTERN,
    _discover_relay,
    _discover_relay_url,
    _existing_link_configuration,
    _link_host_enrolled_for_url,
    _load_existing_remote_host_defaults,
    _validate_job_config,
)
from coragent_packaging.installer._wizard_logging import (
    _install_log_path,
    detect_conda_root,
)
from coragent_packaging.installer.link_relay_discovery import discover_link_relay


def interactive_options(
    args: argparse.Namespace,
    *,
    ask_fn=ask,
    ask_yes_no_fn=ask_yes_no,
    note_fn=note,
) -> argparse.Namespace:
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise RuntimeError("interactive installation requires a TTY; use --non-interactive")

    section("Source and destination")
    args.install_root = args.install_root or ask_fn("Installation directory", str(Path.home() / "soft/coragent"))
    args.workspace_root = args.workspace_root or ask_fn(
        "Workspace root",
        str(read_workspace_root(Path(args.install_root).expanduser())),
    )
    field("Repository", args.coragent_repo)
    field("Requested revision", args.coragent_ref)
    if args.coragent_commit:
        field("Resolved commit", args.coragent_commit)

    section("Core")
    field("CoRAgent terminal client", "required", tone="success")
    field("Control runtime", "required", tone="success")
    field("Scientific execution", "prepare selected environments and verify Jobs", tone="muted")
    field("Pi App Server runtime", "required", tone="success")

    section("Optional components")
    if args.with_web is None:
        args.with_web = ask_yes_no_fn("Install CoRAgent Web", True)
    if args.with_web:
        args.web_port = _ask_int(
            "CoRAgent Web port",
            args.web_port or 8766,
            minimum=1,
            maximum=65535,
            ask_fn=ask_fn,
            note_fn=note_fn,
        )
        args.web_host = ask_fn("CoRAgent Web listen address", args.web_host or "127.0.0.1")
        if args.web_host not in {"127.0.0.1", "::1", "localhost"}:
            args.allow_remote = ask_yes_no_fn("Allow remote CoRAgent Web clients", False)
        if args.web_auth_token is None and ask_yes_no_fn("Use a custom CoRAgent Web access token", False):
            args.web_auth_token = _ask_web_auth_token(note_fn=note_fn)
    section("Job platforms")
    args.job_config = (
        ask_fn(
            "Job platform TOML path (blank preserves existing configuration)",
            args.job_config or "",
        ).strip()
        or None
    )
    section("Phone connection")
    existing_link = _existing_link_configuration(Path(args.install_root))
    if args.phone_access is None:
        args.phone_access = (
            "link"
            if ask_yes_no_fn("Enable CoRHub through CoRAgent Link Relay", existing_link is not None)
            else "disabled"
        )
    if args.phone_access == "link":
        args.link_url = ask_fn(
            "CoRAgent Link Relay URL",
            args.link_url or (existing_link[0] if existing_link else ""),
        ).strip()
        token_exists = (app_paths(Path(args.install_root)).state / "host/host.token").is_file()
        enrolled_for_url = token_exists and existing_link is not None and args.link_url.rstrip("/") == existing_link[0]
        if not enrolled_for_url and args.link_enrollment_code is None:
            # The package/runtime installation can take longer than the
            # Relay's short-lived enrollment window. Ask for the code only
            # after that work completes, immediately before redemption.
            args._defer_link_enrollment = True
    section("Runtime and services")
    args.conda_root = args.conda_root or ask_fn("Conda root (blank for auto-detect)", detect_conda_root())
    if args.service_scope is None:
        args.service_scope = DEFAULT_SERVICE_SCOPE
    if args.service_scope == "system" and not args.service_user:
        args.service_user = os.environ.get("SUDO_USER") or ask_fn("Service user", "")
    if args.service_scope != "none":
        args.enable_services = True
        args.start_services = True
    return args


def _load_existing_menu_defaults(
    args: argparse.Namespace,
    *,
    discover_fn=discover_link_relay,
) -> None:
    """Load persisted values so reopening the installer is an edit operation."""

    root = Path(args.install_root).expanduser()
    if args.workspace_root is None:
        args.workspace_root = str(read_workspace_root(root))
    if args.with_web is None:
        args.with_web = (root / "coragent-web").exists() or not (app_paths(root).install_state).is_file()
    if args.web_port is None:
        args.web_port = 8766
    if args.phone_access is None:
        args.phone_access = (
            "link" if _existing_link_configuration(root) or _discover_relay(args, discover_fn=discover_fn) else "disabled"
        )
    if args.link_url is None:
        existing_link = _existing_link_configuration(root)
        args.link_url = existing_link[0] if existing_link else _discover_relay_url(args, discover_fn=discover_fn)
    service_config = app_paths(root).marker
    if args.service_scope is None:
        try:
            document = json.loads(service_config.read_text(encoding="utf-8"))
            scope = document.get("service", {}).get("scope") if isinstance(document, dict) else None
            # An older installation may have recorded ``none``.  Since the
            # terminal is Host-mediated now, migrate that state to the
            # default user service on the next normal installer run.
            args.service_scope = scope if scope in {"user", "system"} else None
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            args.service_scope = None
    if args.service_scope is None:
        # A normal installation must have a Host service.  Keep an explicitly
        # selected ``none`` scope available for package fixtures and staging,
        # but never choose it implicitly for a user installation.
        args.service_scope = DEFAULT_SERVICE_SCOPE
    if args.service_scope == "system" and not args.service_user:
        unit = Path("/etc/systemd/system/coragent.service")
        try:
            for line in unit.read_text(encoding="utf-8").splitlines():
                if line.startswith("User=") and line.removeprefix("User=").strip():
                    args.service_user = line.removeprefix("User=").strip()
                    break
        except OSError:
            pass
    if args.service_scope != "none":
        # coragent is a client of the installation Host.  Enabling the
        # unit without starting it leaves a freshly installed CLI unusable.
        args.enable_services = True
        args.start_services = True
    _load_existing_remote_host_defaults(args, root)


def _menu_choice(args: argparse.Namespace, *, ask_fn=ask) -> str:
    root = Path(args.install_root)
    section("Installer menu")
    field("Installation", args.install_root, tone="accent")
    field("Workspace", args.workspace_root or "not set")
    field("CoRAgent Web", "enabled" if args.with_web else "disabled")
    field("Phone", "Link Relay" if args.phone_access == "link" else "disabled")
    field("Services", args.service_scope or "none")
    field("Job platform", "configured" if (app_paths(root).job_config).is_file() else "not configured")
    print()
    print("  1) Installation and workspace")
    print("  2) CoRAgent Web")
    print("  3) Job platforms")
    print("  4) Phone connection")
    print("  5) Runtime and services")
    print("  6) Review and install")
    print("  7) Quit")
    return ask_fn("Select a configuration area", "6").strip()


def _configure_menu_web(
    args: argparse.Namespace,
    *,
    ask_fn=ask,
    ask_yes_no_fn=ask_yes_no,
    note_fn=note,
) -> None:
    args.with_web = ask_yes_no_fn("Install CoRAgent Web", bool(args.with_web))
    if not args.with_web:
        args.web_port = None
        args.web_auth_token = None
        args.allow_remote = False
        return
    args.web_port = _ask_int(
        "CoRAgent Web port",
        args.web_port or 8766,
        minimum=1,
        maximum=65535,
        ask_fn=ask_fn,
        note_fn=note_fn,
    )
    args.web_host = ask_fn("CoRAgent Web listen address", args.web_host or "127.0.0.1")
    if args.web_host not in {"127.0.0.1", "::1", "localhost"}:
        args.allow_remote = ask_yes_no_fn("Allow remote CoRAgent Web clients", bool(args.allow_remote))
    else:
        args.allow_remote = False
    if ask_yes_no_fn("Replace the CoRAgent Web access token", False):
        args.web_auth_token = _ask_web_auth_token(note_fn=note_fn)


def _ask_int(
    prompt: str,
    default: int,
    *,
    minimum: int | None = None,
    maximum: int | None = None,
    ask_fn=ask,
    note_fn=note,
) -> int:
    """Read a bounded integer without aborting the interactive wizard."""

    while True:
        raw = ask_fn(prompt, str(default)).strip()
        try:
            value = int(raw)
        except ValueError:
            note_fn("Please enter a whole number.", tone="warning")
            continue
        if minimum is not None and value < minimum:
            note_fn(f"Please enter a number of at least {minimum}.", tone="warning")
            continue
        if maximum is not None and value > maximum:
            note_fn(f"Please enter a number no greater than {maximum}.", tone="warning")
            continue
        return value


def _configure_menu_phone(
    args: argparse.Namespace,
    *,
    ask_fn=ask,
    ask_yes_no_fn=ask_yes_no,
) -> None:
    enabled = ask_yes_no_fn("Enable CoRHub through CoRAgent Link Relay", args.phone_access == "link")
    if not enabled:
        args.phone_access = "disabled"
        args.link_url = None
        args.link_enrollment_code = None
        args._defer_link_enrollment = False
        return
    args.phone_access = "link"
    existing_link = _existing_link_configuration(Path(args.install_root))
    args.link_url = ask_fn(
        "CoRAgent Link Relay URL",
        args.link_url or (existing_link[0] if existing_link else ""),
    ).strip()
    token_file = app_paths(Path(args.install_root)).state / "host/host.token"
    enrolled_for_url = token_file.is_file() and existing_link is not None and args.link_url.rstrip("/") == existing_link[0]
    if not enrolled_for_url:
        args.link_enrollment_code = None
        # Enrollment is deliberately collected after the potentially long
        # package installation, so a valid code cannot expire mid-install.
        args._defer_link_enrollment = True
    else:
        args.link_enrollment_code = None
        args._defer_link_enrollment = False


def _configure_menu_runtime(
    args: argparse.Namespace,
    *,
    ask_fn=ask,
    note_fn=note,
) -> None:
    args.conda_root = ask_fn("Conda root (blank for auto-detect)", args.conda_root or detect_conda_root()).strip()
    current_scope = args.service_scope if args.service_scope in {"user", "system"} else DEFAULT_SERVICE_SCOPE
    while True:
        scope = ask_fn("Service scope (user or system)", current_scope).strip().lower()
        if scope in {"user", "system"}:
            args.service_scope = scope
            break
        note_fn("Choose user or system; the App Server Host is required.", tone="warning")
    if args.service_scope == "system" and not args.service_user:
        args.service_user = os.environ.get("SUDO_USER") or ask_fn("Service user", "")
    args.enable_services = True
    args.start_services = True


def _initialize_interactive_menu(
    args: argparse.Namespace,
    *,
    ask_fn=ask,
    discover_fn=discover_link_relay,
) -> None:
    """Initialize interactive defaults once for the lifetime of one wizard run."""

    if getattr(args, "_installer_menu_initialized", False):
        return
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise RuntimeError("interactive installation requires a TTY; use --non-interactive")
    if not args.install_root or getattr(args, "_install_root_from_default", False):
        args.install_root = ask_fn("Installation directory", args.install_root or str(Path.home() / "soft/coragent"))
    args.install_root = str(Path(args.install_root).expanduser())
    _load_existing_menu_defaults(args, discover_fn=discover_fn)
    if args.phone_access == "link" and not _link_host_enrolled_for_url(args):
        # Do not collect a ten-minute enrollment code before a long runtime
        # installation. It is requested in the finalization phase instead.
        args.link_enrollment_code = None
        args._defer_link_enrollment = True
    args._installer_menu_initialized = True


def interactive_menu_options(
    args: argparse.Namespace,
    *,
    ask_fn=ask,
    ask_yes_no_fn=ask_yes_no,
    note_fn=note,
    discover_fn=discover_link_relay,
) -> argparse.Namespace:
    """Collect configuration through a repeatable menu before installation."""

    _initialize_interactive_menu(args, ask_fn=ask_fn, discover_fn=discover_fn)
    while True:
        choice = _menu_choice(args, ask_fn=ask_fn)
        if choice in {"6", ""}:
            return args
        if choice == "7":
            args._installer_cancelled = True
            return args
        if choice == "1":
            args.workspace_root = ask_fn(
                "Workspace root",
                args.workspace_root or str(read_workspace_root(Path(args.install_root))),
            )
        elif choice == "2":
            _configure_menu_web(args, ask_fn=ask_fn, ask_yes_no_fn=ask_yes_no_fn, note_fn=note_fn)
        elif choice == "3":
            args.job_config = (
                ask_fn(
                    "Job platform TOML path (blank preserves existing configuration)",
                    args.job_config or "",
                ).strip()
                or None
            )
            args.verify_job_target = [
                value.strip()
                for value in ask_fn(
                    "Remote targets to verify through the scheduler, comma separated (blank skips remote verification)",
                    ",".join(args.verify_job_target or []),
                ).split(",")
                if value.strip()
            ]
            for attribute, prompt in (
                ("job_software_root", "Environment stores, comma separated PLATFORM/ENTRY=/absolute/path"),
                ("job_conda", "Conda executables, comma separated PLATFORM/ENTRY=/absolute/path"),
            ):
                setattr(
                    args,
                    attribute,
                    [
                        value.strip()
                        for value in ask_fn(
                            prompt,
                            ",".join(getattr(args, attribute) or []),
                        ).split(",")
                        if value.strip()
                    ],
                )
        elif choice == "4":
            _configure_menu_phone(args, ask_fn=ask_fn, ask_yes_no_fn=ask_yes_no_fn)
        elif choice == "5":
            _configure_menu_runtime(args, ask_fn=ask_fn, note_fn=note_fn)
        else:
            note_fn("Choose a menu number from 1 to 8.", tone="warning")


def show_install_plan(args: argparse.Namespace, installation: dict[str, str | None]) -> None:
    section("Installation plan")
    operation = {
        "install": "Fresh install",
        "update": "Update existing installation",
        "restore": "Restore removed application",
    }[str(installation["operation"])]
    field("Operation", operation, tone="accent")
    if installation["release_id"]:
        field("Current release", installation["release_id"])
    field("Installation root", args.install_root, tone="accent")
    field("CoRAgent revision", args.coragent_ref)
    if args.coragent_commit:
        field("Resolved commit", args.coragent_commit)
    field("Workspace root", args.workspace_root)
    field("Conda root", args.conda_root or "auto-detect")
    if args.service_scope == "system":
        field("Installation owner", f"{args.service_user} (private package/runtime/state tree)", tone="warning")
    field(
        "Phone access",
        "CoRAgent Link Relay" if args.phone_access == "link" else "disabled",
        tone="success" if args.phone_access == "link" else "muted",
    )
    if args.phone_access == "link":
        field("CoRAgent Link Relay", args.link_url, tone="success")
        if getattr(args, "_defer_link_enrollment", False):
            field("Host enrollment", "request after core installation", tone="warning")
        field("Phone tool access", "same Agent and tools as terminal", tone="success")

    root = Path(args.install_root)
    section("Core")
    field("coragent terminal client", f"install - {root / 'coragent'}", tone="success")
    field("Control runtime", "install from explicit lock and verify", tone="success")
    field("Scientific execution", "verify configured targets and declared dependencies", tone="muted")
    field("Pi App Server", "install pinned runtime and verify", tone="success")
    field(
        "Local backend policy",
        "automatic structure environment on a fresh install; native tools use supplied paths",
        tone="muted",
    )
    field("Job platform config", args.job_config or "preserve existing bindings or leave calculation unconfigured", tone="muted")
    scientific = _job_install.preview(_job_install.plan(args))
    for row in scientific["environments"]:
        field(row["target"] + ":" + row["profile"], row["action"] + " - " + row["prefix"], tone="muted")
    field(
        "App Server service",
        _service_plan(args),
        tone="success" if args.service_scope != "none" else "muted",
    )

    section("CoRAgent Web")
    field(
        "Install",
        "yes" if args.with_web else "no",
        tone="success" if args.with_web else "muted",
    )
    if args.with_web:
        field("Launcher", root / "coragent-web")
        field("Listen", f"http://{args.web_host}:{args.web_port}")
        field("Workspace root", args.workspace_root)
        field("State directory", app_paths(root).state / "web")
        token_path = (
            Path(args.web_auth_token_file).expanduser()
            if args.web_auth_token_file
            else app_paths(root).generated / "web/auth.token"
        )
        field("HTTP token", _planned_credential(token_path))
        field(
            "Service",
            _service_plan(args),
            tone="success" if args.service_scope != "none" else "muted",
        )
    note("Press Enter/Y to install, or N to return to the configuration menu (choose Q in the menu to quit).")


def _planned_credential(path: Path) -> str:
    action = "validate and preserve" if path.exists() or path.is_symlink() else "create"
    return f"{path} ({action}, mode 0600)"


def _ask_web_auth_token(*, note_fn=note) -> str | None:
    """Read a custom token without delaying validation until installation."""

    while True:
        value = _read_secret("CoRAgent Web access token (8-100 URL-safe characters; blank generates one)").strip()
        if not value:
            return None
        if WEB_TOKEN_PATTERN.fullmatch(value):
            return value
        note_fn(
            "Token must contain 8-100 URL-safe characters: A-Z, a-z, 0-9, _ or -.",
            tone="warning",
        )


def _read_secret(prompt: str) -> str:
    """Use visible masked input on a TTY and retain injectable getpass in tests."""

    if sys.stdin.isatty() and sys.stdout.isatty():
        return ask_secret(prompt)
    return getpass.getpass(prompt + ": ")


def _service_plan(args: argparse.Namespace, *, template: bool = False) -> str:
    if args.service_scope == "none":
        return "not configured"
    actions = ["configure"]
    if args.enable_services:
        actions.append("enable")
    if args.start_services:
        actions.append("start")
    return f"{args.service_scope} ({', '.join(actions)})"


def collect_deferred_link_enrollment(
    args: argparse.Namespace,
    *,
    ask_fn=ask,
    note_fn=note,
) -> None:
    """Collect a short-lived Relay code after the long install phase."""

    if not getattr(args, "_defer_link_enrollment", False):
        return
    if args.phone_access != "link":
        return
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise RuntimeError(
            "a Host enrollment code is required after installation; use --link-enrollment-code with --non-interactive"
        )
    note_fn("Core installation is complete. Generate a fresh Host enrollment code now, then enter it below.", tone="accent")
    args.link_enrollment_code = ask_fn("Host enrollment code").strip()
    if not args.link_enrollment_code:
        raise ValueError("Host enrollment code must not be empty")
    args._defer_link_enrollment = False


def build_component_summary(
    args: argparse.Namespace,
    installed: dict[str, object],
    app_server_runtime: Path,
    services: list[dict[str, str]],
    credentials: dict[str, dict[str, str]],
    backend_configs: dict[str, dict[str, str]] | None = None,
    phone_connection: dict[str, object] | None = None,
    model_configuration: dict[str, object] | None = None,
) -> dict[str, object]:
    root = Path(args.install_root)
    workspace_root = Path(args.workspace_root)
    runtime = installed.get("runtime") if isinstance(installed.get("runtime"), dict) else {}
    probe = runtime.get("runtime_probe") if isinstance(runtime.get("runtime_probe"), dict) else {}
    service_by_name = {item["name"]: item for item in services}
    server_id_path = app_paths(root).state / "host/server-id"
    try:
        server_id = server_id_path.read_text(encoding="ascii").strip() if server_id_path.is_file() else None
    except (OSError, UnicodeDecodeError):
        server_id = None
    return {
        "agent": {
            "status": "ready",
            "launcher": str(root / "coragent"),
        },
        "runtime": {
            "status": "ready" if probe.get("ok") is True else "not_probed",
            "environment": runtime.get("env_prefix"),
            "python": runtime.get("python_executable"),
            "manifest": runtime.get("manifest_path"),
            "capabilities": probe.get("capabilities", {}),
        },
        "app_server": {
            "status": (
                "configured"
                if args.service_scope == "none"
                else _service_readiness(service_by_name.get("coragent.service"), probed=args.start_services)
            ),
            "runtime": str(app_server_runtime),
            "service": service_by_name.get("coragent.service"),
            "server_id": str(server_id_path),
            "server_uuid": server_id,
            "server_id_path": str(server_id_path),
            "link_url": args.link_url if args.phone_access == "link" else "not configured",
            "workspace_root": str(workspace_root),
            "start": "systemctl "
            + ("" if args.service_scope == "system" else "--user ")
            + "start coragent.service",
        },
        "phone": phone_connection
        or {
            "status": "disabled",
            "manifest": str(app_paths(root).state / "host/link.json"),
            "relay_url": args.link_url,
            "protocol": "coragent-link.v1",
            "tool_access": "same_as_terminal",
        },
        "models": model_configuration
        or {
            "status": "not_configured",
            "directory": str(app_paths(root).pi_config),
            "files": {},
        },
        "web": (
            {
                "status": (
                    "configured"
                    if args.service_scope == "none"
                    else _service_readiness(service_by_name.get("coragent-web.service"), probed=args.start_services)
                ),
                "launcher": str(root / "coragent-web"),
                "url": f"http://{args.web_host}:{args.web_port}",
                "state_directory": str(app_paths(root).state / "web"),
                "workspace_root": str(workspace_root),
                "credential": credentials.get("web_http"),
                "service": service_by_name.get("coragent-web.service"),
            }
            if args.with_web
            else None
        ),
        "job": backend_configs.get("job")
        if backend_configs
        else {
            "status": "preserved" if (app_paths(root).job_config).is_file() else "not_configured",
            "path": str(app_paths(root).job_config),
        },
    }


def _service_readiness(service: object, *, probed: bool) -> str:
    if not isinstance(service, dict):
        return "not_probed"
    active = service.get("active")
    if active == "active":
        return "running"
    return "failed" if probed and active != "active" else "configured"


def show_installed_summary(
    args: argparse.Namespace,
    installed: dict[str, object],
    components: dict[str, object],
    credentials: dict[str, dict[str, str]],
) -> None:
    root = Path(args.install_root)
    section("Installation")
    field("Installation root", root, tone="accent")
    field("Release", installed.get("release_id") or "package")
    field("CoRAgent commit", installed.get("commit") or "unknown")
    field("Workspace root", args.workspace_root)
    field("Uninstaller", installed.get("uninstaller") or "not installed")
    field("Install log", _install_log_path(root))

    runtime = components["runtime"]
    assert isinstance(runtime, dict)
    section("Core")
    field("coragent terminal client", f"ready - {root / 'coragent'}", tone="success")
    field(
        "Control runtime",
        f"{runtime['status']} - {runtime.get('environment') or 'unavailable'}",
        tone="success" if runtime["status"] == "ready" else "warning",
    )
    models = components.get("models")
    if isinstance(models, dict):
        model_status = str(models.get("status", "not_configured"))
        field(
            "Pi model configuration",
            f"{model_status} - {models.get('directory', app_paths(root).pi_config)}",
            tone="success" if model_status in {"imported", "preserved"} else "warning",
        )

    app_server = components["app_server"]
    assert isinstance(app_server, dict)
    section("Pi App Server")
    app_status = str(app_server.get("status", "not_probed"))
    field("Status", app_status, tone="success" if app_status in {"running", "configured"} else "warning")
    field("Runtime", app_server["runtime"])
    field("Manual start", app_server["start"])
    field("Server ID", app_server.get("server_uuid") or f"not initialized - {app_server['server_id_path']}")
    field("CoRAgent Link Relay", app_server.get("link_url", "not configured"))
    field("Workspace root", app_server["workspace_root"])
    _show_service(app_server.get("service"))
    note("One Host serves all workspaces below the workspace root. The terminal and CoRHub attach once and switch projects.")

    section("CoRAgent Web")
    web = components["web"]
    if not isinstance(web, dict):
        field("Status", "not installed", tone="muted")
    else:
        web_status = str(web.get("status", "not_probed"))
        field("Status", web_status, tone="success" if web_status in {"running", "configured"} else "warning")
        field("Launcher", web["launcher"])
        field("URL", web["url"])
        field("State directory", web["state_directory"])
        _show_service(web.get("service"))
        _show_credential("HTTP token", credentials["web_http"], reveal=True)

    note("CoRHub is a separate App Server client and is no longer installed as a local service.")
    note("Phone pairing uses a short-lived CoRAgent Link code; it is distinct from the CoRAgent Web HTTP token.")
    phone = components.get("phone")
    if isinstance(phone, dict):
        field("Phone connection manifest", phone.get("manifest", "not configured"))
        field("Phone tool access", phone.get("tool_access", "same_as_terminal"))
    if isinstance(web, dict):
        note("Token values are not printed. Read the owner-only CoRAgent Web token file when pairing a browser.")

    job_config = components.get("job")
    if isinstance(job_config, dict):
        section("Job platforms")
        field("Unified config", job_config.get("path", "not configured"))
        field(
            "Status",
            job_config.get("status", "not configured"),
            tone="success" if job_config.get("status") in {"configured", "preserved"} else "warning",
        )
        readiness = job_config.get("readiness", {})
        if readiness.get("schema_version") == "coragent-job-readiness/1":
            for name, target in readiness["targets"].items():
                field(name, target["status"], tone="success" if target["status"] == "execution_verified" else "warning")
                if target.get("untested_backends"):
                    field(name + " (environment checks only)", ", ".join(target["untested_backends"]), tone="muted")
            field("External name services", readiness["external_services"], tone="muted")
        else:
            for environment, backends in readiness.items():
                for backend, result in backends.items():
                    field(
                        f"{environment}/{backend}",
                        result["status"],
                        tone="success" if result["status"] == "verified" else "warning",
                    )
        if job_config.get("configuration_changed"):
            note(
                "Job configuration changed from the previous installation; source and previous digests are recorded.",
                tone="warning",
            )


def _show_service(value: object) -> None:
    if not isinstance(value, dict):
        field("Service", "not configured", tone="muted")
        return
    detail = f"{value.get('name')} ({value.get('scope')}, {value.get('enabled')}, {value.get('active')})"
    tone = "success" if value.get("active") == "active" else "warning"
    field("Service", detail, tone=tone)


def _show_credential(label: str, credential: dict[str, str], *, reveal: bool) -> None:
    path = credential["path"]
    field(label, f"{path} ({credential['status']}, mode {credential['mode']})")
    if reveal:
        field("Read token", shlex.join(["cat", "--", path]))


def show_dry_run(args: argparse.Namespace) -> None:
    """Expose only configuration references, never credential contents."""
    scientific = _job_install.plan(args)
    if scientific["settings"] is not None:
        _validate_job_config(_job_install.contract().configuration_document(scientific["settings"]), args)
    plan = {
        key: getattr(args, key)
        for key in (
            "install_root",
            "config",
            "config_dir",
            "workspace_root",
            "source_root",
            "coragent_repo",
            "coragent_ref",
            "coragent_commit",
            "job_config",
            "agent_config_dir",
            "with_web",
            "with_link_relay",
            "service_scope",
            "phone_access",
        )
    }
    plan["source"] = "package" if args.package_manifest else "local" if args.source_root else "github"
    plan["package_manifest"] = args.package_manifest
    plan["with_web"] = True if args.with_web is None else args.with_web
    plan["service_scope"] = args.service_scope or DEFAULT_SERVICE_SCOPE
    plan["phone_access"] = args.phone_access or "preserve existing or disabled"
    plan["web_auth_token"] = "[REDACTED]" if args.web_auth_token else None
    plan["link_enrollment_code"] = "[REDACTED]" if args.link_enrollment_code else None
    plan["core_only"] = bool(getattr(args, "core_only", False))
    plan["plugins"] = list(args.plugin or [])
    plan["decoupled_commands"] = {
        "pack": "./install.sh plugin <list|install|remove>",
        "compute": "./install.sh compute <attach|detach|list|prepare|verify>",
    }
    plan["scientific_execution"] = _job_install.preview(scientific)
    print(json.dumps({"dry_run": True, "plan": plan}, indent=2, sort_keys=True))
