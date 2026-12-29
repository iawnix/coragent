"""Job start admission, staging ownership, deduplication, and dispatch commit."""
from __future__ import annotations

import hashlib
import json
import re
import shutil
import sys
from pathlib import Path
from typing import Any

from research_agent.foundation.transactions import TransactionCoordinator, read_json, workspace_transaction, write_json
from research_agent.research.operational_ids import allocate_id

from .execution_staging import (
    JobSubmissionError,
    _intent_path,
    _job_id,
    _platform_name,
    _receipt,
    _receipt_path,
    _spec,
)


def _request_digest(params):
    semantic = {k: v for k, v in params.items() if k not in {"root", "workspace_root", "session_id", "principal"}}
    if semantic.get("execution_context"):
        # Admission limits may change without changing the computation or its
        # idempotency key. Placement and work identity remain part of the digest.
        semantic["execution_context"] = {
            key: value for key, value in semantic["execution_context"].items() if key != "policy"
        }
    return hashlib.sha256(json.dumps(semantic, sort_keys=True, default=str).encode()).hexdigest()


def _start_result(receipt, intent):
    result = {
        **receipt.__dict__,
        "command": list(receipt.command),
        **({"prepared_ref": intent["prepared_ref"]} if intent.get("prepared_ref") else {}),
    }
    rejected = receipt.metadata.get("submission_error")
    if rejected:
        result.update(state="failed", action_outcome="not_submitted", error=rejected["message"])
    return result


def _admit_start(root, params):
    job_id = _job_id(params)
    request_id = params.get("request_id")
    if request_id:
        for path in (root / "operations/jobs").glob("*.json"):
            old = json.loads(path.read_text())
            if old.get("request_id") == request_id and old["job_id"] != job_id:
                raise ValueError("request_id_reused: existing Job " + old["job_id"])
    # A prepared/committing transaction may outlive the caller. Recover its
    # durable decision before inspecting or removing any staged input.
    # Persisted request identity is independent of the command routing name.
    intent_request_id = (request_id or f"job.start:{job_id}") + ":intent"
    coordinator = TransactionCoordinator(root)
    transaction = coordinator.get(intent_request_id)
    if transaction and transaction["state"] in {"prepared", "committing"}:
        coordinator.commit(intent_request_id)
    previous = root / _intent_path(root, job_id)
    if previous.is_file():
        old = json.loads(previous.read_text())
        if old.get("request_digest_version") != 2:
            raise ValueError("job_intent_digest_version_unsupported")
        fingerprint = _request_digest(params)
        if old.get("request_digest") != fingerprint:
            raise ValueError(
                "job ID reused with different parameters; changed inputs or commands require a new request_id without repeat"
            )
        path = _receipt_path(root, job_id)
        if path.is_file():
            return _start_result(_receipt(root, params), old)
        from .execution import _operator_settled_execution
        settled = _operator_settled_execution(root, job_id)
        if settled is not None:
            return {
                "job_id": job_id,
                "state": "failed",
                "error": settled.get("error", "dispatch abandoned by operator"),
                "error_code": "dispatch_abandoned_by_operator",
            }
        return {"job_id": job_id, "state": "unknown", "error": "dispatch already attempted; reconcile before resubmitting"}


