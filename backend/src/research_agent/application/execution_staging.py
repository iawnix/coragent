"""Input staging, path confinement, selector resolution, and recorded receipt lookup."""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import json
import os
import re
import shutil
import stat
import threading
from pathlib import Path
from typing import Any, Iterator

from research_agent.foundation.io import file_sha256
from research_agent.foundation.path_safety import has_symlink_component, lexical_path, path_has_symlink
from research_agent.jobs import JobManager, JobOutput, JobSpec
from research_agent.jobs.inputs import content_digest
from research_agent.jobs.models import RESERVED_JOB_PATHS, check_output_input_overlap

_JOB_ID = re.compile(r"^job_[1-9][0-9]*$")
_DISPATCH_LEASE_GUARD = threading.Lock()
_ACTIVE_DISPATCH_LEASES: set[tuple[str, str]] = set()


class DispatchLeaseConflict(ValueError):
    """Raised when an active dispatch or settlement already holds the Job lease."""


@contextmanager
def acquire_dispatch_lease(root: Path, job_id: str, *, message: str | None = None) -> Iterator[None]:
    """Hold a non-blocking exclusive process/thread lease for one Job's dispatch/settlement."""
    resolved = str(Path(root).resolve())
    key = (resolved, job_id)
    error_text = message or f"orphan_dispatch_in_progress: dispatch or settlement is currently active for {job_id}"
    with _DISPATCH_LEASE_GUARD:
        if key in _ACTIVE_DISPATCH_LEASES:
            raise DispatchLeaseConflict(error_text)
        _ACTIVE_DISPATCH_LEASES.add(key)
    lock_dir = Path(root) / "operations" / "jobs"
    fd = None
    try:
        lock_dir.mkdir(parents=True, exist_ok=True)
        lock_path = lock_dir / f".{job_id}.dispatch.lock"
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("dispatch_lock_not_regular")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise DispatchLeaseConflict(error_text) from exc
        yield
    finally:
        if fd is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)
        with _DISPATCH_LEASE_GUARD:
            _ACTIVE_DISPATCH_LEASES.discard(key)


def is_dispatch_active(root: Path, job_id: str) -> bool:
    """Return True when a live process or thread holds the Job's dispatch/settlement lease."""
    resolved = str(Path(root).resolve())
    key = (resolved, job_id)
    with _DISPATCH_LEASE_GUARD:
        if key in _ACTIVE_DISPATCH_LEASES:
            return True
    lock_path = Path(root) / "operations" / "jobs" / f".{job_id}.dispatch.lock"
    try:
        fd = os.open(lock_path, os.O_RDWR | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        return False
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("dispatch_lock_not_regular")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)

_RESERVED_JOB_PATHS = RESERVED_JOB_PATHS
_JOBS_PACKAGE_DIR = Path(__file__).resolve().parents[1] / "jobs"
_TRUSTED_RUNTIME_INPUTS = {
    ".coragent/environment_probe.py": (_JOBS_PACKAGE_DIR / "environment_probe.py").resolve(),
    ".coragent/python_entrypoint.py": (_JOBS_PACKAGE_DIR / "python_entrypoint.py").resolve(),
}


def resolve_input_source(root: Path, source: str) -> Path:
    """Resolve a Job input source and confine it to trusted origins.

    Sources may come from the workspace, from an installed execution catalog
    (Core or Plugin resources), or be one of the pinned runtime helpers.
    Anything else (for example ~/.ssh or the installation credentials store)
    is rejected so model-authored requests cannot stage host secrets off-host.
    """
    return InputSourceResolver(root).resolve(source)


