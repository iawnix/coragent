"""Rollback dependencies must survive installation garbage collection."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from research_agent.bootstrap import env, layout, migration


def _write(path: Path, doc: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc), encoding="utf-8")


def _release(app, name, age, *, source, lock="explicit", pi="shared"):
    agent = app.releases / name / "agent"
    package = agent / "backend/src/research_agent"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text(source)
    (agent / "environment.yml").write_text("name: host")
    (agent / "environment.lock.txt").write_text(lock)
    _write(agent / ".coragent-release.json", {
        "schema_version": "coragent-release/1",
        "python_distribution": {"payload_sha256": env.python_payload_sha256(agent)},
    })
    _write(agent / "packaging/coragent_packaging/pi/source.json", {"commit": pi})
    (app.pi_runtime / pi).mkdir(exist_ok=True)
    kernel = env.default_kernel_prefix(agent, app.env_root)
    kernel.mkdir(parents=True, exist_ok=True)
    (kernel / "marker").write_text(source)
    os.utime(agent.parent, (age, age))
    return kernel


@pytest.fixture
def installation(tmp_path):
    app = layout.paths(tmp_path / "install").initialize()
    _write(app.env_root / "installation-owner.json", {
        "install_root": str(app.root), "installation_id": app.identity,
    })
    # Rollback can leave current older than the other releases.
    current = _release(app, "live", 1, source="current")
    app.current.symlink_to("releases/live")
    manifest = app.runtime_home / "env.json"
    _write(manifest, {"kernel_env_prefix": str(current)})
    _write(app.install_state, {"current_release_id": "live", "runtime_manifest": str(manifest)})
    return app, current


@pytest.mark.parametrize("source,lock", [
    ("different", "explicit"),  # same base, different Python payload
    ("current", "other"),       # same payload, different base
    ("current", "explicit"),    # releases sharing one overlay
])
def test_gc_keeps_rollback_dependencies_and_matches_preview(installation, source, lock):
    app, live = installation
    old = _release(app, "obsolete", 2, source="old", pi="obsolete")
    rollback = _release(app, "rollback", 3, source=source, lock=lock, pi="rollback")
    extra = old.parent / "unmanaged"
    extra.mkdir()
    alias = old.parent / ("a" * 16)
    alias.symlink_to(extra)

    plan = migration.gc_installation(app.root, dry_run=True)
    assert plan["kernel_gc_skipped"] is None
    assert plan["release_kernels"] == {"live": live.name, "rollback": rollback.name}
    assert plan["removed_kernels"] == [old.name]
    assert plan["removed_releases"] == plan["removed_pi_runtimes"] == ["obsolete"]
    assert old.exists() and (app.releases / "obsolete").is_dir()

    applied = migration.gc_installation(app.root)
    for key in ("removed_releases", "removed_pi_runtimes", "removed_kernels", "release_kernels"):
        assert applied[key] == plan[key]
    assert not old.exists() and not (app.releases / "obsolete").exists()
    assert (live / "marker").read_text() == "current"
    assert (rollback / "marker").read_text() == source
    assert (app.pi_runtime / "rollback").is_dir() and (app.pi_runtime / "shared").is_dir()
    assert alias.is_symlink() and extra.exists()
    assert migration.gc_installation(app.root)["removed_kernels"] == []


def test_gc_pins_all_kept_releases_even_when_an_evicted_release_shares_a_kernel(installation):
    app, live = installation
    shared = _release(app, "old", 2, source="shared")
    _release(app, "middle", 3, source="shared")
    newer = _release(app, "latest", 4, source="new")
    result = migration.gc_installation(app.root, keep_releases=3)
    assert result["removed_releases"] == ["old"]
    assert result["removed_kernels"] == []
    assert live.is_dir() and shared.is_dir() and newer.is_dir()
    result = migration.gc_installation(app.root, keep_releases=1)
    assert set(result["removed_kernels"]) == {shared.name, newer.name}
    assert live.is_dir()


@pytest.mark.parametrize("damage", ["receipt", "payload", "spec", "lock", "owner", "runtime", "missing"])
def test_incomplete_or_conflicting_pins_keep_all_kernels(installation, damage):
    app, live = installation
    old = _release(app, "old", 2, source="old")
    rollback = _release(app, "rollback", 3, source="rollback")
    agent = app.releases / "rollback/agent"
    if damage == "receipt":
        (agent / ".coragent-release.json").unlink()
    elif damage == "payload":
        (agent / "backend/src/research_agent/__init__.py").write_text("changed")
    elif damage == "spec":
        (agent / "environment.yml").unlink()
    elif damage == "lock":
        (agent / "environment.lock.txt").write_text("changed")
    elif damage == "owner":
        _write(app.env_root / "installation-owner.json", {"install_root": "/other"})
    elif damage == "runtime":
        _write(app.runtime_home / "env.json", {"kernel_env_prefix": str(old)})
    elif damage == "missing":
        # A renamed overlay cannot be identified from the expected prefix.
        rollback = rollback.rename(rollback.with_name("b" * 16))
    for dry_run in (True, False):
        result = migration.gc_installation(app.root, dry_run=dry_run)
        assert result["removed_kernels"] == [] and result["kernel_gc_skipped"]
        assert live.is_dir() and rollback.is_dir() and old.is_dir()


def test_gc_checks_all_pins_before_deleting_any_release(installation):
    app, _ = installation
    old = _release(app, "old", 2, source="old")
    _write(app.releases / "live/agent/packaging/coragent_packaging/pi/source.json", {})
    with pytest.raises(ValueError, match="invalid Pi pin"):
        migration.gc_installation(app.root, keep_releases=1)
    assert old.exists() and (app.releases / "old").exists()


def test_gc_rejects_conflicting_release_selection(installation):
    app, live = installation
    other = _release(app, "other", 2, source="other")
    _write(app.install_state, {"current_release_id": "other"})
    with pytest.raises(ValueError, match="disagree"):
        migration.gc_installation(app.root, keep_releases=1)
    assert live.is_dir() and other.is_dir() and (app.releases / "other").is_dir()


def test_gc_does_not_traverse_redirected_kernel_store(installation):
    app, live = installation
    store = live.parent
    moved = store.rename(store.with_name("redirected"))
    store.symlink_to(moved)
    with pytest.raises(ValueError, match="symbolic link"):
        migration.gc_installation(app.root)
    assert (moved / live.name / "marker").is_file()


@pytest.mark.parametrize("damage", ["truncated", "encoding", "permission"])
def test_owner_read_failure_skips_only_kernel_gc(installation, monkeypatch, damage):
    app, live = installation
    old = _release(app, "old", 2, source="old", pi="old")
    owner = app.env_root / "installation-owner.json"
    if damage == "permission":
        original = Path.read_text

        def read_text(path, *args, **kwargs):
            if path == owner:
                raise PermissionError("unreadable owner")
            return original(path, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", read_text)
    else:
        owner.write_bytes(b"{" if damage == "truncated" else b"\xff")

    for dry_run in (True, False):
        plan = migration.gc_installation(app.root, keep_releases=1, dry_run=dry_run)
        assert plan["removed_kernels"] == []
        assert "installation-owner.json" in plan["kernel_gc_skipped"]
        assert live.is_dir() and old.is_dir()
        assert plan["removed_releases"] == plan["removed_pi_runtimes"] == ["old"]
        assert (app.releases / "old").exists() == dry_run
        assert (app.pi_runtime / "old").exists() == dry_run


@pytest.mark.parametrize("target", ["receipt", "state_dir", "owner", "owner_dir",
                                    "default_store", "env_store", "configured_store"])
def test_gc_rejects_redirected_paths_before_cleanup(installation, monkeypatch, target):
    app, live = installation
    old = _release(app, "old", 2, source="old", pi="old")
    if target == "receipt":
        path = app.install_state
    elif target == "state_dir":
        path = app.install_state.parent
    elif target in ("owner", "owner_dir"):
        path = app.env_root / "installation-owner.json"
    elif target == "env_store":
        path = app.env_root
    else:
        # Exercise the default and configured sources independently of the
        # autouse fixture's isolated CORAGENT_HOST_ENV_ROOT override.
        path = app.root / "host-envs"
        if target == "default_store":
            monkeypatch.delenv("CORAGENT_HOST_ENV_ROOT")
        else:
            app.configuration.update(runtime={"env_root": str(path)})
        path.symlink_to(live.parent.parent)
    if target == "owner_dir":
        path.unlink()
        path.mkdir()
    elif target not in ("default_store", "configured_store"):
        moved = path.rename(path.with_name("redirected"))
        path.symlink_to(moved)

    for dry_run in (True, False):
        with pytest.raises(ValueError, match="symbolic link|regular file"):
            migration.gc_installation(app.root, keep_releases=1, dry_run=dry_run)
        assert old.exists() and (app.releases / "old").exists() and (app.pi_runtime / "old").exists()


@pytest.mark.parametrize("kind", ["file", "directory"])
def test_gc_rejects_nonlink_current(installation, kind):
    app, _ = installation
    app.current.unlink()
    if kind == "file":
        app.current.touch()
    else:
        app.current.mkdir()
    with pytest.raises(ValueError, match="current must be a symbolic link"):
        migration.gc_installation(app.root)


@pytest.mark.parametrize("release_id", [None, False, 42, "", "  "])
def test_gc_rejects_invalid_recorded_release(installation, release_id):
    app, _ = installation
    _write(app.install_state, {"current_release_id": release_id})
    with pytest.raises(ValueError, match="current_release_id"):
        migration.gc_installation(app.root, dry_run=True)


def test_gc_reports_each_incomplete_release(installation):
    app, _ = installation
    _release(app, "rollback", 2, source="prior")
    for name in ("live", "rollback"):
        (app.releases / name / "agent/.coragent-release.json").unlink()
    result = migration.gc_installation(app.root, dry_run=True)
    for name in ("live", "rollback"):
        assert f"cannot identify kernel for {name}:" in result["kernel_gc_skipped"]
    assert not result["removed_kernels"]