def _prepare_start(root, runtime, params, preparation=None, prepared_params=None, *, settings=None):
    replay = _admit_start(root, params)
    if replay is not None:
        return replay
    job_id = _job_id(params)
    intent_request_id = (params.get("request_id") or f"job.start:{job_id}") + ":intent"
    coordinator = TransactionCoordinator(root)
    previous = root / _intent_path(root, job_id)
    from .execution_environment import check_configuration

    check_configuration(prepared_params)
    staging_root = root / "runs/jobs" / job_id
    marker = root / "operations/staging" / f"{job_id}.json"
    ownership = {
        "schema_version": "job_staging/1",
        "job_id": job_id,
        "request_digest": _request_digest(params),
        "state": "preparing",
    }
    if staging_root.exists() or marker.exists():
        if marker.is_symlink() or not marker.is_file() or json.loads(marker.read_text()) != ownership:
            raise ValueError("orphan_job_directory: staging ownership is unproven; inspect before retrying")
        # Only a matching pre-dispatch marker, with no intent/receipt, proves
        # that this adapter has never launched the staged command.
        if staging_root.is_symlink() or any(staging_root.rglob("receipt.json")):
            raise ValueError("orphan_job_directory: execution evidence requires reconciliation")
        if staging_root.exists():
            shutil.rmtree(staging_root)
    write_json(marker, ownership)
    try:
        result = _stage_start(root, runtime, params, job_id, preparation, prepared_params, settings=settings)
    except Exception:
        transaction = coordinator.get(intent_request_id)
        if not previous.exists() and not transaction:
            if staging_root.exists():
                shutil.rmtree(staging_root)
            marker.unlink(missing_ok=True)
        raise
    marker.unlink(missing_ok=True)
    return result


def _job_intent_sort_key(path: Path) -> tuple[int, str]:
    match = re.fullmatch(r"job_(\d+)", path.stem)
    return (int(match.group(1)), path.name) if match else (10**18, path.name)


def _check_admission_limits(
    root: Path,
    params: dict[str, Any],
    *,
    settings: dict[str, Any],
    target_name: str,
    execution_fingerprint: str,
    staging_root: Path,
    context: dict[str, Any] | None,
) -> dict[str, Any] | None:
    prior_intents = [
        json.loads(path.read_text())
        for path in sorted((root / "operations/jobs").glob("*.json"), key=_job_intent_sort_key)
    ]
    from .job_state import TERMINAL, execution as read_execution

    observations = {row["job_id"]: read_execution(root, row["job_id"]) for row in prior_intents}

    def active(row):
        observation = observations[row["job_id"]]
        return observation["state"] not in TERMINAL or observation.get("execution_conflict")

    def declined(code, scope, used, limit, rows, recovery, retryable=False):
        # Admission has not committed an intent or dispatched anything. Keep the
        # request identity available for resumption after capacity/limits change.
        shutil.rmtree(staging_root)
        return {
            "accepted": False,
            "code": code,
            "scope": scope,
            "used": used,
            "limit": limit,
            "job_ids": [row["job_id"] for row in rows],
            "retryable": retryable,
            "recovery": recovery,
        }

    duplicates = [i for i in prior_intents if i.get("execution_fingerprint") == execution_fingerprint]
    repeat = params.get("repeat")
    if repeat:
        if (
            not isinstance(repeat, dict)
            or not repeat.get("reason")
            or not repeat.get("budget")
            or repeat.get("predecessor_job_id") not in {i["job_id"] for i in duplicates}
        ):
            shutil.rmtree(staging_root)
            raise ValueError(
                "repeat_invalid: identify an identical predecessor, reason and budget "
                "(for modified inputs or parameters, submit a new request_id without repeat)"
            )
        predecessor = next(row for row in duplicates if row["job_id"] == repeat["predecessor_job_id"])
        if active(predecessor):
            raise ValueError("repeat_predecessor_unsettled: reconcile the existing Job before repeating its computation")
    elif duplicates:
        shutil.rmtree(staging_root)
        return {
            "accepted": False,
            "code": "duplicate_execution",
            "job_id": duplicates[0]["job_id"],
            "execution_fingerprint": execution_fingerprint,
            "recovery": "Reuse job_status/collect or submit repeat with predecessor_job_id, reason and budget",
        }

    limit = settings["targets"][target_name].get("limits", {}).get("max_in_flight")
    entry_active = [row for row in prior_intents if row["platform"] == target_name and active(row)]
    if limit is not None and len(entry_active) >= limit:
        return declined(
            "execution_entry_capacity_reached",
            "entry",
            len(entry_active),
            limit,
            entry_active,
            "No Job was submitted. Query/reconcile these Jobs and resume the same request when entry capacity is available.",
            True,
        )
    if context and context.get("policy"):
        owned = [row for row in prior_intents if row.get("user_task_id") == params.get("user_task_id")]
        policy = context["policy"]
        limit = policy.get("max_attempts")
        if limit is not None and len(owned) >= limit:
            return declined(
                "execution_task_job_limit_reached",
                "task",
                len(owned),
                limit,
                owned,
                "Explicit cumulative Job limit reached. Use task_update action=set_execution_limits with user instructions to adjust max_attempts; history is retained.",
            )
        owned_active = [row for row in owned if active(row)]
        limit = policy.get("max_in_flight")
        if limit is not None and len(owned_active) >= limit:
            return declined(
                "execution_task_capacity_reached",
                "task",
                len(owned_active),
                limit,
                owned_active,
                "No Job was submitted. Continue independent work or use task_update action=wait (mode=any) for these Jobs, then resume the same request. Reconcile unknown/conflicting Jobs first.",
                True,
            )
        if context.get("item"):
            item_jobs = [row for row in owned if row.get("execution_item", {}).get("id") == context["item"]["id"]]
            if any(
                active(row) or observations[row["job_id"]]["state"] not in {"failed", "timed_out", "cancelled"}
                for row in item_jobs
            ):
                raise ValueError(
                    "execution_item_already_submitted: reconcile or collect its existing Job; only settled unsuccessful items may be retried"
                )
        limit = policy.get("max_retries_per_work")
        if limit is not None:
            if not params.get("work_id"):
                raise ValueError("execution_work_id_required: a per-work retry limit requires a stable work_id")
            attempts = [
                row
                for row in owned
                if (
                    row.get("work_id")
                    or row.get("execution_item", {}).get("work_id")
                    or observations[row["job_id"]].get("metadata", {}).get("work_id")
                )
                == params["work_id"]
            ]
            if any(active(row) for row in attempts):
                raise ValueError("execution_work_unsettled: reconcile the existing work before consuming a retry")
            if attempts and len(attempts) - 1 >= limit:
                return declined(
                    "execution_work_retry_limit_reached",
                    "work",
                    len(attempts) - 1,
                    limit,
                    attempts,
                    "This work has used its explicit retry allowance. Inspect prior attempts; use task_update action=set_execution_limits with user instructions to adjust max_retries_per_work.",
                )
    return None


