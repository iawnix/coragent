"""Canonical evidence payload adapter backed by ``artifact-store``."""
from __future__ import annotations

import hashlib
import json
import os
import stat
from pathlib import Path
from typing import Any

from research_agent.artifacts import PayloadStore
from research_agent.foundation.path_safety import has_symlink_component, lexical_path, path_has_symlink


def _root(params: dict[str, Any]) -> Path:
    value = params.get("workspace_root")
    if not isinstance(value, str) or not value:
        raise ValueError("workspace root is required")
    root = lexical_path(value)
    if path_has_symlink(root):
        raise ValueError("workspace_root_symlink")
    manifest = root / "workspace_manifest.json"
    if manifest.exists():
        from research_agent.research.workspace import validate_workspace_manifest
        from research_agent.foundation.transactions import TransactionCoordinator, read_json
        with TransactionCoordinator(root).locked():
            validate_workspace_manifest(read_json(manifest), root, require_ready=True, validate_documents=False)
    return root


def _store(root: Path) -> PayloadStore:
    return PayloadStore(root / "artifacts")


def dispatch(operation: str, params: dict[str, Any]) -> dict[str, Any]:
    from research_agent.foundation.transactions import workspace_transaction
    return workspace_transaction("material." + operation)(_dispatch)(params.get("workspace_root"), {"operation": operation, "params": params})


def _dispatch(root, request):
    operation, params = request["operation"], request["params"]
    from .api import validate_command_params
    validate_command_params("artifact_" + operation, params, transport_fields=("workspace_root",))
    root = _root(params); store = _store(root)
    supplied = params.get("artifact_id")
    if operation in {"create", "register"}:
        job_id = params.get("job_id")
        if job_id:
            from .execution import _receipt
            job = _receipt(root, {"job_id": job_id})
        provenance = {"job_id": job_id, **(job.metadata.get("research_binding", {}) if job_id else {})}
        input_artifact_ids = []
        if job_id:
            spec = json.loads((Path(job.cwd) / "spec.json").read_text())
            if spec.get("metadata", {}).get("input_evidence_basis"):
                input_artifact_ids = list(spec["metadata"]["input_artifact_ids"])
                provenance["derivation_executed"] = True
        if operation == "register":
            raw_path = Path(params["path"]).expanduser()
            candidate = lexical_path(raw_path if raw_path.is_absolute() else root / raw_path)
            if has_symlink_component(root, candidate):
                raise ValueError("artifact path contains a symbolic link or escapes workspace")
            path = candidate.resolve()
            if not path.is_relative_to(root.resolve()): raise ValueError("artifact path escapes workspace")
            try:
                fd = os.open(
                    candidate,
                    os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0),
                )
            except FileNotFoundError as exc:
                raise FileNotFoundError(f"artifact source missing: {candidate}") from exc
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode):
                    raise ValueError("artifact source must be a regular file")
                if hasattr(os, "set_blocking"):
                    os.set_blocking(fd, True)
                if job_id:
                    job_root = lexical_path(job.cwd)
                    if has_symlink_component(job_root, candidate) or not path.is_relative_to(job_root.resolve()):
                        raise ValueError("artifact_source_mismatch: raw Job output must be collected from its own directory")
                    from research_agent.jobs.outputs import collect_outputs
                    spec = json.loads((job_root / 'spec.json').read_text())
                    outputs, _ = collect_outputs(job_root, spec.get('outputs', []))
                    allowed = {lexical_path(job_root / item['path']) for item in outputs if item.get('exists')}
                    for name in ('stdout.log', 'stderr.log'):
                        log_path = lexical_path(job_root / 'logs' / name)
                        if not has_symlink_component(job_root, log_path) and log_path.exists() and stat.S_ISREG(log_path.lstat().st_mode):
                            allowed.add(log_path)
                    if candidate not in allowed:
                        raise ValueError("artifact_source_mismatch: path is not a declared collected Job output")
                provenance["source_path"] = str(candidate.relative_to(root))
                with os.fdopen(fd, "rb") as stream:
                    fd = -1
                    hasher = hashlib.sha256()
                    while chunk := stream.read(1024 * 1024):
                        hasher.update(chunk)
                    digest_hex = hasher.hexdigest()
                    expected = params.get("sha256")
                    if expected and expected.removeprefix("sha256:") != digest_hex:
                        raise ValueError("artifact digest does not match expected sha256")
                    from research_agent.research.operational_ids import allocate_id
                    artifact_id = allocate_id(root, "art", [provenance, digest_hex])
                    stream.seek(0)
                    receipt = store.put_stream(
                        artifact_id,
                        stream,
                        media_type=params.get("media_type", "application/octet-stream"),
                        expected_sha256=f"sha256:{digest_hex}",
                        source_name=candidate,
                    )
            finally:
                if fd >= 0:
                    os.close(fd)
            result = {**receipt.as_dict(), "provenance": provenance}
        else:
            if job_id:
                raise ValueError("artifact_source_mismatch: agent-created text is not raw Job output")
            value = params.get("content", "")
            payload = value.encode("utf-8") if isinstance(value, str) else bytes(value)
            provenance["name"] = params.get("name")
            digest_hex = hashlib.sha256(payload).hexdigest()
            expected = params.get("sha256")
            if expected and expected.removeprefix("sha256:") != digest_hex:
                raise ValueError("artifact digest does not match expected sha256")
            from research_agent.research.operational_ids import allocate_id
            artifact_id = allocate_id(root, "art", [provenance, digest_hex])
            result = {**store.put_bytes(artifact_id, payload, media_type=params.get("media_type", "application/octet-stream")).as_dict(),
                      "provenance": provenance}
        from research_agent.artifacts.registry import register_manifest
        from .job_state import persist_event
        register_manifest(root, {**result, "input_artifact_ids": input_artifact_ids})
        binding = job.metadata.get("research_binding", {}) if job_id else {}
        persist_event(root, kind="material", title=provenance.get("name") or provenance.get("source_path", "Research material"),
            content=f"Material {artifact_id} registered" + (f" from Job {job_id}." if job_id else "."),
            data=result, references=[artifact_id], identity=["material", artifact_id], **binding)
        return result
    if operation == "read":
        artifact_id = supplied
        offset = params.get("offset", 0); limit = params.get("limit", 16000)
        if not isinstance(offset, int) or offset < 0: raise ValueError("offset must be non-negative")
        if type(limit) is not int or not 1 <= limit <= 1_000_000: raise ValueError("limit must be 1..1000000")
        from research_agent.artifacts.registry import read_manifest
        try:
            manifest = read_manifest(root, artifact_id)
        except FileNotFoundError as error:
            raise ValueError("artifact_not_found: no registered artifact in this workspace") from error
        view, actual_sha, total_size = store.read_slice(artifact_id, offset=offset, limit=limit)
        if manifest.get("sha256") != actual_sha or manifest.get("size_bytes") != total_size:
            raise ValueError("artifact_integrity_mismatch: payload does not match manifest")
        return {
            "artifact_id": artifact_id,
            "location": manifest.get("location", str(root / "artifacts" / artifact_id / "payload")),
            "sha256": actual_sha,
            "size_bytes": total_size,
            "media_type": manifest.get("media_type", "application/octet-stream"),
            "content": view.decode("utf-8", errors="replace"),
            "next_offset": offset + len(view) if offset + len(view) < total_size else None,
        }
    raise ValueError("unsupported artifact operation: " + operation)
