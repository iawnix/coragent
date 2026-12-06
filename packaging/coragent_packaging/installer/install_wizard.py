#!/usr/bin/env python3
"""Interactive installer and service configurator for a CoRAgent installation."""

from __future__ import annotations

import sys
from pathlib import Path

if __name__ == "__main__":
    package_root = Path(__file__).resolve().parents[3]
    sys.path[:0] = [str(package_root / "packaging"), str(package_root / "backend/src"), str(package_root)]

import argparse
import getpass
import json
import os
import pwd
import subprocess
from contextlib import ExitStack
from datetime import datetime, timezone

from research_agent.bootstrap.layout import paths as app_paths

from coragent_packaging.installer import _job_install
from coragent_packaging.installer import _plugins
from coragent_packaging.installer._credentials import provision_service_credentials
from coragent_packaging.installer._installation_metadata import (
    read_installation_metadata,
    read_workspace_root,
    write_workspace_root,
)
from coragent_packaging.installer._terminal_ui import (
    Spinner,
    ask_secret,
    ask_text as ask,
    ask_yes_no,
    failure,
    field,
    note,
    section,
    success,
    title,
)
from coragent_packaging.installer._wizard_config import (
    DEFAULT_SERVICE_SCOPE,
    PI_AGENT_CONFIG_FILES,
    PI_AGENT_CONFIG_MAX_BYTES,
    REMOTE_HOST_CONFIG_SCHEMA,
    SERVICE_CONFIG_SCHEMA,
    WEB_TOKEN_PATTERN,
    _discover_relay as _discover_relay_impl,
    _discover_relay_url as _discover_relay_url_impl,
    _existing_link_configuration,
    _job_config_bytes,
    _link_host_enrolled_for_url,
    _load_existing_remote_host_defaults,
    _pi_agent_open_flags,
    _read_config_input,
    _read_pi_agent_configuration_directory,
    _redeem_link_enrollment,
    _validate_job_config,
    _validate_link_url,
    _validate_workspace_root,
    _write_job_readiness,
    active_suite_root,
    bind_pi_runtime_node_modules,
    configure_backend_configs,
    configure_phone_connection as _configure_phone_connection_impl,
    configure_remote_host,
    configure_service_runtime,
    configure_workspace_root,
    ensure_host_identity,
    prepare_app_server_runtime as _prepare_app_server_runtime_impl,
    prepare_runtime_dirs,
    provision_pi_agent_configuration,
    validate_options as _validate_options_impl,
    verify_job_bindings,
)
from coragent_packaging.installer._wizard_interactive import (
    _ask_int as _ask_int_impl,
    _ask_web_auth_token as _ask_web_auth_token_impl,
    _configure_menu_phone as _configure_menu_phone_impl,
    _configure_menu_runtime as _configure_menu_runtime_impl,
    _configure_menu_web as _configure_menu_web_impl,
    _initialize_interactive_menu as _initialize_interactive_menu_impl,
    _load_existing_menu_defaults as _load_existing_menu_defaults_impl,
    _menu_choice as _menu_choice_impl,
    _planned_credential,
    _read_secret,
    _service_plan,
    _service_readiness,
    _show_credential,
    _show_service,
    build_component_summary,
    collect_deferred_link_enrollment as _collect_deferred_link_enrollment_impl,
    interactive_menu_options as _interactive_menu_options_impl,
    interactive_options as _interactive_options_impl,
    show_dry_run,
    show_install_plan,
    show_installed_summary,
)
from coragent_packaging.installer._wizard_logging import (
    MINIMUM_NODE_VERSION,
    PROGRESS_PREFIX,
    ROOT,
    _append_log_file,
    _command_output,
    _ensure_private_directory,
    _install_log_path,
    _package_has_bundled_pi_runtime,
    _resolve_preflight_conda,
    _write_private_config_bytes,
    _write_private_text,
    append_install_log,
    collect_preflight,
    detect_conda_root,
    inspect_installation,
    require_preflight,
    run_logged_install,
    show_preflight,
)
from coragent_packaging.installer._wizard_services import (
    _make_tree_removable,
    _restore_file,
    _run_systemctl,
    _service_status,
    _service_unit_directory,
    _snapshot_file,
    activate_installed_services as _activate_installed_services_impl,
    align_service_ownership,
    app_server_service_instances,
    configure_services as _configure_services_impl,
    restore_active_release,
    restore_install_configuration as _restore_install_configuration_impl,
    restore_service_activation as _restore_service_activation_impl,
    snapshot_active_release,
    snapshot_install_configuration as _snapshot_install_configuration_impl,
    stop_installation_services as _stop_installation_services_impl,
    validate_service_ownership as _validate_service_ownership_impl,
    verify_running_services,
    verify_service_units,
)
from coragent_packaging.installer._wizard_units import (
    _selected_service_names,
    _service_working_directory,
    app_server_unit,
    web_unit,
)
from coragent_packaging.installer.install_from_github import (
    install_uninstaller,
    validate_commit,
    validate_ref,
    validate_repo,
)
from coragent_packaging.installer.link_relay_discovery import discover_link_relay
from coragent_packaging.manifests._component_release import validate_install_root