def _checked_node(root, params):
    from research_agent.research import basis
    from research_agent.research.nodes import get_node

    node = get_node(root, params["node_id"])
    if params.get("session_id"):
        basis.check(root, node, params, {"plan"})
    return node


def _stage_start(root, runtime, params, job_id, preparation=None, prepared_params=None, *, settings=None):
    staging_root = root / "runs/jobs" / job_id
    if {"input_evidence_basis", "research_binding", "user_task_id", "execution_item"} & set(params.get("metadata") or {}):
        raise ValueError("job_input_basis_runtime_only: declare input_artifact_ids and stage their actual files")
    if params.get("validator_id"):
        from .validators import check_current_inputs

        check_current_inputs(root, prepared_params)
    metadata = dict(prepared_params.get("metadata") or {})
    if "submission" in prepared_params and metadata.get("execution_binding"):
        raise ValueError("prepared_override_forbidden: resource changes require a new preparation")
    if settings is None:
        from research_agent.jobs.config_contract import load_job_config, resolve_job_config_path

        settings = load_job_config(resolve_job_config_path(required=True))
    if not metadata.get("execution_binding"):
        from research_agent.jobs.config_contract import SUBMISSION_FIELDS, resolve_submission

        # Registered entries carry their already resolved, verified submission.
        # Raw Jobs receive the same resolver before submission fingerprint commit.
        if SUBMISSION_FIELDS.intersection(metadata):
            raise ValueError("job_submission_invalid: put resource fields in submission, not metadata")
        requested = prepared_params.get("submission")
        submission = resolve_submission(
            settings,
            _platform_name(prepared_params) or runtime.default,
            requested=requested,
        )
        metadata.update(submission)
        prepared_params = {**prepared_params, "metadata": metadata}
    context = params.get("execution_context")
    if context:
        item = context.get("item")
        if item:
            if item.get("backend") and metadata.get("execution_binding", {}).get("backend") != item["backend"]:
                raise ValueError("execution_item_backend_mismatch")
            if params.get("work_id") != item["work_id"]:
                raise ValueError("execution_work_id_mismatch")
            if not set(item["input_artifact_ids"]) <= set(params.get("input_artifact_ids", [])):
                raise ValueError("execution_dependency_inputs_missing")
            if any(metadata["resources"].get(key) != value for key, value in item["resources"].items()):
                raise ValueError("execution_item_resources_mismatch")
            metadata["execution_item"] = item
        prepared_params = {**prepared_params, "metadata": metadata}
    if params.get("node_id") is not None:
        # The plan may have changed while probes ran outside the lock.
        node = _checked_node(root, params)
        metadata["research_binding"] = {"node_id": node["id"], "node_revision": node["revision"]}
        prepared_params = {**prepared_params, "metadata": metadata}
    try:
        spec = _spec(root, prepared_params)
    except Exception:
        if staging_root.exists():
            shutil.rmtree(staging_root)
        raise
    request_id = params.get("request_id") or f"job.start:{spec.job_id}"
    input_manifest = json.loads((spec.cwd / "input_manifest.json").read_text())
    target_name = _platform_name(prepared_params) or runtime.default
    target = runtime.platforms[target_name]
    from research_agent.jobs.config_contract import SUBMISSION_FIELDS

    from research_agent.foundation.secrets import is_secret_key as _is_secret_key

    route = {
        key: value
        for key, value in target.config.items()
        if key
        in {
            "transport",
            "ssh_host",
            "ssh_config",
            "handler",
            "adapter",
            "adapter_pin",
            "work_root",
            "file_mode",
            "connect_timeout_seconds",
            "command_timeout_seconds",
            "transfer_timeout_seconds",
        }
    }
    raw_handler_env = target.config.get("handler_environment")
    if isinstance(raw_handler_env, dict) and raw_handler_env:
        public_handler_env = {k: v for k, v in raw_handler_env.items() if not _is_secret_key(k)}
        redacted_keys = sorted(k for k in raw_handler_env if _is_secret_key(k))
        if public_handler_env:
            route["handler_environment"] = public_handler_env
        if redacted_keys:
            route["handler_environment_redacted"] = redacted_keys
            route["handler_environment_sha256"] = hashlib.sha256(
                json.dumps(dict(raw_handler_env), sort_keys=True).encode()
            ).hexdigest()
    target_digest = target.target_config_digest
    target_driver = target.driver
    target_scope = target.scope
    target_cluster = target.cluster_name
    execution_content = {
        "command": list(spec.command),
        "inputs": input_manifest,
        "environment_digest": hashlib.sha256(json.dumps(dict(spec.env), sort_keys=True).encode()).hexdigest(),
        "outputs": [output.__dict__ for output in spec.outputs],
        "timeout_seconds": spec.timeout_seconds,
        "platform": target_name,
        "target_driver": target_driver,
        "target_scope": target_scope,
        "cluster_name": target_cluster,
        "target_config_digest": target_digest,
        "configuration": spec.metadata.get("configuration_sha256"),
        "resources": spec.metadata.get("resources_sha256"),
        "submission": {key: spec.metadata[key] for key in sorted(SUBMISSION_FIELDS) if key in spec.metadata},
        "execution_environment": spec.metadata.get("execution_environment", {}).get("sha256"),
    }
    execution_fingerprint = (
        "sha256:" + hashlib.sha256(json.dumps(execution_content, sort_keys=True).encode()).hexdigest()
    )
    rejection = _check_admission_limits(
        root,
        params,
        settings=settings,
        target_name=target_name,
        execution_fingerprint=execution_fingerprint,
        staging_root=staging_root,
        context=context,
    )
    if rejection is not None:
        return rejection

    intent = {
        "schema_version": "job_intent/4",
        "job_id": spec.job_id,
        "state": "dispatching",
        "request_id": request_id,
        "execution_fingerprint": execution_fingerprint,
        "fingerprint_complete": bool(spec.metadata.get("configuration_sha256") and spec.metadata.get("resources_sha256")),
        "repeat": params.get("repeat"),
        "user_task_id": params.get("user_task_id"),
        "work_id": params.get("work_id"),
        **({"execution_item": context["item"]} if context and context.get("item") else {}),
        **spec.metadata.get("research_binding", {"node_id": None, "node_revision": None}),
        "request_digest": _request_digest(params),
        "request_digest_version": 2,
        "command": list(spec.command),
        "cwd": str(spec.cwd),
        "workspace_id": spec.workspace_id,
        "platform": target_name,
        "target_name": target_name,
        "route": route,
        "target_driver": target_driver,
        "target_scope": target_scope,
        "cluster_name": target_cluster,
        "target_config_digest": target_digest,
    }
    # A durable dispatching intent is committed before spawning. If the
    # Agent Server dies after this point, reconcile reports unknown rather
    # than submitting the command a second time.
    prepared = _commit_dispatch(
        root,
        {
            "request_id": f"{request_id}:intent",
            "intent": intent,
            "spec": {"job_id": spec.job_id, "command": list(spec.command), "metadata": dict(spec.metadata)},
            "session_id": params.get("session_id"),
            "preparation": preparation,
        },
    )
    return spec, prepared, request_id


