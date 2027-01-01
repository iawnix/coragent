"""Canonical command adapter for the generic Python job runtime."""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from pathlib import Path
from typing import Any

from research_agent.foundation.transactions import read_json, workspace_transaction, write_json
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


def _check_session_command(command):
    """Apply the same revision selection after resolving a prepared Job.

    InputSourceResolver separately checks staged files against session catalogs.
    The command may also contain absolute script paths outside those inputs.
    """
    lock = os.environ.get("CORAGENT_SESSION_PLUGIN_LOCK")
    if not lock:
        return
    from research_agent.foundation.plugin_sessions import read_binding

    roots = [Path(row["root"]).resolve() for row in read_binding(lock)["plugins"]]
    stores = {root.parent.parent for root in roots if root.parent.parent.name == ".versions"}
    for argument in command:
        if not isinstance(argument, str):
            continue
        argument = re.sub(r"^--[\w-]+=(?=/)", "", argument)
        if not Path(argument).is_absolute():
            continue
        path = Path(argument).resolve()
        if any(path.is_relative_to(store) for store in stores) and not any(path.is_relative_to(base) for base in roots):
            raise ValueError("inactive_plugin_resource: re-prepare the Job using this session's selected plugin paths")


def dispatch(operation: str, params: dict[str, Any]) -> dict[str, Any]:
    from .api import validate_command_params

    if operation == "settle_orphan":
        return settle_orphan(_root(params), params)
    validate_command_params("job_" + operation, params, transport_fields=("workspace_root",))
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
            for key in ("workspace_root", "session_id", "user_task_id", "execution_context")
            if key in params
        }
        controls = {key: params[key] for key in ("timeout_seconds", "repeat", "node_id") if key in params}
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

        _check_session_command(params.get("command", []))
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
    late_conflict = _dispatch_conflict_execution(root, params["job_id"], late_receipt_only=True)
    if late_conflict is not None and operation in {"status", "reconcile", "logs"}:
        return _conflict_operation_result(late_conflict, params, operation)
    try:
        receipt = _receipt(root, params, runtime=runtime)
    except FileNotFoundError:
        from .execution_staging import is_dispatch_active

        if is_dispatch_active(root, params["job_id"]):
            if operation in {"status", "reconcile"}:
                intent = json.loads(intent_path.read_text())
                return {
                    "job_id": intent["job_id"],
                    "state": "submitted",
                    "platform": intent["platform"],
                    "diagnostics": {"dispatch_in_progress": True},
                }
            if operation == "logs":
                from ..jobs.log_reader import empty_log_chunk

                intent = json.loads(intent_path.read_text())
                return {
                    "job_id": intent["job_id"],
                    "platform": intent["platform"],
                    "stream": params.get("stream", "stdout"),
                    "source": "local",
                    **empty_log_chunk(),
                    "state": "submitted",
                    "finished": False,
                }
        try:
            receipt = _receipt(root, params, runtime=runtime)
            missing_receipt = None
        except FileNotFoundError as exc:
            receipt = None
            missing_receipt = exc
        if receipt is None:
            conflict = _dispatch_conflict_execution(root, params["job_id"])
            if conflict is not None and operation in {"status", "reconcile", "logs"}:
                return _conflict_operation_result(conflict, params, operation)
            settled = _operator_settled_execution(root, params["job_id"])
            if settled is not None:
                if operation in {"status", "reconcile"}:
                    return {
                        "job_id": settled["job_id"],
                        "state": "failed",
                        "platform": settled["platform"],
                        "error": settled.get("error", "dispatch abandoned by operator"),
                        "error_code": "dispatch_abandoned_by_operator",
                        "operator_reason": settled.get("operator_reason"),
                        "operator_request_id": settled.get("operator_request_id"),
                        "settled_at": settled.get("settled_at"),
                    }
                if operation == "logs":
                    from ..jobs.log_reader import empty_log_chunk

                    return {
                        "job_id": settled["job_id"],
                        "platform": settled["platform"],
                        "stream": params.get("stream", "stdout"),
                        "source": "local",
                        **empty_log_chunk(),
                        "state": "failed",
                        "finished": True,
                    }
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
                observe_execution(root, SimpleNamespace(**intent), value, receipt_missing=True)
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
                raise missing_receipt
    if operation == "logs":
        from ..jobs.log_reader import DEFAULT_JOB_LOGS_LIMIT

        return runtime.job_logs(
            receipt,
            stream=params.get("stream", "stdout"),
            offset=params.get("offset"),
            limit=params.get("limit", DEFAULT_JOB_LOGS_LIMIT),
            identity=params.get("identity"),
        )
    if operation == "status":
        from research_agent.jobs.models import TERMINAL_JOB_STATES

        wait_seconds = params.get("wait_seconds")
        deadline = time.monotonic() + float(wait_seconds) if isinstance(wait_seconds, (int, float)) and wait_seconds > 0 else None
        while True:
            value = runtime.job_status(receipt)
            if deadline is None or value.state in TERMINAL_JOB_STATES:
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


