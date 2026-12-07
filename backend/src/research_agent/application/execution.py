"""Canonical command adapter for the generic Python job runtime."""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from pathlib import Path
from typing import Any

from research_agent.foundation.transactions import workspace_transaction, write_json
from research_agent.jobs import JobManager, JobSpec
from research_agent.research.operational_ids import allocate_id

from .execution_staging import (  # noqa: F401 - re-exported for callers and tests
    InputSourceResolver,
    JobSelectionError,
    JobSubmissionError,
    _JOB_ID,
    _JOBS_PACKAGE_DIR,
    _RESERVED_JOB_PATHS,
    _TRUSTED_RUNTIME_INPUTS,
    _intent_path,
    _job_id,
    _platform_name,
    _receipt,
    _receipt_path,
    _recorded_job_manager,
    _recorded_platform,
    _resolve_selector,
    _root,
    _spec,
    resolve_input_source,
)
from .execution_start import (  # noqa: F401 - re-exported for callers and tests
    _admit_start,
    _commit_dispatch,
    _prepare_start,
    _request_digest,
    _stage_start,
    _start,
    _start_result,
)

_JOB_MANAGERS: dict[str, tuple[dict[str, Any], JobManager]] = {}
_JOB_MANAGERS_LOCK = threading.Lock()
_JOB_MANAGERS_MAX = 16


def _job_config_path() -> Path:
    from research_agent.jobs.config_contract import resolve_job_config_path

    return resolve_job_config_path(required=True)


def _adapter_fingerprint(raw: bytes) -> str:
    if b"adapter" not in raw:
        return ""
    from research_agent.foundation.plugins import discover_plugins

    plugins = discover_plugins(strict=False)
    payload = [
        os.environ.get("CORAGENT_SESSION_PLUGIN_LOCK", ""),
        os.environ.get("CORAGENT_INSTALL_ROOT", ""),
        os.environ.get("CORAGENT_PLUGIN_DIRS", ""),
        [[p["id"], p["digest"], str(p["root"])] for p in plugins],
    ]
    return hashlib.sha256(json.dumps(payload, separators=(",", ":")).encode("utf-8")).hexdigest()


def _load_execution_runtime() -> tuple[dict[str, Any], JobManager]:
    import tomllib
    from research_agent.jobs.config import platforms_from_settings
    from research_agent.jobs.config_contract import validate_job_config

    config = _job_config_path()
    raw = config.read_bytes()
    digest = hashlib.sha256(raw).hexdigest() + ":" + _adapter_fingerprint(raw)
    with _JOB_MANAGERS_LOCK:
        cached = _JOB_MANAGERS.get(digest)
    if cached is None:
        try:
            settings = validate_job_config(tomllib.loads(raw.decode("utf-8")))
            platforms, default = platforms_from_settings(settings)
        except (OSError, TypeError, ValueError) as exc:
            raise ValueError(f"invalid job runtime configuration: {config}: {exc}") from exc
        with _JOB_MANAGERS_LOCK:
            cached = _JOB_MANAGERS.get(digest)
            if cached is None:
                if len(_JOB_MANAGERS) >= _JOB_MANAGERS_MAX:
                    _JOB_MANAGERS.pop(next(iter(_JOB_MANAGERS)))
                cached = (settings, JobManager(platforms, default=default))
                _JOB_MANAGERS[digest] = cached
    settings, manager = cached
    return settings, JobManager(manager.platforms, default=manager.default)


def _job_manager(root: Path) -> JobManager:
    return _load_execution_runtime()[1]