@workspace_transaction("job.dispatch")
def _commit_dispatch(root, request):
    from types import SimpleNamespace
    from .job_manager import bind
    from .job_state import register_execution

    intent = request["intent"]
    if request.get("preparation") is not None:
        from research_agent.application.references import register_prepared_payload

        ref = register_prepared_payload(root, request["preparation"])["prepared_ref"]
        intent = {**intent, "prepared_ref": ref}
    register_execution(root, SimpleNamespace(**request["spec"]), intent["platform"])
    write_json(root / _intent_path(root, intent["job_id"]), intent)
    bind(root, intent, request.get("session_id"))
    return intent


def _start(root, runtime, params, preparation=None, *, prepared_repeat=False, settings=None):
    if not params.get("request_id"):
        raise ValueError("request_id_required: supply a stable request identity")
    coordinator = TransactionCoordinator(root)
    with coordinator.locked():
        params = {**params, "job_id": allocate_id(root, "job", params["request_id"])}
        if prepared_repeat:
            repeat_digest = hashlib.sha256(json.dumps(params["repeat"], sort_keys=True).encode()).hexdigest()
            params = {**params, "request_id": params["request_id"] + ":repeat:" + repeat_digest}
            params["job_id"] = allocate_id(root, "job", params["request_id"])
        replay = _admit_start(root, params)
        if replay is not None:
            return replay
        # Reject unread or stale plans before validator staging or target probes.
        if params.get("session_id") and params.get("node_id") is not None:
            _checked_node(root, params)
    # Target subprocesses and SSH must never hold the State transaction lock.
    if params.get("validator_id"):
        from .validators import prepare

        prepared_params = prepare(root, params)
    else:
        if (params.get("metadata") or {}).get("validator"):
            raise ValueError("validator_source_forbidden: use a registered validator_id")
        prepared_params = params
    from .execution_environment import check_binding

    # Validator expansion just observed the target; file/ref submissions carry
    # an older observation and require a new probe here.
    check_binding(prepared_params, probe=not bool(params.get("validator_id")))
    from .execution_staging import DispatchLeaseConflict, acquire_dispatch_lease

    try:
        lease = acquire_dispatch_lease(
            root,
            params["job_id"],
            message=f"job_dispatch_in_progress: concurrent dispatch or settlement is active for {params['job_id']}",
        )
        lease.__enter__()
    except DispatchLeaseConflict as exc:
        failure = JobSubmissionError(
            f"submission_ambiguous: job {params['job_id']}: concurrent dispatch or settlement is active"
        )
        failure.details = {
            "job_id": params["job_id"],
            "recovery": "job_reconcile",
            "action_outcome": "unknown",
            "retryable_without_change": False,
        }
        raise failure from exc
    try:
        with coordinator.locked():
            prepared = _prepare_start(root, runtime, params, preparation, prepared_params, settings=settings)
        if isinstance(prepared, dict):
            return prepared
        spec, intent, request_id = prepared
        receipt = None
        try:
            receipt = runtime.job_start(spec, platform=intent["platform"])
            result = _start_result(receipt, intent)
            committed = {**intent, "state": result.get("state", "submitted"), "receipt": result}
            late_settlement_conflict = False
            with coordinator.locked():
                execution_path = root / "operations/executions" / f"{spec.job_id}.json"
                current_execution = read_json(execution_path) if execution_path.is_file() and not execution_path.is_symlink() else None
                if isinstance(current_execution, dict) and current_execution.get("error_code") == "dispatch_abandoned_by_operator":
                    late_settlement_conflict = True
                    conflicted = {
                        **current_execution,
                        "execution_conflict": "late_receipt_after_operator_settlement",
                        "late_receipt": result,
                    }
                    write_json(execution_path, conflicted)
                    from .job_state import persist_event
                    persist_event(
                        root,
                        kind="job",
                        title="Late receipt after operator settlement",
                        content=f"Job {spec.job_id} returned a receipt after operator orphan settlement; cancelling remote Job.",
                        references=[spec.job_id],
                        data={"job_id": spec.job_id, "conflict": "late_receipt_after_operator_settlement"},
                        node_id=conflicted.get("node_id"),
                        node_revision=conflicted.get("node_revision"),
                        identity=["late_receipt_after_operator_settlement", spec.job_id, request_id],
                    )
                else:
                    coordinator.commit_files(
                        f"{request_id}:receipt",
                        "job.receipt",
                        result,
                        writes={_intent_path(root, spec.job_id): committed},
                        result=result,
                    )
                    if result.get("state") == "failed" or receipt.metadata.get("submission_error"):
                        from .job_state import observe_execution

                        observe_execution(root, receipt, result)
                    from .job_manager import bind

                    bind(root, committed, params.get("session_id"))
            if late_settlement_conflict:
                cancel_error = None
                try:
                    runtime.job_cancel(receipt)
                except Exception as cancel_exc:
                    cancel_error = str(cancel_exc)
                conflict_err = JobSubmissionError(
                    f"dispatch_conflict: job {spec.job_id} was settled by operator before receipt committed"
                )
                conflict_err.details = {
                    "job_id": spec.job_id,
                    "conflict": "late_receipt_after_operator_settlement",
                    "retryable_without_change": False,
                    **({"cancel_error": cancel_error} if cancel_error is not None else {}),
                }
                raise conflict_err
            return result
        except JobSubmissionError:
            raise
        except Exception as error:
            intent_update_error = None
            if receipt is None:
                failed = {**intent, "state": "unknown", "error": str(error)}
                try:
                    coordinator.commit_files(
                        f"{request_id}:failed",
                        "job.dispatch_failed",
                        params,
                        writes={_intent_path(root, spec.job_id): failed},
                        result=failed,
                    )
                except Exception as commit_exc:
                    # The durable dispatch intent still prevents resubmission, but
                    # surface why the failure marker could not be written.
                    intent_update_error = str(commit_exc)
                    sys.stderr.write(f"CoRAgent: failed to record dispatch failure for {spec.job_id}: {commit_exc}\n")
            failure = JobSubmissionError(
                f"submission_ambiguous: job {spec.job_id}: submission outcome requires reconciliation: {error}"
            )
            failure.details = {
                "job_id": spec.job_id,
                "recovery": "job_reconcile",
                "action_outcome": "unknown",
                "retryable_without_change": False,
            }
            if intent_update_error is not None:
                failure.details["intent_update_error"] = intent_update_error
            if isinstance(getattr(error, "details", None), dict):
                failure.details["handler_error"] = error.details
            raise failure from error
    finally:
        lease.__exit__(None, None, None)