def _operator_settled_execution(root: Path, job_id: str) -> dict[str, Any] | None:
    execution_path = root / "operations/executions" / f"{job_id}.json"
    if not execution_path.is_file() or execution_path.is_symlink():
        return None
    current = read_json(execution_path)
    if current.get("error_code") == "dispatch_abandoned_by_operator" and current.get("execution_conflict") is None:
        return current
    return None


def _dispatch_conflict_execution(root: Path, job_id: str, *, late_receipt_only: bool = False) -> dict[str, Any] | None:
    execution_path = root / "operations/executions" / f"{job_id}.json"
    if not execution_path.is_file() or execution_path.is_symlink():
        return None
    current = read_json(execution_path)
    conflict = current.get("execution_conflict")
    if late_receipt_only:
        return current if conflict == "late_receipt_after_operator_settlement" else None
    return current if conflict is not None else None


def _conflict_operation_result(conflict: dict[str, Any], params: dict[str, Any], operation: str) -> dict[str, Any]:
    if operation in {"status", "reconcile"}:
        return {
            "job_id": conflict.get("job_id", params["job_id"]),
            "state": conflict.get("state", "unknown"),
            "platform": conflict.get("platform", "unknown"),
            "error": conflict.get("error", "dispatch conflict requires reconciliation"),
            "error_code": "dispatch_conflict",
            "execution_conflict": conflict["execution_conflict"],
            **({"late_receipt": conflict["late_receipt"]} if "late_receipt" in conflict else {}),
        }
    from ..jobs.log_reader import empty_log_chunk

    return {
        "job_id": conflict.get("job_id", params["job_id"]),
        "platform": conflict.get("platform", "unknown"),
        "stream": params.get("stream", "stdout"),
        "source": "local",
        **empty_log_chunk(),
        "state": conflict.get("state", "unknown"),
        "finished": False,
        "execution_conflict": conflict["execution_conflict"],
    }


def _settled_orphan_response(job_id: str, settled: dict[str, Any], request_id: str, reason: str) -> dict[str, Any]:
    existing_request_id = settled.get("operator_request_id")
    existing_reason = settled.get("operator_reason")
    if existing_request_id != request_id:
        raise ValueError(
            f"orphan_already_settled: Job {job_id} was already settled by operator request {existing_request_id or 'unknown'}"
        )
    if existing_reason is not None and existing_reason != reason:
        raise ValueError(
            f"orphan_request_id_reused: request_id {request_id} was already used for {job_id} with a different reason"
        )
    owner_session_id = settled.get("owner_session_id")
    owner_task_id = settled.get("owner_user_task_id")
    return {
        "job_id": job_id,
        "state": "failed",
        "settled": True,
        "idempotent": True,
        "settled_at": settled.get("settled_at"),
        "request_id": existing_request_id,
        **({"session_id": owner_session_id} if isinstance(owner_session_id, str) else {}),
        **({"user_task_id": owner_task_id} if isinstance(owner_task_id, str) else {}),
    }


