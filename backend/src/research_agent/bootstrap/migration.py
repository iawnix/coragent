"""Installation backup, path-rebind migration, and garbage collection (stdlib)."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import sys
import tempfile

from research_agent.bootstrap import env
from research_agent.bootstrap.installation_maintenance import InstallationMaintenance
from research_agent.bootstrap.layout import SCHEMA, paths as app_paths
from research_agent.configuration.configuration import atomic_write
from research_agent.foundation.path_safety import physical_path


BACKUP_SCHEMA = "coragent-backup/1"


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return "sha256:" + digest.hexdigest()


def _copy_private(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{destination.name}.", dir=destination.parent)
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        shutil.copyfile(source, tmp_path)
        tmp_path.chmod(0o600)
        os.replace(tmp_path, destination)
    finally:
        tmp_path.unlink(missing_ok=True)


def _sqlite_online_backup(source: Path, destination: Path) -> None:
    """Safely snapshot a WAL-mode SQLite database using SQLite's online backup API."""
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{destination.name}.", dir=destination.parent)
    os.close(fd)
    tmp_path = Path(tmp_name)
    tmp_path.chmod(0o600)
    try:
        src = sqlite3.connect(str(source), timeout=15)
        try:
            dst = sqlite3.connect(str(tmp_path))
            try:
                src.backup(dst)
                dst.commit()
            finally:
                dst.close()
        finally:
            src.close()
        tmp_path.chmod(0o600)
        os.replace(tmp_path, destination)
    finally:
        tmp_path.unlink(missing_ok=True)


def _remove_readonly_tree(path: Path) -> int:
    """Remove a directory tree that may contain read-only (0400/0500) release files, returning reclaimed bytes."""
    reclaimed = 0
    if not path.exists() and not path.is_symlink():
        return 0
    if path.is_symlink() or path.is_file():
        try:
            reclaimed = path.lstat().st_size
            path.unlink()
        except FileNotFoundError:
            return 0
        return reclaimed
    for current, dirs, files in os.walk(path, topdown=False, followlinks=False):
        current_path = Path(current)
        current_path.chmod(0o700)
        for name in files:
            target = current_path / name
            try:
                reclaimed += target.lstat().st_size
                if not target.is_symlink():
                    target.chmod(0o600)
                target.unlink()
            except FileNotFoundError:
                pass
        for name in dirs:
            target = current_path / name
            try:
                if target.is_symlink():
                    target.unlink()
                else:
                    target.chmod(0o700)
                    target.rmdir()
            except FileNotFoundError:
                pass
    try:
        path.rmdir()
    except FileNotFoundError:
        pass
    if path.exists() or path.is_symlink():
        raise OSError(f"failed to remove directory tree: {path}")
    return reclaimed