DEFAULT_REPO = "https://github.com/iawnix/coragent.git"


# Thin forwarding wrappers preserve module-level monkeypatch seams used by tests.


def _discover_relay(args: argparse.Namespace) -> dict[str, str] | None:
    return _discover_relay_impl(args, discover_fn=discover_link_relay)


def _discover_relay_url(args: argparse.Namespace) -> str | None:
    return _discover_relay_url_impl(args, discover_fn=discover_link_relay)


def validate_options(args: argparse.Namespace) -> None:
    return _validate_options_impl(args, discover_fn=discover_link_relay)


def prepare_app_server_runtime(root: Path, *, suite_root: Path | None = None, bind: bool = True) -> Path:
    return _prepare_app_server_runtime_impl(
        root,
        suite_root=suite_root,
        bind=bind,
        bind_fn=bind_pi_runtime_node_modules,
    )


def configure_phone_connection(args: argparse.Namespace) -> dict[str, object]:
    return _configure_phone_connection_impl(args, redeem=_redeem_link_enrollment)


def validate_service_ownership(args: argparse.Namespace) -> None:
    return _validate_service_ownership_impl(args, unit_dir_fn=_service_unit_directory)


def configure_services(args: argparse.Namespace, *, start: bool | None = None) -> list[dict[str, str]]:
    return _configure_services_impl(
        args,
        start=start,
        unit_dir_fn=_service_unit_directory,
        validate_ownership_fn=validate_service_ownership,
        verify_units_fn=verify_service_units,
        instances_fn=app_server_service_instances,
        run_systemctl_fn=_run_systemctl,
        status_fn=_service_status,
        prepare_dirs_fn=prepare_runtime_dirs,
        align_ownership_fn=align_service_ownership,
    )


def activate_installed_services(args: argparse.Namespace, services: list[dict[str, str]]) -> list[dict[str, str]]:
    return _activate_installed_services_impl(
        args,
        services,
        run_systemctl_fn=_run_systemctl,
        status_fn=_service_status,
    )


def stop_installation_services(args: argparse.Namespace) -> None:
    return _stop_installation_services_impl(
        args,
        validate_ownership_fn=validate_service_ownership,
        unit_dir_fn=_service_unit_directory,
        instances_fn=app_server_service_instances,
        run_systemctl_fn=_run_systemctl,
        status_fn=_service_status,
    )


def snapshot_install_configuration(root: Path, args: argparse.Namespace) -> dict[str, object]:
    return _snapshot_install_configuration_impl(
        root,
        args,
        unit_dir_fn=_service_unit_directory,
        instances_fn=app_server_service_instances,
        status_fn=_service_status,
    )


