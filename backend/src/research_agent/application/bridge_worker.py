"""Persistent Research State/Job command transport owned by a Pi Worker."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
import signal
import sys
import threading
from pathlib import Path

from research_agent.foundation.transactions import TransactionCoordinator

BRIDGE_PROTOCOL_VERSION = "kernel_bridge_port_2"
_SUPPORTED_METHODS = {
    "workspace_files", "workspace_catalog", "workspace_initialize", "workspace_attach",
    "workspace_admit", "job_manager", "execute_command", "transaction_get", "transaction_recover",
    "transaction_begin", "transaction_prepare", "transaction_commit",
    "transaction_abort", "transaction_commit_files",
}
_CONCURRENT_METHODS = {"workspace_files", "workspace_catalog", "job_manager", "execute_command", "transaction_get"}
_JOB_MANAGER_ACTIONS = frozenset({
    "observations", "tick", "tick_batch", "pending", "claim", "event", "complete", "health", "list", "status", "settle_orphan",
})
_STDOUT_LOCK = threading.Lock()
_MUTATION_LOCK = threading.Lock()


def _worker_limit() -> int:
    raw = (os.environ.get("CORAGENT_BRIDGE_WORKERS") or "").strip()
    if not raw:
        return 8
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError("CORAGENT_BRIDGE_WORKERS must be an integer between 1 and 32") from exc
    if value < 1 or value > 32:
        raise ValueError("CORAGENT_BRIDGE_WORKERS must be an integer between 1 and 32")
    return value


def _write_response(payload: dict) -> None:
    from research_agent.jobs.command_scope import is_shutting_down
    if is_shutting_down():
        return
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    with _STDOUT_LOCK:
        print(encoded, flush=True)


def _handle_request(request_id: str, method: str, payload: dict) -> None:
    from research_agent.jobs.command_scope import is_shutting_down
    if is_shutting_down():
        return
    try:
        if method in _CONCURRENT_METHODS:
            result = dispatch(method, payload)
        else:
            with _MUTATION_LOCK:
                result = dispatch(method, payload)
        _write_response({"protocol_version": BRIDGE_PROTOCOL_VERSION, "id": request_id, "ok": True, "result": result})
    except Exception as error:
        _write_response({
            "protocol_version": BRIDGE_PROTOCOL_VERSION,
            "id": request_id,
            "ok": False,
            "error": {
                "code": getattr(error, "code", type(error).__name__),
                "message": str(error),
                "details": getattr(error, "details", {}),
            },
        })


def _object(value, label):
    if not isinstance(value, dict):
        raise ValueError(label + " must be an object")
    return value


def dispatch(method, payload):
    workspace_root = payload.get("workspace_root")
    if not isinstance(workspace_root, str) or not workspace_root:
        raise ValueError("workspace_root is required")
    if method == "workspace_files":
        from research_agent.application.workspace_files import dispatch as dispatch_files
        return dispatch_files(workspace_root, payload)
    if method == "workspace_catalog":
        from research_agent.research.workspace_catalog import dispatch as dispatch_catalog
        return dispatch_catalog(workspace_root, payload)
    if method in {"workspace_initialize", "workspace_attach", "workspace_admit"}:
        from research_agent.research.workspace import initialize_workspace, admit_research_workspace, validate_workspace_manifest, _reject_nested_workspace
        if method == "workspace_initialize":
            return initialize_workspace(workspace_root, payload["workspace_id"], payload.get("workspace_mode", "research"))
        if method == "workspace_admit":
            return admit_research_workspace(workspace_root)
        # Retain lexical paths so symlinks are rejected by the shared boundary.
        from research_agent.foundation.path_safety import lexical_path, path_has_symlink
        root = lexical_path(workspace_root)
        if path_has_symlink(root):
            raise ValueError("workspace_root_symlink")
        _reject_nested_workspace(root, root / "workspace_manifest.json")
        manifest = json.loads((root / "workspace_manifest.json").read_text())
        validated = validate_workspace_manifest(manifest, root)
        if payload.get("workspace_id") is not None and validated.get("workspace_id") != payload["workspace_id"]:
            raise ValueError("research_workspace_id_mismatch")
        return validated
    from research_agent.foundation.path_safety import lexical_path, path_has_symlink
    root = lexical_path(workspace_root)
    if path_has_symlink(root):
        raise ValueError("workspace_root_symlink")
    if method == "job_manager":
        action = payload.get("action")
        args = payload.get("args", {})
        if not isinstance(action, str) or action not in _JOB_MANAGER_ACTIONS:
            raise ValueError("unsupported job_manager action: " + str(action))
        if not isinstance(args, dict):
            raise ValueError("job_manager args must be an object")
        from research_agent.application.job_manager import command as job_manager_command
        return job_manager_command(root, action, args)
    if method == "execute_command":
        command = payload.get("command")
        params = payload.get("params", {})
        if not isinstance(command, str) or not command:
            raise ValueError("command is required")
        if not isinstance(params, dict):
            raise ValueError("command params must be an object")
        from research_agent.application.api import execute
        # Bind identity at the transport boundary, without adding transport
        # fields to each command's closed parameter contract.
        if payload.get("workspace_id") is not None:
            manifest = json.loads((root / "workspace_manifest.json").read_text())
            if manifest.get("workspace_id") != payload["workspace_id"]:
                raise ValueError("research_workspace_id_mismatch")
        return execute(command, root, params)
    if method == "transaction_get":
        request_id = payload.get("request_id")
        if not isinstance(request_id, str) or not request_id: raise ValueError("request_id is required")
        return TransactionCoordinator(root).get(request_id) or {"state": "missing", "request_id": request_id}
    if method == "transaction_recover":
        return TransactionCoordinator(root).recover()
    if method == "transaction_begin":
        request_id = payload.get("request_id")
        if not isinstance(request_id, str) or not request_id: raise ValueError("request_id is required")
        return TransactionCoordinator(root).begin(request_id, payload.get("operation", "agent.operation"), payload.get("payload", {}))
    if method == "transaction_prepare":
        request_id = payload.get("request_id")
        if not isinstance(request_id, str) or not request_id: raise ValueError("request_id is required")
        return TransactionCoordinator(root).prepare(request_id, payload.get("operation"), payload.get("payload"), writes=payload.get("writes", {}), result=payload.get("result"))
    if method == "transaction_commit":
        return TransactionCoordinator(root).commit(payload.get("request_id"))
    if method == "transaction_abort":
        return TransactionCoordinator(root).abort(payload.get("request_id"))
    if method == "transaction_commit_files":
        request_id = payload.get("request_id")
        operation = payload.get("operation", "agent.operation")
        writes = payload.get("writes", {})
        if not isinstance(request_id, str) or not request_id: raise ValueError("request_id is required")
        if not isinstance(writes, dict): raise ValueError("writes must be an object")
        return TransactionCoordinator(root).commit_files(request_id, operation, payload.get("payload", {}), writes=writes, result=payload.get("result"))
    raise ValueError("unsupported bridge method: " + str(method))


def main() -> None:
    from research_agent.jobs.command_scope import reap_active_process_groups

    def _handle_shutdown(signum, _frame):
        for watched in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(watched, signal.SIG_IGN)
        reap_active_process_groups(mark_shutdown=True)
        raise SystemExit(128 + signum)

    for watched in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(watched, _handle_shutdown)

    workers = _worker_limit()
    pool = ThreadPoolExecutor(max_workers=workers)
    interrupted = False
    try:
        for line in sys.stdin:
            if not line.strip():
                continue
            request_id = None
            try:
                request = _object(json.loads(line), "bridge request")
                request_id = request.get("id")
                protocol_version = request.get("protocol_version")
                if protocol_version != BRIDGE_PROTOCOL_VERSION:
                    raise ValueError("unsupported kernel bridge protocol_version: " + str(protocol_version))
                method = request.get("method")
                if not isinstance(request_id, str) or not request_id:
                    raise ValueError("bridge request id is required")
                if method not in _SUPPORTED_METHODS:
                    raise ValueError("unsupported kernel bridge method: " + str(method))
                payload = _object(request.get("payload", {}), "bridge payload")
            except Exception as error:
                _write_response({
                    "protocol_version": BRIDGE_PROTOCOL_VERSION,
                    "id": request_id,
                    "ok": False,
                    "error": {
                        "code": getattr(error, "code", type(error).__name__),
                        "message": str(error),
                        "details": getattr(error, "details", {}),
                    },
                })
                continue
            pool.submit(_handle_request, request_id, method, payload)
    except BaseException:
        interrupted = True
        reap_active_process_groups(mark_shutdown=True)
        raise
    finally:
        pool.shutdown(wait=True, cancel_futures=interrupted)
        reap_active_process_groups(mark_shutdown=interrupted)


if __name__ == "__main__":
    main()