def dispatch(operation: str, params: dict[str, Any]) -> dict[str, Any]:
    from .api import validate_command_params

    validate_command_params("job_" + operation, params, transport_fields=("root", "workspace_root"))
    root = _root(params)
    if operation == "list":
        from .job_state import list_executions

        return list_executions(
            root,
            session_id=params.get("session_id"),
            user_task_id=params.get("user_task_id"),
            limit=params.get("limit", 50),
            cursor=params.get("cursor"),
        )
    preparation = None
    prepared_submission = operation == "start" and bool(params.get("prepared_ref") or params.get("request_file"))
    if prepared_submission:
        from research_agent.application.references import read_prepared_file, resolve_prepared_job

        transport = {
            key: params[key]
            for key in ("root", "workspace_root", "session_id", "user_task_id", "execution_context")
            if key in params
        }
        controls = {key: params[key] for key in ("timeout_seconds", "repeat", "node_id") if key in params}
        allowed = (
            {*transport, *controls, "prepared_ref"}
            if params.get("prepared_ref")
            else {*transport, *controls, "request_file", "request_sha256"}
        )
        overrides = sorted(set(params) - allowed)
        if overrides:
            raise ValueError(
                "prepared_override_forbidden: remove top-level "
                + ", ".join(overrides)
                + "; the prepared request already owns its execution fields and request_id/work_id. "
                "Submit request_file + request_sha256 (or prepared_ref). "
                "To change execution parameters, run the preparer again; do not strip fields from its output."
            )
        if params.get("prepared_ref"):
            request = resolve_prepared_job(
                root,
                {
                    key: value
                    for key, value in params.items()
                    if key not in {"session_id", "user_task_id", "node_id", "execution_context"}
                },
            )
        else:
            if not isinstance(params.get("request_sha256"), str):
                raise ValueError("prepared_request_digest_required")
            preparation = read_prepared_file(root, params)
            request = preparation["request"]
        params = {**request, **controls, **transport}
    if operation == "resolve_target":
        from research_agent.jobs.config_contract import load_job_config, resolve_selection

        return resolve_selection(
            load_job_config(_job_config_path()),
            params.get("target"),
            scheduler=params.get("scheduler"),
            source_text=params.get("source_text"),
        )
    if operation == "platforms":
        from research_agent.jobs.config_contract import load_job_config, platform_catalog

        return platform_catalog(load_job_config(_job_config_path()))
    if operation == "resources":
        from datetime import datetime, timezone
        from research_agent.jobs.config_contract import resolve_target, target_identity

        settings, runtime = _load_execution_runtime()
        name = resolve_target(settings, params.get("execution_target"))
        probe = runtime.job_probe(JobSpec(command=("true",), cwd=root), platform=name)
        queue = probe.get("queue", {})
        return {
            "target": target_identity(name),
            "executor": settings["targets"][name]["executor"],
            "available": probe["available"],
            "observed_at": datetime.now(timezone.utc).isoformat(),
            "capacity": queue.get("capacity"),
            "reserved": queue.get("reserved"),
            "free": queue.get("free"),
            "usage": queue.get("job_usage"),
            "memory_enforcement": queue.get("memory_enforcement"),
            "scheduler_observation": queue or None,
            "error": probe.get("error"),
        }
    if operation == "start":
        from research_agent.jobs.config_contract import bound_target, target_identity

        settings, runtime = _load_execution_runtime()
        actual = bound_target(settings, params.get("execution_target"), params.get("execution_context"))
        params["execution_target"] = target_identity(actual)
        return _start(
            root,
            runtime,
            params,
            settings=settings,
            preparation=preparation,
            prepared_repeat=prepared_submission and bool(params.get("repeat")),
        )
    if operation == "probe":
        from research_agent.jobs.config_contract import resolve_target

        settings, runtime = _load_execution_runtime()
        platform = resolve_target(settings, params.get("execution_target"))
        if platform not in runtime.platforms:
            return {"platform": platform, "available": False, "reason": "platform adapter is not configured"}
        # Probe is a side-effect-free capability check and must never create or
        # mutate runs/jobs/<job_id> or input_manifest.json.
        if not params.get("command"):
            spec = JobSpec(command=("true",), cwd=root)
            return runtime.job_probe(spec, platform=platform)
        command = params.get("command")
        if not isinstance(command, list) or not command or any(not isinstance(item, str) or not item for item in command):
            raise ValueError("job command must be a non-empty array of strings")
        probe_cwd = root
        if params.get("job_id"):
            base = root / "runs" / "jobs" / _job_id(params)
            relative = Path(params.get("cwd") or ".")
            if relative.is_absolute() or ".." in relative.parts:
                raise ValueError("cwd must be a relative subdirectory of the isolated Job root")
            probe_cwd = base / relative
        probe_inputs = []
        for value in params.get("inputs", []):
            source = value.get("source") if isinstance(value, dict) else value
            path = Path(source)
            probe_inputs.append((path if path.is_absolute() else root / path).resolve())
        spec = JobSpec(
            command=tuple(command),
            cwd=probe_cwd,
            inputs=tuple(probe_inputs),
            job_id=params.get("job_id") or "job_probe",
            metadata=dict(params.get("metadata") or {}),
        )
        return runtime.job_probe(spec, platform=platform)
    params = _resolve_selector(root, params)
    intent_path = root / _intent_path(root, _job_id(params))
    if not intent_path.is_file():
        raise JobSelectionError("job_not_found", "unknown exact Job ID; query research_search")
    runtime = _recorded_job_manager(root, params["job_id"])
    try:
        receipt = _receipt(root, params, runtime=runtime)
    except FileNotFoundError:
        recovered = None
        if operation == "reconcile":
            intent = json.loads(intent_path.read_text())
            platform = runtime.platforms[intent["platform"]]
            recovery = getattr(platform, "recover_receipt", None)
            if recovery and (Path(intent["cwd"]) / "spec.json").is_file():
                recovered = recovery(intent["job_id"], Path(intent["cwd"]))
        if recovered is not None:
            receipt = recovered
        elif operation in {"status", "reconcile"}:
            from types import SimpleNamespace
            from .job_state import observe_execution

            intent = json.loads(intent_path.read_text())
            value = {
                "job_id": intent["job_id"],
                "state": "unknown",
                "platform": intent["platform"],
                "error": "durable dispatch intent has no receipt; no automatic resubmission",
            }
            observe_execution(root, SimpleNamespace(**intent), value)
            return value
        elif operation == "logs":
            from ..jobs.log_reader import empty_log_chunk

            intent = json.loads(intent_path.read_text())
            return {
                "job_id": intent["job_id"],
                "platform": intent["platform"],
                "stream": params.get("stream", "stdout"),
                "source": "local",
                **empty_log_chunk(),
                "state": "unknown",
                "finished": False,
            }
        else:
            raise
    if operation == "logs":
        return runtime.job_logs(
            receipt,
            stream=params.get("stream", "stdout"),
            offset=params.get("offset"),
            limit=params.get("limit", 16384),
            identity=params.get("identity"),
        )
    if operation == "status":
        wait_seconds = params.get("wait_seconds")
        deadline = time.monotonic() + float(wait_seconds) if isinstance(wait_seconds, (int, float)) and wait_seconds > 0 else None
        while True:
            value = runtime.job_status(receipt)
            state_val = getattr(getattr(value, "state", None), "value", getattr(value, "state", None)) if not isinstance(value, dict) else value.get("state")
            if deadline is None or state_val in {"succeeded", "failed", "cancelled"}:
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(0.5, remaining))
    else:
        value = getattr(runtime, f"job_{operation}")(receipt)

    def json_value(item):
        if hasattr(item, "value"):
            return item.value
        if hasattr(item, "__dict__"):
            return {key: json_value(val) for key, val in item.__dict__.items()}
        if isinstance(item, dict):
            return {key: json_value(val) for key, val in item.items()}
        if isinstance(item, (list, tuple)):
            return [json_value(val) for val in item]
        return item

    value = json_value(value)
    if isinstance(value, dict):
        value.setdefault("job_id", receipt.job_id)
    return _commit_result(root, {"receipt": receipt.__dict__, "value": value, "operation": operation})