class InputSourceResolver:
    """Reuse verified catalog roots only within one input-validation operation."""

    def __init__(self, root: Path):
        self.root = root.resolve()
        self.catalog_roots = None

    def resolve(self, source: str) -> Path:
        if not isinstance(source, str) or not source:
            raise ValueError("job_input_source_invalid: each input needs a source path")
        requested = Path(source).expanduser()
        path = (requested if requested.is_absolute() else self.root / requested).resolve()
        if path in _TRUSTED_RUNTIME_INPUTS.values():
            return path
        if not path.is_relative_to(self.root):
            if self.catalog_roots is None:
                from .execution_catalog import installed_catalogs

                self.catalog_roots = [Path(catalog["root"]).resolve() for catalog in installed_catalogs()]
            if not any(path.is_relative_to(base) for base in self.catalog_roots):
                raise ValueError(
                    "job_input_source_forbidden: inputs must come from the workspace or an installed execution catalog"
                )
        if path.is_dir() and any(item.is_symlink() for item in path.rglob("*")):
            raise ValueError("job_input_source_symlink: directory inputs must not contain symbolic links")
        return path


def _root(params: dict[str, Any]) -> Path:
    value = params.get("workspace_root")
    if not isinstance(value, str) or not value:
        raise ValueError("workspace root is required")
    root = lexical_path(value)
    if path_has_symlink(root):
        raise ValueError("workspace_root_symlink")
    manifest = root / "workspace_manifest.json"
    if manifest.exists():
        from research_agent.foundation.transactions import TransactionCoordinator, read_json
        from research_agent.research.workspace import validate_workspace_manifest

        with TransactionCoordinator(root).locked():
            validate_workspace_manifest(read_json(manifest), root, require_ready=True, validate_documents=False)
    return root


class JobSelectionError(ValueError):
    def __init__(self, code, message):
        super().__init__(code + ": " + message)
        self.code = code


class JobSubmissionError(RuntimeError):
    """Dispatch was attempted; a retry must reconcile the existing identity."""

    code = "submission_ambiguous"


def _job_id(params: dict[str, Any]) -> str:
    value = params.get("job_id")
    if not isinstance(value, str) or not _JOB_ID.fullmatch(value):
        raise JobSelectionError("job_id_invalid", "use an exact job_id or event_id; query research_search")
    return value


def _resolve_selector(root, params):
    selected = []
    if params.get("job_id"):
        selected.append(_job_id(params))
    if params.get("event_id"):
        from .job_manager import validate_event

        matches = [json.loads(path.read_text()) for path in (root / "operations/monitors").glob("*/events/*.json")]
        event = next((validate_event(e) for e in matches if e["event_id"] == params["event_id"]), None)
        if not event:
            raise JobSelectionError("job_not_found", "unknown event; query monitor pending or research_read context")
        selected.append(event["job_id"])
    if not selected:
        raise JobSelectionError("job_selector_required", "supply job_id or event_id")
    if len(set(selected)) != 1:
        raise JobSelectionError("job_selector_conflict", "selectors resolve to different Jobs")
    return {**params, "job_id": selected[0]}