def restore_service_activation(snapshot: dict[str, object]) -> None:
    return _restore_service_activation_impl(snapshot, run_systemctl_fn=_run_systemctl)


def restore_install_configuration(
    root: Path,
    snapshot: dict[str, object],
    *,
    activate_services: bool = True,
) -> None:
    return _restore_install_configuration_impl(
        root,
        snapshot,
        activate_services=activate_services,
        restore_activation_fn=restore_service_activation,
    )


def interactive_options(args: argparse.Namespace) -> argparse.Namespace:
    return _interactive_options_impl(args, ask_fn=ask, ask_yes_no_fn=ask_yes_no, note_fn=note)


def _load_existing_menu_defaults(args: argparse.Namespace) -> None:
    return _load_existing_menu_defaults_impl(args, discover_fn=discover_link_relay)


def _menu_choice(args: argparse.Namespace) -> str:
    return _menu_choice_impl(args, ask_fn=ask)


def _configure_menu_web(args: argparse.Namespace) -> None:
    return _configure_menu_web_impl(args, ask_fn=ask, ask_yes_no_fn=ask_yes_no, note_fn=note)


def _ask_int(
    prompt: str,
    default: int,
    *,
    minimum: int | None = None,
    maximum: int | None = None,
) -> int:
    return _ask_int_impl(prompt, default, minimum=minimum, maximum=maximum, ask_fn=ask, note_fn=note)


def _configure_menu_phone(args: argparse.Namespace) -> None:
    return _configure_menu_phone_impl(args, ask_fn=ask, ask_yes_no_fn=ask_yes_no)


def _configure_menu_runtime(args: argparse.Namespace) -> None:
    return _configure_menu_runtime_impl(args, ask_fn=ask, note_fn=note)


def _initialize_interactive_menu(args: argparse.Namespace) -> None:
    return _initialize_interactive_menu_impl(args, ask_fn=ask, discover_fn=discover_link_relay)


def interactive_menu_options(args: argparse.Namespace) -> argparse.Namespace:
    return _interactive_menu_options_impl(
        args,
        ask_fn=ask,
        ask_yes_no_fn=ask_yes_no,
        note_fn=note,
        discover_fn=discover_link_relay,
    )


def _ask_web_auth_token() -> str | None:
    return _ask_web_auth_token_impl(note_fn=note)


def collect_deferred_link_enrollment(args: argparse.Namespace) -> None:
    return _collect_deferred_link_enrollment_impl(args, ask_fn=ask, note_fn=note)