def backup_installation(
    install_root: str | Path,
    *,
    output_dir: str | Path | None = None,
    include_workspaces: bool = True,
) -> dict[str, object]:
    """Create a consistent backup of config, credentials, SQLite sessions, and workspace metadata."""
    layout = app_paths(install_root)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    if output_dir is None:
        layout.backups.mkdir(parents=True, exist_ok=True, mode=0o700)
        destination = layout.backups / f"backup-{stamp}"
    else:
        destination = Path(output_dir).expanduser().resolve()
    if destination.exists():
        raise ValueError(f"backup destination already exists: {destination}")
    destination.mkdir(parents=True, mode=0o700)

    files_manifest: list[dict[str, object]] = []
    sessions_backed_up: list[dict[str, str]] = []

    def record_file(src: Path, rel: str) -> None:
        if not src.is_file() or src.is_symlink():
            return
        dst = destination / rel
        _copy_private(src, dst)
        files_manifest.append({"path": rel, "sha256": _sha256_file(dst), "size_bytes": dst.stat().st_size})

    record_file(layout.config_file, "config/config.toml")
    record_file(layout.credentials, "config/credentials.json")
    if layout.execution_dir.is_dir() and not layout.execution_dir.is_symlink():
        for dropin in sorted(layout.execution_dir.glob("*.toml")):
            record_file(dropin, f"config/execution.d/{dropin.name}")
    record_file(layout.marker, "state/installation/installation.json")
    record_file(layout.state / "installation/resources.json", "state/installation/resources.json")
    record_file(layout.pi_config / "settings.json", "state/pi/agent/settings.json")
    for host_name in ("server-id", "link.json", "host.token"):
        record_file(layout.host_state / host_name, f"state/host/{host_name}")

    if layout.plugins.is_dir() and not layout.plugins.is_symlink():
        for item in sorted(layout.plugins.rglob("*")):
            if not item.is_file() or item.is_symlink():
                continue
            rel_parts = item.relative_to(layout.plugins).parts
            if any(part == "__pycache__" or part.startswith(".stage-") for part in rel_parts):
                continue
            if item.suffix in {".pyc", ".pyo"}:
                continue
            record_file(item, "plugins/" + item.relative_to(layout.plugins).as_posix())

    if layout.sessions.is_dir():
        for ws_dir in sorted(layout.sessions.iterdir()):
            if not ws_dir.is_dir() or ws_dir.is_symlink():
                continue
            for sess_dir in sorted(ws_dir.iterdir()):
                if not sess_dir.is_dir() or sess_dir.is_symlink():
                    continue
                rel_prefix = f"state/pi/sessions/{ws_dir.name}/{sess_dir.name}"
                for sidecar in ("meta.json", "extensions.json", "extension-capabilities.json"):
                    sidecar_path = sess_dir / sidecar
                    if sidecar_path.is_file() and not sidecar_path.is_symlink():
                        record_file(sidecar_path, f"{rel_prefix}/{sidecar}")
                db = sess_dir / "session.sqlite"
                if db.is_file() and not db.is_symlink():
                    dst_db = destination / f"{rel_prefix}/session.sqlite"
                    _sqlite_online_backup(db, dst_db)
                    files_manifest.append({
                        "path": f"{rel_prefix}/session.sqlite",
                        "sha256": _sha256_file(dst_db),
                        "size_bytes": dst_db.stat().st_size,
                    })
                    sessions_backed_up.append({"workspace_id": ws_dir.name, "session_id": sess_dir.name})

    workspaces_backed_up: list[str] = []
    if include_workspaces and layout.workspace_root.is_dir():
        catalog_file = layout.workspace_root / ".coragent-catalog/workspaces.json"
        record_file(catalog_file, "workspaces/.coragent-catalog/workspaces.json")
        for ws_dir in sorted(layout.workspace_root.iterdir()):
            if not ws_dir.is_dir() or ws_dir.is_symlink() or ws_dir.name.startswith("."):
                continue
            manifest_file = ws_dir / "workspace_manifest.json"
            if manifest_file.is_file() and not manifest_file.is_symlink():
                record_file(manifest_file, f"workspaces/{ws_dir.name}/workspace_manifest.json")
                workspaces_backed_up.append(ws_dir.name)
            for subdir_name in ("research", "operations"):
                subdir = ws_dir / subdir_name
                if not subdir.is_dir() or subdir.is_symlink():
                    continue
                for item in sorted(subdir.rglob("*")):
                    if not item.is_file() or item.is_symlink():
                        continue
                    rel = f"workspaces/{ws_dir.name}/{item.relative_to(ws_dir).as_posix()}"
                    record_file(item, rel)

    manifest = {
        "schema_version": BACKUP_SCHEMA,
        "created_at_utc": datetime.now(timezone.utc).isoformat(),
        "source_paths": {
            "software_root": str(layout.root),
            "state_root": str(layout.state),
            "workspace_root": str(layout.workspace_root),
            "config_file": str(layout.config_file),
        },
        "sessions": sessions_backed_up,
        "workspaces": workspaces_backed_up,
        "files": files_manifest,
    }
    atomic_write(destination / "backup-manifest.json", json.dumps(manifest, indent=2, sort_keys=True) + "\n")
    return {
        "ok": True,
        "backup_dir": str(destination),
        "sessions_count": len(sessions_backed_up),
        "workspaces_count": len(workspaces_backed_up),
        "files_count": len(files_manifest),
    }