def _spec(root: Path, params: dict[str, Any]) -> JobSpec:
    command = params.get("command")
    if not isinstance(command, list) or not command or any(not isinstance(item, str) or not item for item in command):
        raise ValueError("job command must be a non-empty array of strings")
    job_id = _job_id(params)
    base = root / "runs" / "jobs" / job_id
    relative = Path(params.get("cwd") or ".")
    if relative.is_absolute() or ".." in relative.parts:
        raise ValueError("cwd must be a relative subdirectory of the isolated Job root")
    cwd = base / relative
    cwd.mkdir(parents=True, exist_ok=True, mode=0o700)
    inputs = []
    staged_sources = {}
    destinations = set()
    sources = InputSourceResolver(root)
    raw_inputs = params.get("inputs", [])
    if not isinstance(raw_inputs, list):
        raise ValueError("job_inputs_invalid: inputs must be an array of paths or input objects")
    for value in raw_inputs:
        if isinstance(value, dict):
            extra = set(value) - {"source", "destination", "sha256"}
            if extra:
                raise ValueError(f"job_inputs_invalid: unsupported input fields: {', '.join(sorted(map(str, extra)))}")
            source = value.get("source")
            if not isinstance(source, str) or not source:
                raise ValueError("job_inputs_invalid: each input object needs a non-empty source path")
            if "destination" in value and (not isinstance(value["destination"], str) or not value["destination"]):
                raise ValueError("job_inputs_invalid: destination must be a non-empty string")
            if "sha256" in value and (not isinstance(value["sha256"], str)
                                      or not re.fullmatch(r"[a-f0-9]{64}", value["sha256"])):
                raise ValueError("job_inputs_invalid: sha256 must be a 64-character lowercase hex digest")
        elif isinstance(value, str) and value:
            source = value
        else:
            raise ValueError("job_inputs_invalid: each input must be a path or input object")
        path = sources.resolve(source)
        destination = value.get("destination", path.name) if isinstance(value, dict) else path.name
        rel = Path(destination)
        if rel.is_absolute() or ".." in rel.parts or str(rel) in {".", ""}:
            raise ValueError("input destination must stay below job cwd")
        trusted_runtime_input = (
            rel.as_posix() in _TRUSTED_RUNTIME_INPUTS
            and path == _TRUSTED_RUNTIME_INPUTS[rel.as_posix()]
        )
        if rel.parts[0] in _RESERVED_JOB_PATHS and not trusted_runtime_input:
            raise ValueError("input destination overlaps reserved Job control paths")
        target = lexical_path(cwd / rel)
        if has_symlink_component(base, target) or not target.resolve().is_relative_to(cwd.resolve()):
            raise ValueError("input destination escapes job cwd")
        if target.relative_to(base).parts[0] in _RESERVED_JOB_PATHS and not trusted_runtime_input:
            raise ValueError("input destination overlaps reserved Job control paths")
        if target in destinations or any(x in target.parents or target in x.parents for x in destinations):
            raise ValueError("input destinations overlap")
        destinations.add(target)
        if not path.exists():
            raise FileNotFoundError(f"job input missing: {path}")
        before_digest = content_digest(path)
        expected_digest = value.get("sha256") if isinstance(value, dict) else None
        if expected_digest and expected_digest != before_digest:
            raise ValueError("prepared_input_changed: re-prepare the request")
        if path != target:
            if target.exists():
                raise ValueError(f"input destination already exists: {destination}")
            target.parent.mkdir(parents=True, exist_ok=True)
            if path.is_dir():
                shutil.copytree(path, target, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            else:
                shutil.copy2(path, target)
        if content_digest(target) != before_digest:
            raise ValueError("staged_input_changed: source changed during staging")
        for original in (sorted(path.rglob("*")) if path.is_dir() else [path]):
            if original.is_file():
                staged_sources[str(original.resolve())] = content_digest(original)
        inputs.append(target)
    input_files = {
        str(f.relative_to(cwd)): file_sha256(f)
        for path in inputs
        for f in (sorted(path.rglob("*")) if path.is_dir() else [path])
        if f.is_file()
    }
    (cwd / "input_manifest.json").write_text(json.dumps(input_files, indent=2) + "\n")
    input_basis = None
    if params.get("input_artifact_ids"):
        from research_agent.artifacts.registry import read_manifest

        artifacts = {ref: read_manifest(root, ref) for ref in params["input_artifact_ids"]}
        input_basis = {ref: row["sha256"] for ref, row in artifacts.items()}
        for ref, row in artifacts.items():
            candidate_sources = [str((root / "artifacts" / ref / "payload").resolve())]
            if row.get("provenance", {}).get("source_path"):
                candidate_sources.append(str((root / row["provenance"]["source_path"]).resolve()))
            if not any(
                staged_sources.get(src) == row["sha256"].removeprefix("sha256:")
                for src in candidate_sources
            ):
                raise ValueError(
                    "job_input_not_staged: stage the exact declared material payload or its verified original source"
                )
    raw_outputs = params.get("outputs", [])
    if not isinstance(raw_outputs, list):
        raise ValueError("Job outputs must be a list")
    outputs = tuple(JobOutput.from_dict(row) for row in raw_outputs)
    for out in outputs:
        if Path(out.path).parts[0] in _RESERVED_JOB_PATHS:
            raise ValueError(f"output path overlaps reserved Job control paths: {out.path!r}")
    check_output_input_overlap([p.relative_to(cwd) for p in inputs], outputs)
    process_env = params.get("environment", {})
    if not isinstance(process_env, dict):
        raise ValueError("job environment variables must be an object")
    from research_agent.jobs.process_environment import validate_job_process_environment
    binding_env = ((params.get("metadata") or {}).get("execution_binding") or {}).get("binding", {}).get("environment") or {}
    validate_job_process_environment(process_env, allow_path="PATH" in binding_env)
    manifest_path = root / "workspace_manifest.json"
    workspace_id = (
        json.loads(manifest_path.read_text())["workspace_id"]
        if manifest_path.is_file()
        else params.get("workspace_id")
    )
    if params.get("workspace_id") and params["workspace_id"] != workspace_id:
        raise ValueError("job_workspace_mismatch")
    return JobSpec(
        command=tuple(command),
        cwd=cwd,
        job_id=job_id,
        env=process_env,
        inputs=tuple(inputs),
        outputs=outputs,
        timeout_seconds=params.get("timeout_seconds"),
        metadata={
            **(params.get("metadata") or {}),
            **(
                {"input_evidence_basis": input_basis, "input_artifact_ids": params["input_artifact_ids"]}
                if input_basis
                else {}
            ),
            **({"work_id": params["work_id"]} if params.get("work_id") else {}),
        },
        workspace_id=workspace_id,
    )


def _intent_path(root: Path, job_id: str) -> str:
    return f"operations/jobs/{job_id}.json"


def _receipt_path(root: Path, job_id: str) -> Path:
    intent = root / _intent_path(root, job_id)
    if intent.is_file():
        value = json.loads(intent.read_text())
        cwd = Path(value["cwd"]).resolve()
        if not cwd.is_relative_to((root / "runs" / "jobs" / job_id).resolve()):
            raise ValueError("job receipt cwd escapes job root")
        return cwd / "receipt.json"
    return root / "runs" / "jobs" / job_id / "receipt.json"


def _platform_name(params: dict[str, Any]) -> str | None:
    from research_agent.jobs.config_contract import target_key

    return target_key(params["execution_target"]) if params.get("execution_target") else None


def _recorded_platform(intent):
    if intent["schema_version"] != "job_intent/4":
        raise ValueError("job_intent_version_unsupported")
    from research_agent.jobs.external import ExternalJobPlatform

    route = dict(intent["route"])
    redacted = route.pop("handler_environment_redacted", None)
    route.pop("handler_environment_sha256", None)
    if redacted:
        from research_agent.jobs.config_contract import load_job_config, resolve_job_config_path

        config_path = resolve_job_config_path(required=False)
        if config_path is None or not config_path.is_file():
            raise ValueError("job_config_required: redacted handler_environment requires current job.toml")
        live_target = load_job_config(config_path)["targets"].get(intent["platform"])
        live_env = (live_target or {}).get("handler_environment") or {}
        merged_env = dict(route.get("handler_environment") or {})
        for key in redacted:
            if key not in live_env:
                raise ValueError(f"handler_environment secret missing from current job.toml: {key}")
            merged_env[key] = live_env[key]
        route["handler_environment"] = merged_env

    platform = ExternalJobPlatform(route, platform_name=intent["platform"])
    platform.target_config_digest = intent["target_config_digest"]
    platform.cluster_name = intent["cluster_name"]
    platform.scope = intent["target_scope"]
    platform.driver = intent["target_driver"]
    return platform


def _recorded_job_manager(root: Path, job_id: str) -> JobManager:
    """Existing Jobs use their durable route, independently of new-job settings."""
    intent = json.loads((root / _intent_path(root, job_id)).read_text())
    platform = _recorded_platform(intent)
    return JobManager({intent["platform"]: platform}, default=intent["platform"])


def _receipt(root: Path, params: dict[str, Any], *, runtime=None):
    job_id = _job_id(params)
    path = _receipt_path(root, job_id)
    if not path.is_file():
        raise FileNotFoundError(f"job receipt not found: {job_id}")
    runtime = runtime or _recorded_job_manager(root, job_id)
    return runtime.receipt_from_disk(str(path))