def parse_args(argv: list[str] | None = None, *, use_environment: bool = True) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--install-root")
    parser.add_argument("--config", help="Single CoRAgent config.toml (default: <install-root>/config/config.toml).")
    parser.add_argument("--import-config", dest="config_dir", help="Explicit one-time import of component configuration files.")
    parser.add_argument("--dry-run", action="store_true", help="Print a redacted plan without downloading, installing or starting services.")
    parser.add_argument("--workspace-root", help="Absolute directory containing named research workspaces.")
    parser.add_argument("--coragent-repo", default=DEFAULT_REPO)
    parser.add_argument("--coragent-ref", default=os.environ.get("CORAGENT_INSTALL_REF", "main"))
    parser.add_argument("--coragent-commit", help=argparse.SUPPRESS)
    parser.add_argument("--source-root", help=argparse.SUPPRESS)
    parser.add_argument("--package-manifest", help="Manifest of a complete local release package; use --source package.")
    parser.add_argument("--package-archive", help="Complete package archive; defaults to the filename in its manifest.")
    web = parser.add_mutually_exclusive_group()
    web.add_argument("--with-web", dest="with_web", action="store_true", help="Install CoRAgent Web.")
    web.add_argument("--without-web", dest="with_web", action="store_false", help="Skip CoRAgent Web installation.")
    parser.set_defaults(with_web=None)
    parser.add_argument("--web-port", type=int, help="CoRAgent Web HTTP port.")
    parser.add_argument("--web-host", default="127.0.0.1", help="CoRAgent Web listen address.")
    parser.add_argument("--allow-remote", action="store_true", help="Allow CoRAgent Web to listen on a non-loopback address.")
    parser.add_argument("--web-auth-token-file", help="CoRAgent Web token file (must be inside the local state directory).")
    parser.add_argument(
        "--web-auth-token",
        help="Explicit CoRAgent Web token (8-100 URL-safe characters; prefer --web-auth-token-file for secrets).",
    )
    parser.add_argument("--job-config", help="Explicitly import execution settings into config.toml.")
    parser.add_argument(
        "--agent-config-dir",
        help="Directory containing installation-owned Pi models.json and auth.json.",
    )
    parser.add_argument("--conda-root")
    parser.add_argument("--job-profile", action="append", metavar="PLATFORM/ENTRY:PROFILE", help="Prepare a domain environment (structure, pyscf, render, wrapper, path). Repeat for multiple targets.")
    parser.add_argument("--job-software-root", action="append", metavar="PLATFORM/ENTRY=PATH", help="Dedicated target directory for managed scientific environments.")
    parser.add_argument("--job-conda", action="append", metavar="PLATFORM/ENTRY=PATH", help="Target-local Conda executable; required when provisioning a new remote target.")
    parser.add_argument("--verify-job-target", action="append", metavar="PLATFORM/ENTRY", help="Also verify this remote target through real scheduled Jobs.")
    parser.add_argument("--job-check-timeout", type=int, default=180, help="Maximum seconds per acceptance Job, including queue wait.")
    parser.add_argument("--job-offline", action="store_true", help="Provision scientific environments from prepared caches only.")
    parser.add_argument("--without-default-job-environment", action="store_true", help="Create a control-only installation when no job.toml is supplied.")
    parser.add_argument("--allow-dirty", action="store_true", help="Allow a dirty local source checkout for validation installs.")
    parser.add_argument(
        "--service-scope",
        choices=("none", "user", "system"),
        help="Host service scope (default: user; none is only for package staging/tests).",
    )
    parser.add_argument("--service-user", help="Unix account used by systemd services (required for system scope).")
    remote = parser.add_argument_group("remote terminal SSH")
    remote.add_argument("--remote-host", help="SSH host that owns the remote CoRAgent Host.")
    remote.add_argument("--remote-host-socket", help="Absolute Unix socket path of the remote CoRAgent Host.")
    remote.add_argument("--remote-proxy-path", help="Absolute path to coragent-host-proxy.mjs on the remote host.")
    remote.add_argument("--ssh-config", help="Absolute OpenSSH config file for the remote terminal.")
    remote.add_argument("--ssh-option", action="append", default=None, help="Additional OpenSSH option; repeatable.")
    parser.add_argument("--phone-access", choices=("disabled", "link"), help="CoRHub access mode.")
    parser.add_argument(
        "--link-relay-root",
        "--relay-install-root",
        default=os.environ.get("CORAGENT_LINK_RELAY_ROOT"),
        help="Existing local CoRAgent Link Relay installation root (auto-detected when omitted).",
    )
    parser.add_argument("--link-url", "--relay-public-url", default=os.environ.get("CORAGENT_LINK_URL") if use_environment else None, help="CoRAgent Link Relay HTTPS origin.")
    parser.add_argument(
        "--link-enrollment-url",
        default=os.environ.get("CORAGENT_LINK_ENROLLMENT_URL"),
        help="Optional local Relay origin used only while redeeming the Host enrollment code.",
    )
    parser.add_argument("--link-enrollment-code", help="Single-use Host enrollment code issued by CoRAgent Link Relay.")
    relay = parser.add_mutually_exclusive_group()
    relay.add_argument("--with-link-relay", dest="with_link_relay", action="store_true")
    relay.add_argument("--without-link-relay", dest="with_link_relay", action="store_false")
    parser.set_defaults(with_link_relay=False)
    parser.add_argument("--relay-state-dir")
    parser.add_argument("--relay-listen", default="127.0.0.1")
    parser.add_argument("--relay-port", type=int, default=8788)
    parser.add_argument("--relay-service-scope", choices=("user", "system", "none"), default="user")
    parser.add_argument("--relay-service-user", default="coragent-relay")
    parser.add_argument("--relay-enable-services", dest="relay_enable_services", action="store_true")
    parser.add_argument("--relay-no-enable-services", dest="relay_enable_services", action="store_false")
    parser.add_argument("--relay-start-services", dest="relay_start_services", action="store_true")
    parser.add_argument("--relay-no-start-services", dest="relay_start_services", action="store_false")
    parser.set_defaults(relay_enable_services=True, relay_start_services=True)
    parser.add_argument("--enable-services", action="store_true")
    parser.add_argument("--start-services", action="store_true")
    parser.add_argument(
        "--plugin",
        action="append",
        default=None,
        help="Optional Plugin ID (e.g. chemical), directory, or .tar.gz archive to install; repeatable. Default installs core only.",
    )
    parser.add_argument(
        "--core-only",
        action="store_true",
        help="Install or upgrade Core without provisioning compute environments; manage external resources separately.",
    )
    parser.add_argument("--non-interactive", action="store_true")
    parser.add_argument("--yes", action="store_true")
    parser.add_argument("--json", action="store_true")
    from coragent_packaging.installer._install_inputs import environment_defaults

    if use_environment:
        environment_defaults(parser, sys.argv[1:] if argv is None else argv)
    args = parser.parse_args(argv)
    supplied = sys.argv[1:] if argv is None else argv
    args._explicit_options = {
        action.dest
        for action in parser._actions
        if any(token.split("=", 1)[0] in action.option_strings for token in supplied)
    }
    from coragent_packaging.installer._configuration import apply

    apply(args)
    if getattr(args, "core_only", False):
        if any(getattr(args, opt, None) for opt in ("job_profile", "verify_job_target")):
            raise ValueError("--core-only cannot be combined with compute provisioning options; use './install.sh compute'")
    return args