def settle_orphan(root: Path, params: dict[str, Any]) -> dict[str, Any]:
    """Audited operator settlement for an intent with no durable receipt.

    The remote adapter is asked one last time before the durable failure is
    written. Existing receipts and recoverable remote jobs are never settled by
    this path; the owner and delivery files remain for later audit.
    """
    job_id = _job_id(params)
    reason = params.get("reason")
    request_id = params.get("request_id")
    if not isinstance(reason, str) or not reason.strip() or len(reason) > 4000:
        raise ValueError("operator_reason_required: provide 1–4000 non-whitespace characters")
    if (
        not isinstance(request_id, str)
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,199}", request_id)
    ):
        raise ValueError("operator_request_id_required")
    reason_clean = reason.strip()
    intent_path = root / _intent_path(root, job_id)
    if not intent_path.is_file() or intent_path.is_symlink():
        raise JobSelectionError("job_not_found", "unknown exact Job ID")
    settled = _operator_settled_execution(root, job_id)
    if settled is not None:
        return _settled_orphan_response(job_id, settled, request_id, reason_clean)
    from .execution_staging import acquire_dispatch_lease

    with acquire_dispatch_lease(
        root,
        job_id,
        message=f"orphan_dispatch_in_progress: dispatch or settlement is currently active for {job_id}",
    ):
        settled = _operator_settled_execution(root, job_id)
        if settled is not None:
            return _settled_orphan_response(job_id, settled, request_id, reason_clean)
        intent = read_json(intent_path)
        receipt_path = _receipt_path(root, job_id)
        if receipt_path.exists() or receipt_path.is_symlink() or intent.get("receipt"):
            raise ValueError("orphan_receipt_present: use job_reconcile or job_status")
        runtime = _recorded_job_manager(root, job_id)
        platform = runtime.platforms[intent["platform"]]
        recovery = getattr(platform, "recover_receipt", None)
        if recovery and (Path(intent["cwd"]) / "spec.json").is_file():
            recovered = recovery(job_id, Path(intent["cwd"]))
            if recovered is not None:
                raise ValueError("orphan_remote_recovered: use job_reconcile before settling")
        return _commit_orphan_settlement(root, {
            "intent": intent,
            "reason": reason_clean,
            "operator_request_id": request_id,
            "request_id": f"job.orphan_settlement:{job_id}:{request_id}",
        })