def _rewrite_path_string(value: str, old_cwd: str, new_cwd: str) -> str:
    if value == old_cwd:
        return new_cwd
    if value.startswith(old_cwd + "/"):
        return new_cwd + value[len(old_cwd):]
    return value


def _rewrite_json_paths(value: object, old_cwd: str, new_cwd: str, *, key_name: str | None = None) -> tuple[object, bool]:
    # Never rewrite free-form conversation message text.
    if key_name in {"content", "text", "prompt", "message", "messages", "reasoning", "thinking"}:
        return value, False
    if isinstance(value, str):
        updated = _rewrite_path_string(value, old_cwd, new_cwd)
        return updated, updated != value
    if isinstance(value, list):
        changed = False
        result = []
        for item in value:
            new_item, item_changed = _rewrite_json_paths(item, old_cwd, new_cwd)
            result.append(new_item)
            changed = changed or item_changed
        return (result if changed else value), changed
    if isinstance(value, dict):
        changed = False
        result = {}
        for key, item in value.items():
            new_item, item_changed = _rewrite_json_paths(item, old_cwd, new_cwd, key_name=str(key).lower())
            result[key] = new_item
            changed = changed or item_changed
        return (result if changed else value), changed
    return value, False


def _rebind_sqlite_cwd(db_path: Path, old_cwd: str, new_cwd: str, *, dry_run: bool) -> int:
    """Update persisted workspace cwd strings inside a Pi 1.4 durable SQLite database."""
    if not db_path.is_file() or db_path.is_symlink() or old_cwd == new_cwd:
        return 0
    old_prefix = old_cwd.rstrip("/") or "/"
    new_prefix = new_cwd.rstrip("/") or "/"
    conn = sqlite3.connect(str(db_path), timeout=15)
    updated_rows = 0
    try:
        tables = [row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        updates: list[tuple[str, str, list[tuple[int, str]]]] = []
        for table in tables:
            columns = [row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')]
            text_cols = [col for col in columns if col.lower() in {"cwd", "data", "payload", "value", "doc", "json", "state", "meta"}]
            if not text_cols:
                continue
            for col in text_cols:
                rows = conn.execute(
                    f'SELECT rowid, "{col}" FROM "{table}" WHERE typeof("{col}") = "text" AND instr("{col}", ?) > 0',
                    (old_prefix,),
                ).fetchall()
                replaced: list[tuple[int, str]] = []
                for rowid, text in rows:
                    if col.lower() == "cwd":
                        new_text = _rewrite_path_string(text, old_prefix, new_prefix)
                    else:
                        try:
                            parsed = json.loads(text)
                        except ValueError:
                            new_text = _rewrite_path_string(text, old_prefix, new_prefix)
                        else:
                            rewritten, changed = _rewrite_json_paths(parsed, old_prefix, new_prefix)
                            new_text = json.dumps(rewritten, ensure_ascii=False) if changed else text
                    if new_text != text:
                        replaced.append((rowid, new_text))
                if replaced:
                    updates.append((table, col, replaced))
                    updated_rows += len(replaced)
        if updates and not dry_run:
            backup = db_path.with_name(db_path.name + ".pre-rebind")
            if not backup.exists():
                _sqlite_online_backup(db_path, backup)
            with conn:
                for table, col, replaced in updates:
                    for rowid, new_text in replaced:
                        conn.execute(f'UPDATE "{table}" SET "{col}" = ? WHERE rowid = ?', (new_text, rowid))
    finally:
        conn.close()
    return updated_rows


def _canonical_json_sha256(value: dict[str, object]) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def _rebind_session_plugins(
    sess_dir: Path,
    old_plugins_root: Path,
    new_plugins_root: Path,
    *,
    dry_run: bool,
) -> list[str]:
    ext_path = sess_dir / "extensions.json"
    if not ext_path.is_file() or ext_path.is_symlink() or old_plugins_root == new_plugins_root:
        return []
    from research_agent.foundation.plugin_sessions import _digest as binding_digest, read_binding
    from research_agent.foundation.plugins import verify_plugin

    binding = read_binding(ext_path)
    old_prefix = str(old_plugins_root).rstrip("/") or "/"
    new_prefix = str(new_plugins_root).rstrip("/") or "/"
    updated_plugins: list[dict[str, str]] = []
    changed = False
    for row in binding["plugins"]:
        rewritten_root = _rewrite_path_string(row["root"], old_prefix, new_prefix)
        if rewritten_root != row["root"]:
            changed = True
            verified = verify_plugin(Path(rewritten_root))
            if verified["id"] != row["id"] or verified["digest"] != row["digest"]:
                raise ValueError(f"rebound plugin revision mismatch for {row['id']}: {rewritten_root}")
        updated_plugins.append({**row, "root": rewritten_root})
    if not changed:
        return []

    old_ext_digest = binding["digest"]
    new_body = {k: v for k, v in binding.items() if k != "digest"}
    new_body["plugins"] = updated_plugins
    new_ext_digest = binding_digest(new_body)
    new_binding = {**new_body, "digest": new_ext_digest}
    notes = [f"{ext_path}: {old_prefix} -> {new_prefix}"]

    cap_path = sess_dir / "extension-capabilities.json"
    new_cap_record = None
    if cap_path.is_file() and not cap_path.is_symlink():
        cap_doc = json.loads(cap_path.read_text(encoding="utf-8"))
        if not isinstance(cap_doc, dict) or not isinstance(cap_doc.get("digest"), str):
            raise ValueError(f"invalid session capability binding: {cap_path}")
        surface = {k: v for k, v in cap_doc.items() if k != "digest"}
        if _canonical_json_sha256(surface) != cap_doc["digest"]:
            raise ValueError(f"session capability binding digest mismatch: {cap_path}")
        if surface.get("binding_digest") == old_ext_digest:
            surface["binding_digest"] = new_ext_digest
            new_cap_record = {**surface, "digest": _canonical_json_sha256(surface)}
            notes.append(f"{cap_path}: binding_digest updated")

    if not dry_run:
        atomic_write(ext_path, json.dumps(new_binding, sort_keys=True) + "\n")
        if new_cap_record is not None:
            atomic_write(
                cap_path,
                json.dumps(new_cap_record, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n",
            )
    return notes


def rebind_installation(
    install_root: str | Path,
    *,
    new_workspace_root: str | Path | None = None,
    old_workspace_root: str | Path | None = None,
    old_install_root: str | Path | None = None,
    dry_run: bool = False,
) -> dict[str, object]:
    """Rebind installation metadata, workspace manifests, catalog, and Pi sessions to new paths."""
    layout = app_paths(install_root, allow_moved=True)
    if layout._moved_from is not None:
        if old_install_root is not None and Path(old_install_root).expanduser().resolve() != layout._moved_from:
            raise ValueError("installation locator does not match --old-install-root")
        old_install_root = layout._moved_from
    maintenance = None if dry_run else InstallationMaintenance(
        layout.root, state_root=layout.state, prior_root=old_install_root
    ).acquire(defer=True)
    try:
        if maintenance is not None and maintenance.repairing:
            raise RuntimeError("installation_maintenance_required: finish or repair the installation before rebinding")
        return _rebind_installation_unlocked(
            layout,
            new_workspace_root=new_workspace_root,
            old_workspace_root=old_workspace_root,
            old_install_root=old_install_root,
            dry_run=dry_run,
        )
    finally:
        if maintenance is not None:
            maintenance.close()


def _rebind_installation_unlocked(
    layout,
    *,
    new_workspace_root: str | Path | None = None,
    old_workspace_root: str | Path | None = None,
    old_install_root: str | Path | None = None,
    dry_run: bool = False,
) -> dict[str, object]:
    doc = layout.configuration.read(required=False)
    existing_marker_doc = json.loads(layout.marker.read_text(encoding="utf-8")) if layout.marker.is_file() and not layout.marker.is_symlink() else {}
    prior_install_root = (
        Path(old_install_root).expanduser().resolve()
        if old_install_root
        else Path(
            doc.get("paths", {}).get("software_root")
            or existing_marker_doc.get("install_root")
            or layout.root
        ).expanduser().resolve()
    )
    prior_ws_root = (
        Path(old_workspace_root).expanduser().resolve()
        if old_workspace_root
        else Path(doc.get("paths", {}).get("workspace_root") or layout.workspace_root).expanduser().resolve()
    )
    target_ws_root = (
        Path(new_workspace_root).expanduser().resolve()
        if new_workspace_root
        else layout.workspace_root.resolve()
    )
    changes: dict[str, list[str]] = {
        "manifests": [],
        "catalog": [],
        "sessions_meta": [],
        "sessions_sqlite": [],
        "sessions_plugins": [],
        "config": [],
    }
    workspace_map: dict[str, tuple[str, str]] = {}

    if target_ws_root.is_dir():
        for ws_dir in sorted(target_ws_root.iterdir()):
            if not ws_dir.is_dir() or ws_dir.is_symlink() or ws_dir.name.startswith("."):
                continue
            manifest_path = ws_dir / "workspace_manifest.json"
            if not manifest_path.is_file() or manifest_path.is_symlink():
                continue
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            old_path = manifest.get("workspace_root")
            new_path = str(ws_dir.resolve())
            if isinstance(old_path, str):
                workspace_map[ws_dir.name] = (old_path, new_path)
            if old_path != new_path:
                changes["manifests"].append(f"{manifest_path}: {old_path} -> {new_path}")
                if not dry_run:
                    manifest["workspace_root"] = new_path
                    atomic_write(manifest_path, json.dumps(manifest, indent=2, sort_keys=True) + "\n")

        catalog_path = target_ws_root / ".coragent-catalog/workspaces.json"
        if catalog_path.is_file() and not catalog_path.is_symlink():
            catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
            catalog_dirty = False
            raw_workspaces = catalog.get("workspaces") if isinstance(catalog, dict) else None
            entries = raw_workspaces.values() if isinstance(raw_workspaces, dict) else ()
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                ws_id = entry.get("workspace_id")
                src = entry.get("source_root")
                if not isinstance(src, str):
                    continue
                candidate = None
                if ws_id in workspace_map:
                    candidate = workspace_map[ws_id][1]
                elif src == str(prior_ws_root) or src.startswith(str(prior_ws_root) + "/"):
                    suffix = src.removeprefix(str(prior_ws_root)).lstrip("/")
                    candidate = str((target_ws_root / suffix).resolve())
                if candidate and candidate != src:
                    changes["catalog"].append(f"{ws_id}: {src} -> {candidate}")
                    entry["source_root"] = candidate
                    catalog_dirty = True
            if catalog_dirty and not dry_run:
                atomic_write(catalog_path, json.dumps(catalog, indent=2, sort_keys=True) + "\n")

    if layout.sessions.is_dir():
        for ws_dir in sorted(layout.sessions.iterdir()):
            if not ws_dir.is_dir() or ws_dir.is_symlink():
                continue
            for sess_dir in sorted(ws_dir.iterdir()):
                if not sess_dir.is_dir() or sess_dir.is_symlink():
                    continue
                changes["sessions_plugins"].extend(
                    _rebind_session_plugins(
                        sess_dir,
                        (prior_install_root / "plugins").resolve(),
                        layout.plugins.resolve(),
                        dry_run=dry_run,
                    )
                )
                meta_path = sess_dir / "meta.json"
                if not meta_path.is_file() or meta_path.is_symlink():
                    continue
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                old_cwd = meta.get("cwd")
                if not isinstance(old_cwd, str):
                    continue
                new_cwd = None
                if ws_dir.name in workspace_map:
                    new_cwd = workspace_map[ws_dir.name][1]
                elif old_cwd == str(prior_ws_root) or old_cwd.startswith(str(prior_ws_root) + "/"):
                    suffix = old_cwd.removeprefix(str(prior_ws_root)).lstrip("/")
                    new_cwd = str((target_ws_root / suffix).resolve())
                if new_cwd and new_cwd != old_cwd:
                    changes["sessions_meta"].append(f"{meta_path}: {old_cwd} -> {new_cwd}")
                    if not dry_run:
                        meta["cwd"] = new_cwd
                        atomic_write(meta_path, json.dumps(meta) + "\n")
                    db_path = sess_dir / "session.sqlite"
                    rows_updated = _rebind_sqlite_cwd(db_path, old_cwd, new_cwd, dry_run=dry_run)
                    if rows_updated:
                        changes["sessions_sqlite"].append(f"{db_path}: {rows_updated} row(s)")

    # Rebind installation locator, marker, and config.toml paths.
    locator_payload = {
        "schema_version": SCHEMA,
        "install_root": str(layout.root),
        "config_file": str(layout.config_file),
        "state_root": str(layout.state),
    }
    if (
        doc.get("paths", {}).get("workspace_root") != str(target_ws_root)
        or doc.get("paths", {}).get("software_root") != str(layout.root)
        or doc.get("paths", {}).get("state_root") != str(layout.state)
    ):
        changes["config"].append(f"{layout.config_file}: paths -> software={layout.root}, workspace={target_ws_root}")
        if not dry_run:
            doc.setdefault("paths", {})
            doc["paths"]["software_root"] = str(layout.root)
            doc["paths"]["state_root"] = str(layout.state)
            doc["paths"]["workspace_root"] = str(target_ws_root)
            layout.configuration.write(doc)
    if not dry_run:
        atomic_write(layout.locator, json.dumps(locator_payload, indent=2) + "\n")
        existing_marker = json.loads(layout.marker.read_text(encoding="utf-8")) if layout.marker.is_file() else {}
        existing_marker.update({
            **locator_payload,
            "installation_id": existing_marker.get("installation_id") or layout.identity,
            "env_root": str(layout.env_root),
            "workspace_root": str(target_ws_root),
        })
        atomic_write(layout.marker, json.dumps(existing_marker, indent=2) + "\n")

    return {
        "ok": True,
        "dry_run": dry_run,
        "old_workspace_root": str(prior_ws_root),
        "new_workspace_root": str(target_ws_root),
        "changes": changes,
    }


def gc_installation(
    install_root: str | Path,
    *,
    keep_releases: int = 2,
    dry_run: bool = False,
) -> dict[str, object]:
    """Remove unreferenced old releases, Pi runtimes, and Python kernel overlays."""
    if keep_releases < 1:
        raise ValueError("keep_releases must be >= 1")
    layout = app_paths(install_root)
    maintenance = None if dry_run else InstallationMaintenance(layout.root).acquire(defer=True)
    try:
        if maintenance is not None and maintenance.repairing:
            raise RuntimeError("installation_maintenance_required: finish or repair the installation before running gc")
        return _gc_installation_locked(layout, keep_releases=keep_releases, dry_run=dry_run)
    finally:
        if maintenance is not None:
            maintenance.close()


def _release_kernel(agent: Path, store: Path) -> Path:
    """Reproduce the installer identity without executing code from the release."""
    receipt = physical_path(agent / ".coragent-release.json", regular_file=True)
    doc = json.loads(receipt.read_text(encoding="utf-8"))
    dist = doc.get("python_distribution") if isinstance(doc, dict) else None
    if not isinstance(dist, dict) or doc.get("schema_version") != "coragent-release/1":
        raise ValueError(f"invalid release metadata: {receipt}")
    for path in (env.environment_spec_path(agent), env.environment_lock_path(agent)):
        physical_path(path, regular_file=True, must_exist=True)
    payload = env.python_payload_sha256(agent)
    if dist.get("payload_sha256") != payload:
        raise ValueError(f"Python payload disagrees with release metadata: {receipt}")
    prefix = env.default_kernel_prefix(agent, store, payload_sha256=payload)
    return physical_path(prefix, directory=True, must_exist=True)


def _gc_installation_locked(
    layout,
    *,
    keep_releases: int = 2,
    dry_run: bool = False,
) -> dict[str, object]:
    releases = physical_path(layout.releases, directory=True)
    pi_root = physical_path(layout.pi_runtime, directory=True)
    store = layout.resolve_env_root(require_physical=True)
    kernels_dir = physical_path(store / env.KERNEL_ENV_DIRECTORY, directory=True)
    active_release = None
    active_kernel = None
    if layout.current.is_symlink():
        current = layout.current.resolve(strict=True)
        if current.parent != releases or not current.is_dir():
            raise ValueError("current must select one direct release")
        active_release = current.name
    elif layout.current.exists():
        raise ValueError("current must be a symbolic link")

    install_state = physical_path(layout.install_state, regular_file=True)
    if install_state.is_file():
        state = json.loads(install_state.read_text(encoding="utf-8"))
        if not isinstance(state, dict):
            raise ValueError(f"invalid installation state file: {install_state}")
        if "current_release_id" in state:
            recorded = state["current_release_id"]
            if not isinstance(recorded, str) or not recorded.strip():
                raise ValueError(f"invalid current_release_id in {install_state}")
            if active_release and recorded != active_release:
                raise ValueError("current and installation receipt disagree")
            active_release = recorded
        manifest_path = state.get("runtime_manifest")
        if isinstance(manifest_path, str):
            manifest = physical_path(manifest_path, regular_file=True, must_exist=True)
            env_doc = json.loads(manifest.read_text(encoding="utf-8"))
            if not isinstance(env_doc, dict):
                raise ValueError(f"invalid runtime manifest: {manifest}")
            kernel = env_doc.get("kernel_env_prefix")
            if isinstance(kernel, str):
                active_kernel = Path(kernel)

    # Plan all three removals before mutating any tree, even when the active
    # release sorts after a deletion candidate.
    candidates = sorted(
        (p for p in releases.iterdir() if p.is_dir() and not p.is_symlink() and not p.name.startswith(".")),
        key=lambda p: (p.stat().st_mtime_ns, p.name), reverse=True,
    ) if releases.is_dir() else []
    if active_release and active_release not in {p.name for p in candidates}:
        raise ValueError("active release is missing from the release store")
    kept_releases = {active_release} if active_release else set()
    for rel in candidates:
        if len(kept_releases) < keep_releases:
            kept_releases.add(rel.name)

    pi_pins = set()
    pi_pins_complete = True
    kernel_pins: dict[str, str] = {}
    kernel_issues: list[str] = []
    for name in sorted(kept_releases):
        agent = releases / name / "agent"
        pin_file = physical_path(agent / "packaging/coragent_packaging/pi/source.json", regular_file=True)
        if pin_file.is_file():
            pin_doc = json.loads(pin_file.read_text(encoding="utf-8"))
            commit = pin_doc.get("commit") if isinstance(pin_doc, dict) else None
            if not isinstance(commit, str) or not commit:
                raise ValueError(f"invalid Pi pin file: {pin_file}")
            pi_pins.add(commit)
        else:
            pi_pins_complete = False
        try:
            kernel_pins[name] = _release_kernel(agent, store).name
        except (OSError, ValueError, env.RuntimeEnvironmentError) as exc:
            # A legacy or damaged release cannot establish which overlay is safe to drop.
            kernel_issues.append(f"cannot identify kernel for {name}: {exc}")

    if not kernel_issues:
        if not active_release or active_kernel != kernels_dir / kernel_pins[active_release]:
            kernel_issues.append("active runtime manifest missing or inconsistent with selected release")
        else:
            owner = physical_path(store / "installation-owner.json", regular_file=True)
            try:
                record = json.loads(owner.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                kernel_issues.append(f"cannot read {owner.name}: {exc}")
            else:
                if (not isinstance(record, dict) or record.get("install_root") != str(layout.root)
                        or record.get("installation_id") != layout.identity):
                    kernel_issues.append("cannot confirm Host environment store ownership")

    old_releases = [p for p in candidates if p.name not in kept_releases]
    old_pi = []
    if pi_root.is_dir() and pi_pins_complete and pi_pins:
        old_pi = [p for p in sorted(pi_root.iterdir()) if p.is_dir() and not p.is_symlink()
                  and not p.name.startswith(".") and p.name not in pi_pins]
    old_kernels = []
    if kernels_dir.is_dir() and not kernel_issues:
        old_kernels = [p for p in sorted(kernels_dir.iterdir()) if p.is_dir() and not p.is_symlink()
                       and re.fullmatch(r"[0-9a-f]{16}", p.name) and p.name not in kernel_pins.values()]

    reclaimed_bytes = 0
    if not dry_run:
        for path in (*old_releases, *old_pi, *old_kernels):
            reclaimed_bytes += _remove_readonly_tree(path)

    return {
        "ok": True,
        "dry_run": dry_run,
        "kept_releases": sorted(kept_releases),
        "release_kernels": kernel_pins,
        "kernel_gc_skipped": "\n".join(kernel_issues) or None,
        "removed_releases": [p.name for p in old_releases],
        "removed_pi_runtimes": [p.name for p in old_pi],
        "removed_kernels": [p.name for p in old_kernels],
        "reclaimed_bytes": reclaimed_bytes,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="coragent-migration", description="Backup, rebind, and GC a CoRAgent installation.")
    parser.add_argument("--install-root", required=True)
    sub = parser.add_subparsers(dest="command", required=True)

    bkp = sub.add_parser("backup", help="Create a consistent SQLite + config + workspace backup.")
    bkp.add_argument("--output", help="Output backup directory (defaults under backups/).")
    bkp.add_argument("--without-workspaces", action="store_true")

    reb = sub.add_parser("rebind", help="Rebind workspace manifests, catalog, and Pi 1.4 sessions to moved paths.")
    reb.add_argument("--workspace-root", help="New workspace root path.")
    reb.add_argument("--old-workspace-root", help="Previous workspace root path (optional).")
    reb.add_argument("--old-install-root", help="Previous installation software root path (optional).")
    reb.add_argument("--dry-run", action="store_true")

    gc_cmd = sub.add_parser("gc", help="Remove unreferenced old releases, Pi runtimes, and kernel overlays.")
    gc_cmd.add_argument("--keep-releases", type=int, default=2)
    gc_cmd.add_argument("--dry-run", action="store_true")

    args = parser.parse_args(argv)
    try:
        if args.command == "backup":
            result = backup_installation(args.install_root, output_dir=args.output, include_workspaces=not args.without_workspaces)
        elif args.command == "rebind":
            result = rebind_installation(
                args.install_root,
                new_workspace_root=args.workspace_root,
                old_workspace_root=args.old_workspace_root,
                old_install_root=args.old_install_root,
                dry_run=args.dry_run,
            )
        else:
            result = gc_installation(args.install_root, keep_releases=args.keep_releases, dry_run=args.dry_run)
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