def run_install(args: argparse.Namespace) -> dict[str, object]:
    if args.package_manifest:
        from coragent_packaging.installer.install_package import install_package

        return install_package(
            Path(args.package_manifest).expanduser().resolve(),
            Path(args.package_archive).expanduser().resolve() if args.package_archive else None,
            Path(args.install_root),
            conda_root=args.conda_root,
            allow_dirty=args.allow_dirty,
            activate=False,
        )
    command = [
        sys.executable,
        str(ROOT / "packaging/coragent_packaging/installer/install_from_github.py"),
        "--repo",
        args.coragent_repo,
        "--ref",
        args.coragent_ref,
        "--install-root",
        args.install_root,
        "--progress",
        "--json",
        "--prepare-only",
    ]
    if args.coragent_commit:
        command.extend(["--resolved-commit", args.coragent_commit])
    source_root = getattr(args, "source_root", None)
    if source_root:
        command.extend(["--source-root", source_root])
    if not args.with_web:
        command.append("--without-web")
    if args.conda_root:
        command.extend(["--conda-root", args.conda_root])
    if getattr(args, "allow_dirty", False):
        command.append("--allow-dirty")
    return run_logged_install(command, Path(args.install_root), show_progress=not args.json)


def _prepare_installation(args: argparse.Namespace, checks: list[dict[str, object]]) -> dict[str, str | None]:
    """Validate the selected configuration and describe the pending operation.

    This stage is intentionally read-only. Rollback snapshots and installation
    side effects are deferred until the user confirms the displayed plan.
    """

    from coragent_packaging.installer import _install_relay

    _install_relay.prepare(args)
    validate_options(args)
    _install_relay.validate(args)
    if not args.conda_root:
        bundled_pi = _package_has_bundled_pi_runtime(getattr(args, "package_manifest", None))
        require_preflight(checks, require_git=not bundled_pi, require_npm=not bundled_pi)
    installation = inspect_installation(Path(args.install_root))
    from research_agent.bootstrap.layout import paths

    previous_scope = (paths(args.install_root).read_config().get("service") or {}).get("scope")
    if previous_scope in {"user", "system"} and previous_scope != args.service_scope:
        raise ValueError(
            f"an in-place upgrade must retain service scope {previous_scope}; service-scope migration requires a separate installation"
        )
    validate_service_ownership(args)
    return installation