@workspace_transaction("job.result_observation")
def _commit_result(root, request):
    """Publish collected evidence, its receipt and the execution view together."""
    from types import SimpleNamespace

    receipt = SimpleNamespace(**request["receipt"])
    value, operation = request["value"], request["operation"]
    if operation == "collect":
        from .evidence import dispatch as artifact_dispatch

        paths = [str(Path(receipt.cwd) / row["path"]) for row in value.get("outputs", []) if row.get("exists")]
        paths += [value[key] for key in ("stdout", "stderr") if value.get(key) and Path(value[key]).is_file()]
        value["artifacts"] = [
            artifact_dispatch("register", {"root": str(root), "path": path, "job_id": receipt.job_id})
            for path in dict.fromkeys(paths)
        ]
        value["artifacts"] = list({a["artifact_id"]: a for a in value["artifacts"]}.values())
        manifest = [{"artifact_id": a["artifact_id"], "sha256": a["sha256"]} for a in value["artifacts"]]
        output_digest = hashlib.sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest()
        result_id = allocate_id(root, "job_result", [receipt.job_id, value.get("status"), output_digest])
        from .job_state import execution_observation

        observation = execution_observation(root, receipt, value.get("status", {}))
        binding = receipt.metadata.get("research_binding")
        if binding is None:
            research_binding = {"node_id": None, "node_revision": None}
        else:
            research_binding = {"node_id": binding["node_id"], "node_revision": binding["node_revision"]}
        result_receipt = {
            "schema_version": "job-result/2",
            "receipt_id": result_id,
            "workspace_id": receipt.workspace_id,
            "job_id": receipt.job_id,
            **research_binding,
            "execution_state": value.get("status", {}).get("state"),
            "execution_observation": observation,
            "execution_observation_ref": observation["observation_id"],
            "collection_state": "complete" if value.get("output_validation", {}).get("complete") else "partial",
            "artifact_refs": [a["artifact_id"] for a in value["artifacts"]],
            "output_manifest_digest": "sha256:" + output_digest,
        }
        from .validators import collect_validation

        result_receipt["validator_result"] = collect_validation(receipt, value)
        write_json(root / f"operations/results/{result_id}.json", result_receipt)
        value["result_receipt"] = result_receipt
    from .job_state import observe_execution

    conflict = observe_execution(root, receipt, {**value, "_reconciled": operation == "reconcile"})
    if conflict:
        value["execution_conflict"] = conflict
    return value
