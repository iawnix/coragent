from __future__ import annotations

from research_agent.bootstrap.layout import paths as app_paths

import json
import os
import stat
from pathlib import Path

import pytest

from research_agent.bootstrap import session_guard
from research_agent.bootstrap.session_guard import (
    SessionGuardError,
    acquire_directory_guard,
    guard_installation_upgrade,
    installation_is_guarded,
    require_guarded_installation,
)
from research_agent.research.workspace import admit_research_workspace, initialize_workspace


def _install_state(root: Path) -> Path:
    state = app_paths(root).install_state
    release = root / "releases/release-1"
    state.parent.mkdir(parents=True)
    release.mkdir(parents=True)
    state.write_text(
        json.dumps({
            "schema_version": "coragent-package-install/1",
            "current_release_id": "release-1",
            "package_root": str(release),
            "session_guard_contract": session_guard.CONTRACT,
        }) + "\n",
        encoding="utf-8",
    )
    state.chmod(0o600)
    return state


def test_guarded_installation_requires_private_bound_state(tmp_path: Path) -> None:
    state = _install_state(tmp_path)
    assert installation_is_guarded(tmp_path)
    require_guarded_installation(tmp_path)

    state.chmod(0o644)
    with pytest.raises(SessionGuardError, match="owner-only"):
        installation_is_guarded(tmp_path)


def test_legacy_standalone_layout_is_rejected(tmp_path: Path) -> None:
    release = tmp_path / "releases/release-1"
    release.mkdir(parents=True)
    (release / ".coragent-release.json").write_text("{}\n", encoding="utf-8")
    (tmp_path / "current").symlink_to("releases/release-1")
    assert not installation_is_guarded(tmp_path)
    with pytest.raises(SessionGuardError, match="upgrade is incomplete"):
        require_guarded_installation(tmp_path)


def test_guards_live_outside_retired_shared_host_state(tmp_path: Path) -> None:
    workspace = tmp_path / "workspaces/reaction-a"
    directory = acquire_directory_guard(tmp_path, workspace)
    try:
        guard_root = session_guard.guard_directory(tmp_path, workspace)
        assert guard_root.is_relative_to(Path(os.environ["XDG_RUNTIME_DIR"]))
        assert not (tmp_path / ".pi/session-host").exists()
        with pytest.raises(SessionGuardError):
            acquire_directory_guard(tmp_path, workspace, exclusive=True)
    finally:
        os.close(directory)


def test_upgrade_holds_installation_directory_lock(tmp_path: Path) -> None:
    with guard_installation_upgrade(tmp_path):
        with pytest.raises(SessionGuardError) as error:
            acquire_directory_guard(tmp_path, tmp_path)
        assert error.value.code == "session_writer_active"


def test_upgrade_does_not_create_workspace_pi_directory(tmp_path: Path) -> None:
    """Web-created ResearchMap workspaces may not have Pi state yet."""

    workspace = tmp_path / "workspaces" / "ts_001"
    initialize_workspace(workspace, "workspace_guard", "research")
    admit_research_workspace(workspace)
    pi_root = workspace / ".pi"
    assert not pi_root.exists()

    with guard_installation_upgrade(tmp_path):
        assert not pi_root.exists()


def test_upgrade_uses_persisted_external_workspace_root(tmp_path: Path) -> None:
    external_root = tmp_path / "research-projects"
    workspace = external_root / "ts_001"
    initialize_workspace(workspace, "workspace_external", "research")
    admit_research_workspace(workspace)
    control = app_paths(tmp_path).generated
    control.mkdir(parents=True)
    (control / "workspace-root.json").write_text(
        json.dumps({
            "schema_version": "coragent-workspace-root/1",
            "workspace_root": str(external_root),
        }) + "\n",
        encoding="utf-8",
    )

    with guard_installation_upgrade(tmp_path):
        assert not (workspace / ".pi").exists()

    assert not (tmp_path / "workspaces").exists()