def _interactive_prepare_installation(
    args: argparse.Namespace,
    checks: list[dict[str, object]],
) -> tuple[argparse.Namespace, dict[str, str | None] | None]:
    """Keep the configuration menu open until the plan is accepted or quit."""

    while True:
        args = interactive_menu_options(args)
        if getattr(args, "_installer_cancelled", False):
            note("Installation cancelled. No changes were made.", tone="warning")
            return args, None
        try:
            installation = _prepare_installation(args, checks)
        except (OSError, RuntimeError, ValueError) as error:
            note(f"Configuration needs attention: {error}", tone="warning")
            note("Returning to the installer menu so you can correct it.", tone="muted")
            continue
        show_install_plan(args, installation)
        if args.yes or ask_yes_no("Proceed with installation", True):
            return args, installation
        note("No changes applied. Returning to installer menu.", tone="warning")


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    from coragent_packaging.installer import _install_inputs
    from coragent_packaging.installer import _install_relay

    relay_result = None
    relay_owned = False
    previous_release: dict[str, object] | None = None
    previous_configuration: dict[str, object] | None = None
    installation_root: Path | None = None
    maintenance = None
    cutover_started = False
    writer_guard = ExitStack()
    try:
        _install_inputs.apply_config_directory(args)
        _install_relay.prepare(args)
        if args.dry_run:
            show_dry_run(args)
            return 0
        interactive = not args.non_interactive
        if interactive:
            if not sys.stdin.isatty() or not sys.stdout.isatty():
                raise RuntimeError("interactive installation requires a TTY; use --non-interactive")
            if os.environ.get("CORAGENT_INSTALL_BOOTSTRAPPED") != "1":
                title("CoRAgent Installer", "Configure a reproducible CoRAgent installation.")
        checks = collect_preflight()
        bundled_pi = _package_has_bundled_pi_runtime(getattr(args, "package_manifest", None))
        require_git = not bundled_pi
        require_npm = not bundled_pi
        if interactive:
            show_preflight(checks, require_conda=False, require_git=require_git, require_npm=require_npm)
        require_preflight(checks, require_conda=False, require_git=require_git, require_npm=require_npm)
        if interactive:
            args, installation = _interactive_prepare_installation(args, checks)
            if installation is None:
                return 0
        else:
            installation = _prepare_installation(args, checks)

        installation_root = Path(args.install_root)
        from apps.cli._bootstrap import activate_source_package

        activate_source_package(ROOT)
        from research_agent.bootstrap.installation_maintenance import InstallationMaintenance

        maintenance = InstallationMaintenance(installation_root).acquire(defer=True)
        from coragent_packaging.installer._configuration import prepare, publish as publish_configuration

        prepare(args)
        installed = run_install(args)
        package = Path(installed["package_root"]) / "agent"
        job_plan = _job_install.plan(args, package)

        def _begin_cutover() -> None:
            nonlocal previous_release, previous_configuration, cutover_started
            if cutover_started:
                return
            previous_release = snapshot_active_release(installation_root)
            previous_configuration = snapshot_install_configuration(installation_root, args)
            cutover_started = True
            maintenance.transition("preparing", release_id=installed.get("release_id"))
            stop_installation_services(args)
            from research_agent.bootstrap.session_guard import guard_installation_upgrade

            writer_guard.enter_context(guard_installation_upgrade(installation_root))

        installed_plugins = []
        if args.plugin:
            # Publish verified plugin selections under the same rollback boundary
            # before acceptance discovers their catalogs and adapters.
            _begin_cutover()
            source_root = Path(args.source_root).expanduser().resolve() if args.source_root else None
            for spec in args.plugin:
                installed_plugins.append(_plugins.install_plugin(installation_root, spec, source_root=source_root))
        args._prepared_job_plan = _job_install.prepare(
            job_plan,
            args,
            package,
            installed["runtime"]["python_executable"],
        )
        app_server_runtime = prepare_app_server_runtime(
            installation_root,
            suite_root=Path(installed["package_root"]),
            bind=False,
        )
        _job_install.assert_inputs_unchanged(args._prepared_job_plan)
        _begin_cutover()
        app_paths(installation_root).materialize()
        backend_configs = _job_install.publish(args._prepared_job_plan)
        from coragent_packaging.installer.install_package import activate_prepared_package

        installed = activate_prepared_package(installation_root, installed, guarded=False)
        installed["plugins"] = installed_plugins
        if installed.get("provenance_data"):
            _write_private_config_bytes(
                (json.dumps(installed["provenance_data"], indent=2) + "\n").encode(),
                Path(installed["provenance"]),
            )
        install_uninstaller(installation_root, package)
        if args.with_link_relay:
            relay_result, relay_owned = _install_relay.install(args, installation_root)
            _install_relay.enroll_options(args, relay_result)
        collect_deferred_link_enrollment(args)
        with Spinner("Finalizing installation", stream=sys.stderr, enabled=not args.json) as activity:
            activity.update("Importing Pi model configuration")
            model_configuration = provision_pi_agent_configuration(args)
            activity.update("Configuring the workspace root")
            workspace_config = configure_workspace_root(args)
            activity.update("Recording the App Server service scope")
            service_config = configure_service_runtime(args)
            activity.update("Recording the remote terminal profile")
            remote_host_config = configure_remote_host(args)
            activity.update("Installing the Pi App Server runtime")
            bind_pi_runtime_node_modules(installation_root, app_server_runtime)
            ensure_host_identity(Path(args.install_root))
            activity.update("Writing the Phone connection manifest")
            phone_connection = configure_phone_connection(args)
            activity.update("Provisioning service credentials")
            credentials = provision_service_credentials(
                Path(args.install_root),
                with_web=bool(args.with_web),
                web_token_path=Path(args.web_auth_token_file).expanduser() if args.web_auth_token_file else None,
                web_token_value=args.web_auth_token,
            )
            activity.update("Installing backend configuration")
            activity.update("Verifying declared execution environments")
            verify_job_bindings(args, installed, backend_configs)
            if backend_configs["job"]["status"] != "not_configured":
                _write_job_readiness(installation_root, backend_configs["job"])
            publish_configuration(args)
            activity.update("Configuring services")
            services = configure_services(args, start=False)
            activity.update("Verifying the installed release")
            verified = inspect_installation(Path(args.install_root))
            if verified.get("operation") != "update" or verified.get("release_id") != installed.get("release_id"):
                raise RuntimeError("installed release did not pass inspection")
            writer_guard.close()
            maintenance.transition("starting")
            activity.update("Starting the verified services")
            services = activate_installed_services(args, services)
            readiness = verify_running_services(args, installed)
            if readiness["status"] == "verified":
                scope = [] if args.service_scope == "system" else ["--user"]
                services = [_service_status(scope, args.service_scope, service["name"]) for service in services]
            activity.succeed("Installation finalized")
        components = build_component_summary(
            args,
            installed,
            app_server_runtime,
            services,
            credentials,
            backend_configs,
            phone_connection,
            model_configuration,
        )
        if args.start_services:
            failed_services = [
                str(item.get("name"))
                for item in services
                if item.get("active") in {"failed", "inactive", "unknown"}
            ]
            if failed_services:
                raise RuntimeError("started services are not running: " + ", ".join(failed_services))
        result = {
            "ok": True,
            "operation": installation["operation"],
            "install_root": args.install_root,
            "release_id": installed.get("release_id"),
            "commit": installed.get("commit"),
            "provenance": installed.get("provenance"),
            "components": components,
            "uninstaller": installed.get("uninstaller"),
            "services": services,
            "credentials": credentials,
            "backend_configs": backend_configs,
            "workspace_config": workspace_config,
            "service_config": service_config,
            "remote_host_config": remote_host_config,
            "phone_connection": phone_connection,
            "model_configuration": model_configuration,
            "verified_release": verified["release_id"],
            "readiness": readiness,
            "install_log": str(_install_log_path(Path(args.install_root))),
        }
        append_install_log(
            Path(args.install_root),
            "CoRAgent installer final summary",
            f"completed_at_utc={datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')}",
            f"operation={installation['operation']}",
            f"install_root={args.install_root}",
            f"workspace_root={args.workspace_root}",
            f"release_id={installed.get('release_id') or ''}",
            f"commit={installed.get('commit') or ''}",
            f"with_web={bool(args.with_web)}",
            f"service_scope={args.service_scope}",
            f"job_config={backend_configs.get('job', {}).get('status', 'not_configured')}",
            f"phone_manifest={phone_connection.get('manifest', '') if isinstance(phone_connection, dict) else ''}",
            f"model_configuration={model_configuration.get('status', 'unknown') if isinstance(model_configuration, dict) else 'unknown'}",
            f"web_token_file={credentials.get('web_http', {}).get('path', '') if isinstance(credentials.get('web_http'), dict) else ''}",
            "status=success",
        )
        maintenance.transition("completed")
        if args.json:
            print(json.dumps(result, indent=2, sort_keys=True))
        else:
            success("Installation complete")
            show_installed_summary(args, installed, components, credentials)
        return 0
    except (
        KeyboardInterrupt,
        OSError,
        RuntimeError,
        ValueError,
        subprocess.CalledProcessError,
        json.JSONDecodeError,
    ) as error:
        interrupted = isinstance(error, KeyboardInterrupt)
        if interrupted:
            error = RuntimeError("Installation interrupted by user")
        if relay_owned and relay_result is not None:
            try:
                _install_relay.rollback(args, relay_result)
            except (OSError, RuntimeError, ValueError, subprocess.CalledProcessError) as relay_error:
                error = RuntimeError(f"{error}; Relay cleanup failed: {relay_error}")
        if maintenance is not None and cutover_started:
            try:
                stop_installation_services(args)
                writer_guard.close()
                if maintenance.rollback_allowed:
                    if previous_release is not None:
                        restore_active_release(installation_root, previous_release)
                    if previous_configuration is not None:
                        restore_install_configuration(installation_root, previous_configuration, activate_services=False)
                    maintenance.transition("rolled_back")
                    if previous_configuration is not None:
                        restore_service_activation(previous_configuration)
                else:
                    maintenance.transition("failed")
                    error = RuntimeError(
                        f"{error}; services remain stopped and the selected release is retained; rerun the installer to repair forward"
                    )
            except (OSError, RuntimeError, ValueError) as recovery_error:
                try:
                    maintenance.transition("failed")
                except (OSError, RuntimeError, ValueError):
                    pass  # The previous durable maintenance fence still blocks launch.
                error = RuntimeError(f"{error}; installation recovery failed: {recovery_error}")
        if installation_root is not None:
            try:
                append_install_log(
                    installation_root,
                    "CoRAgent installer failure",
                    f"failed_at_utc={datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')}",
                    f"install_root={installation_root}",
                    f"error={error}",
                    "status=failure",
                )
            except (OSError, RuntimeError, ValueError):
                pass
        failure(f"CoRAgent installation failed: {error}")
        return 1
    finally:
        writer_guard.close()
        if maintenance is not None:
            maintenance.close()


if __name__ == "__main__":
    raise SystemExit(main())