@workspace_transaction("job.orphan_settlement")
def _commit_orphan_settlement(root: Path, request: dict[str, Any]) -> dict[str, Any]:
    job_id = request["intent"]["job_id"]
    intent_path = root / _intent_path(root, job_id)
    if not intent_path.is_file() or intent_path.is_symlink():
        raise JobSelectionError("job_not_found", "unknown exact Job ID")
    intent = read_json(intent_path)
    receipt_path = _receipt_path(root, job_id)
    if receipt_path.exists() or receipt_path.is_symlink() or intent.get("receipt"):
        raise ValueError("orphan_receipt_present: use job_reconcile or job_status")
    execution_path = root / "operations/executions" / f"{job_id}.json"
    try:
        current = read_json(execution_path)
    except FileNotFoundError:
        current = {"schema_version": "job-execution/1", "job_id": job_id,
                   "platform": intent["platform"], "collection_state": "not_collected"}
    op_request_id = request.get("operator_request_id") or request["request_id"]
    if current.get("error_code") == "dispatch_abandoned_by_operator":
        if current.get("execution_conflict") is not None:
            raise ValueError("orphan_state_observed: execution conflict requires reconciliation")
        return _settled_orphan_response(job_id, current, op_request_id, request["reason"])
    if current.get("state") not in {None, "unknown", "submitted"}:
        raise ValueError("orphan_state_observed: reconcile the existing execution before settling")
    from .job_manager import read_binding, read_delivery
    matched_bindings: list[tuple[Path, dict[str, Any]]] = []
    owner_session_id: str | None = None
    owner_task_id: str | None = None
    for binding_path in (root / "operations/monitors").glob("*/binding.json"):
        binding = read_binding(binding_path)
        if binding["job_id"] != job_id:
            continue
        if owner_session_id is None and isinstance(binding.get("session_id"), str):
            owner_session_id = binding["session_id"]
        if owner_task_id is None and isinstance(binding.get("user_task_id"), str):
            owner_task_id = binding["user_task_id"]
        matched_bindings.append((binding_path, binding))
    settled_at = now_iso()
    updated = {**current, **{key: intent.get(key) for key in ("node_id", "node_revision") if key in intent},
               "state": "failed", "error": "dispatch abandoned by operator",
               "error_code": "dispatch_abandoned_by_operator", "operator_reason": request["reason"],
               "operator_request_id": op_request_id, "settled_at": settled_at,
               "execution_conflict": None,
               **({"owner_session_id": owner_session_id} if owner_session_id is not None else {}),
               **({"owner_user_task_id": owner_task_id} if owner_task_id is not None else {})}
    updated.pop("observation_gap", None)
    write_json(execution_path, updated)
    for binding_path, binding in matched_bindings:
        binding["last_state"] = "failed"
        binding["sequence"] = max(1, int(binding.get("sequence") or 0) + 1)
        write_json(binding_path, binding)
        for delivery_path in (binding_path.parent / "deliveries").glob("*.json"):
            delivery = read_delivery(delivery_path)
            if not delivery.get("delivered"):
                delivery.update({"delivered": True, "error": "dispatch_abandoned_by_operator", "lease_until": 0})
                write_json(delivery_path, delivery)
    from .job_state import persist_event
    persist_event(root, kind="job", title="Orphan Job settled", content=f"Job {job_id} was settled by operator: {request['reason']}",
                  references=[job_id], data={"job_id": job_id, "error_code": "dispatch_abandoned_by_operator",
                  "operator_request_id": op_request_id}, node_id=updated.get("node_id"), node_revision=updated.get("node_revision"),
                  identity=["orphan_settled", job_id, op_request_id])
    return {"job_id": job_id, "state": "failed", "settled": True, "idempotent": False,
            "settled_at": settled_at, "request_id": op_request_id,
            **({"session_id": owner_session_id} if owner_session_id is not None else {}),
            **({"user_task_id": owner_task_id} if owner_task_id is not None else {})}


def now_iso() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat()


def _collection_state(value: dict[str, Any]) -> str:
    """Separate collection failures from missing or invalid declared outputs."""
    validation = value.get("output_validation")
    if not isinstance(validation, dict) or not isinstance(validation.get("errors"), list):
        return "partial"
    if any(not isinstance(error, dict) or error.get("error") in {"permission", "transport"}
           for error in validation["errors"]):
        return "partial"
    if validation.get("complete") is True:
        return "complete"
    if value.get("status", {}).get("state") in {"failed", "timed_out", "cancelled"} and validation["errors"]:
        return "complete"
    return "partial"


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
            artifact_dispatch("register", {"workspace_root": str(root), "path": path, "job_id": receipt.job_id})
            for path in dict.fromkeys(paths)
        ]
        value["artifacts"] = list({a["artifact_id"]: a for a in value["artifacts"]}.values())
        manifest = [{"artifact_id": a["artifact_id"], "sha256": a["sha256"]} for a in value["artifacts"]]
        output_digest = hashlib.sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest()
        result_id = allocate_id(root, "job_result", [receipt.job_id, value.get("status"), output_digest])
        # Keep the same base as the model's compact paths, including nested Job cwds.
        # This is a browsing view. Only the registered payloads are fixed evidence.
        job_dir = root / "runs/jobs" / receipt.job_id
        index = root / "operations/result-files" / f"{result_id}.json"
        files = [{
            "path": str((root / a["provenance"]["source_path"]).relative_to(job_dir)),
            "artifact_id": a["artifact_id"], "size_bytes": a["size_bytes"], "sha256": a["sha256"],
        } for a in value["artifacts"]]
        write_json(index, sorted(files, key=lambda row: row["path"]))
        value.update(output_dir=str(job_dir), artifact_index=str(index))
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
            "collection_state": _collection_state(value),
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
