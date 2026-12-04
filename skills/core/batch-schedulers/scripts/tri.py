#!/usr/bin/env python3
"""TRI unified CLI bridge for coragent-external-job/1; stdlib only."""
from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time


SCHEMA = "coragent-external-job/1"


def resource_failure(task, state):
    """Normalize TRI's resource enforcement outcomes for Job consumers."""
    if state != "failed":
        return None
    error = str(task.get("error") or "").lower()
    if "memory limit exceeded" in error or "memorymax" in error:
        return "memory_limit"
    if task.get("exit_code") == 78 or "resource enforcement" in error:
        return "resource_enforcement"
    return None


class QueueError(RuntimeError):
    def __init__(self, code, message, *, retryable=False, action_outcome="unknown"):
        super().__init__(message)
        self.details = {"code": code, "message": message, "retryable": retryable,
                        "action_outcome": action_outcome}


def identity(task, request, *, existing=False):
    if not isinstance(task, dict) or task.get("external_id") != request["request_id"]:
        raise QueueError("task_identity_mismatch", "TRI external identity does not match this Job")
    if type(task.get("id")) is not int or task["id"] < 1:
        raise QueueError("task_identity_mismatch", "TRI returned an invalid task ID")
    if existing and str(task["id"]) != request["scheduler_id"]:
        raise QueueError("task_identity_mismatch", "TRI scheduler identity does not match this Job")
    return task


LEGACY_COMMANDS = {
    "probe": ("tri_stat", "CORAGENT_TRI_STAT"),
    "submit": ("tri_sub", "CORAGENT_TRI_SUB"),
    "recover": ("tri_stat", "CORAGENT_TRI_STAT"),
    "status": ("tri_stat", "CORAGENT_TRI_STAT"),
    "cancel": ("tri_del", "CORAGENT_TRI_DEL"),
}
UNIFIED_SUBCOMMANDS = {
    "probe": "ls",
    "nodes": "node",
    "submit": "sub",
    "recover": "show",
    "status": "show",
    "cancel": "cancel",
}


def _use_legacy_overrides():
    return (not os.environ.get("CORAGENT_TRI")
            and all(os.environ.get(var) for _, var in LEGACY_COMMANDS.values()))


def _resolve_command(action):
    if _use_legacy_overrides():
        command, env_var = LEGACY_COMMANDS[action]
        return [os.environ[env_var]], command
    subcommand = UNIFIED_SUBCOMMANDS[action]
    executable = os.environ.get("CORAGENT_TRI", "tri")
    return [executable, subcommand], f"tri {subcommand}"


def native(action, *args):
    argv, label = _resolve_command(action)
    try:
        result = subprocess.run([*argv, *args], text=True, capture_output=True, timeout=45)
    except OSError as exc:
        raise QueueError("cli_unavailable", f"{label}: {exc.strerror}",
                         action_outcome="not_submitted" if action == "submit" else "unknown") from None
    try:
        value = json.loads(result.stdout)
    except ValueError:
        raise RuntimeError(f"{label}: invalid JSON (exit {result.returncode})") from None
    if result.returncode:
        error = value.get("error", {}) if isinstance(value, dict) else {}
        code = error.get("code", "request_failed")
        # Identity conflicts may refer to an already accepted task. A transport
        # failure can also hide acceptance: neither proves non-submission.
        not_submitted = action == "submit" and code in {"invalid_request", "permission_denied"}
        raise QueueError(code, f"{label}: {error.get('message', result.stderr.strip())}",
                         retryable=error.get("retryable") is True,
                         action_outcome="not_submitted" if not_submitted else "unknown")
    return value


def observation(task):
    state = {"wait": "queued", "run": "running", "unknown": "unknown", "done": "succeeded", "fail": "failed",
             "timed_out": "timed_out", "cancel": "cancelled", "blocked": "held", "lost": "unknown"}.get(task["state"], "unknown")
    recovery_pending = bool(task.get("recovery_pending", False))
    finished = bool(task.get("finished_at")) and not task.get("lease_id") and not recovery_pending
    if recovery_pending:
        # Lease renewal stopped and the node is quarantined; execution outcome
        # is unresolved and resources remain reserved until reconciled or confirmed stopped.
        state, finished = "unknown", False
    elif (state == "cancelled" and finished and task.get("started_at")
            and not task.get("cancel_confirmed", False)
            and ("cancel_confirmed" in task or task.get("exit_code") is None)):
        # Legacy TRI records could close cancelled tasks on lease expiry without
        # proving that the process on the unreachable node exited.
        state, finished = "unknown", False
    if state == "cancelled" and not finished:
        state = "running" if task.get("started_at") else "submitted"
    created = task.get("created_at")
    wait_seconds = None
    if state in {"queued", "held"}:
        try:
            stamp = float(created)
            if math.isfinite(stamp) and stamp >= 0:
                wait_seconds = max(0., time.time() - stamp)
        except (TypeError, ValueError):
            pass  # Missing evidence is not a fabricated zero-second wait.
    requested_node = os.environ.get("CORAGENT_TRI_NODE")
    assigned_node = task.get("node")
    node_mismatch = (requested_node is not None and assigned_node is not None
                     and assigned_node != requested_node)
    spec = task.get("spec") or {}
    resource_kind = resource_failure(task, state)
    return {"schema_version": SCHEMA, "scheduler_id": str(task["id"]), "state": state,
            "execution_finished": finished, "exit_code": task.get("exit_code"),
            "started_at": task.get("started_at"), "finished_at": task.get("finished_at"),
            "error": task.get("error"), "diagnostics": {
                "native_state": task["state"], "owner": task.get("owner"),
                "node": task.get("node"), "attempt": task.get("attempt"),
                "lease_id": task.get("lease_id"), "lease_expires_at": task.get("lease_expires_at"),
                "recovery_pending": recovery_pending,
                "stdout_path": task.get("stdout_path"),
                "stderr_path": task.get("stderr_path"), "cancellation_requested": task["state"] == "cancel",
                "cancel_confirmed": task.get("cancel_confirmed", False),
                "completion_reason": task.get("completion_reason"),
                "external_id": task.get("external_id"), "created_at": created,
                "wait_seconds": wait_seconds,
                "requested_resources": {"cpus": spec.get("requested_cpu"),
                                        "memory_bytes": spec.get("requested_mem_bytes"),
                                        "gpus": spec.get("requested_gpus")},
                "effective_memory_limit_bytes": spec.get("requested_mem_bytes"),
                "memory_swap_limit_bytes": 0,
                "assigned_cpus": task.get("assigned_cpus"),
                "assigned_gpus": task.get("assigned_gpus"),
                "requested_node": requested_node,
                "node_match": not node_mismatch,
                "resource_failure": resource_kind}}


def _nonneg_int(record, *keys):
    for key in keys:
        value = record.get(key)
        if type(value) is int and value >= 0:
            return value
    return None


def _memory_mb(record, mb_keys, byte_keys):
    for key in mb_keys:
        value = record.get(key)
        if type(value) is int and value >= 0:
            return value
    for key in byte_keys:
        value = record.get(key)
        if type(value) is int and value >= 0:
            return value // (1024 * 1024)
    return None


def _node_online(record):
    if isinstance(record.get("online"), bool):
        return record["online"]
    state = str(record.get("status") or record.get("state") or "").lower()
    return state in {"online", "ready", "active", "idle", "busy", "hold", "held", "quarantined"}


def _node_held(record):
    for key in ("hold", "held", "quarantined", "draining"):
        if record.get(key) is True:
            return True
    state = str(record.get("status") or record.get("state") or "").lower()
    return state in {"hold", "held", "quarantined", "draining"}


def _normalize_node(record):
    if not isinstance(record, dict):
        return None
    name = record.get("name") or record.get("node")
    if not isinstance(name, str) or not name:
        return None
    cap_cpus = _nonneg_int(record, "cpus", "total_cpus", "cpu_total")
    cap_mem = _memory_mb(record, ("memory_mb", "total_memory_mb"), ("memory_bytes", "total_memory_bytes", "mem_bytes", "mem_total_bytes"))
    if cap_cpus is None or cap_mem is None:
        return None
    res_cpus = _nonneg_int(record, "used_cpus", "reserved_cpus", "allocated_cpus")
    free_cpus = _nonneg_int(record, "free_cpus", "available_cpus")
    if res_cpus is None and free_cpus is not None:
        res_cpus = max(0, cap_cpus - free_cpus)
    elif free_cpus is None and res_cpus is not None:
        free_cpus = max(0, cap_cpus - res_cpus)
    elif res_cpus is None and free_cpus is None:
        return None
    res_mem = _memory_mb(record, ("used_memory_mb", "reserved_memory_mb", "allocated_memory_mb"),
                         ("used_memory_bytes", "reserved_memory_bytes", "allocated_memory_bytes", "used_mem_bytes", "reserved_mem_bytes"))
    free_mem = _memory_mb(record, ("free_memory_mb", "available_memory_mb"),
                          ("free_memory_bytes", "available_memory_bytes", "free_mem_bytes", "available_mem_bytes"))
    if res_mem is None and free_mem is not None:
        res_mem = max(0, cap_mem - free_mem)
    elif free_mem is None and res_mem is not None:
        free_mem = max(0, cap_mem - res_mem)
    elif res_mem is None and free_mem is None:
        return None
    cap_gpus = _nonneg_int(record, "gpus", "total_gpus", "gpu_total")
    res_gpus = _nonneg_int(record, "used_gpus", "reserved_gpus", "allocated_gpus")
    free_gpus = _nonneg_int(record, "free_gpus", "available_gpus")
    has_gpus = cap_gpus is not None and (cap_gpus > 0 or res_gpus is not None or free_gpus is not None)
    if has_gpus:
        if res_gpus is None and free_gpus is not None:
            res_gpus = max(0, cap_gpus - free_gpus)
        elif free_gpus is None and res_gpus is not None:
            free_gpus = max(0, cap_gpus - res_gpus)
        elif res_gpus is None and free_gpus is None:
            res_gpus, free_gpus = 0, cap_gpus
    online = _node_online(record)
    held = _node_held(record)
    schedulable = online and not held
    capacity = {"cpus": cap_cpus, "memory_mb": cap_mem, **({"gpus": cap_gpus} if has_gpus else {})}
    reserved = {"cpus": res_cpus, "memory_mb": res_mem, **({"gpus": res_gpus} if has_gpus else {})}
    free = {"cpus": free_cpus if schedulable else 0, "memory_mb": free_mem if schedulable else 0,
            **({"gpus": free_gpus if schedulable else 0} if has_gpus else {})}
    return {"name": name, "online": online, "held": held, "schedulable": schedulable,
            "capacity": capacity, "reserved": reserved, "free": free}


def observe_resources():
    if _use_legacy_overrides():
        return None
    raw = native("nodes", "--json")
    items = raw.get("nodes") if isinstance(raw, dict) else raw
    if not isinstance(items, list):
        return None
    requested_node = os.environ.get("CORAGENT_TRI_NODE")
    parsed = []
    for item in items:
        node = _normalize_node(item)
        if node is None:
            return None
        if requested_node and node["name"] != requested_node:
            continue
        parsed.append(node)
    if requested_node and not parsed:
        return {"online": True, "stale": False, "paused": True, "placement_scope": "per_node",
                "memory_enforcement": "cgroup", "requested_node": requested_node, "nodes": [],
                "capacity": {"cpus": 0, "memory_mb": 0}, "reserved": {"cpus": 0, "memory_mb": 0},
                "free": {"cpus": 0, "memory_mb": 0}}
    if not parsed:
        return None
    schedulable = [node for node in parsed if node["schedulable"]]
    include_gpus = any("gpus" in node["capacity"] for node in parsed)
    keys = ("cpus", "memory_mb", "gpus") if include_gpus else ("cpus", "memory_mb")
    capacity = {key: sum(node["capacity"].get(key, 0) for node in schedulable) for key in keys}
    reserved = {key: sum(node["reserved"].get(key, 0) for node in schedulable) for key in keys}
    free = {key: sum(node["free"].get(key, 0) for node in schedulable) for key in keys}
    queue = {"online": True, "stale": False, "paused": len(schedulable) == 0,
             "placement_scope": "per_node", "memory_enforcement": "cgroup",
             "capacity": capacity, "reserved": reserved, "free": free, "nodes": parsed}
    if requested_node:
        queue["requested_node"] = requested_node
    return queue


def handle(request):
    if request.get("schema_version") != SCHEMA:
        raise ValueError("unsupported external Job protocol")
    action = request["action"]
    if action == "probe":
        if _use_legacy_overrides():
            missing = [command for command in ("tri_sub", "tri_stat", "tri_del")
                       if not shutil.which(os.environ.get("CORAGENT_" + command.upper(), command))]
            if missing:
                return {"schema_version": SCHEMA, "available": False, "error": "missing commands: " + ", ".join(missing)}
        else:
            executable = os.environ.get("CORAGENT_TRI", "tri")
            if not shutil.which(executable):
                return {"schema_version": SCHEMA, "available": False, "error": f"missing command: {executable}"}
        native("probe", "--json")
        queue = None
        try:
            queue = observe_resources()
        except (QueueError, OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            queue = None
        return {"schema_version": SCHEMA, "available": True, **({"queue": queue} if queue is not None else {})}
    if action == "submit":
        resources = request.get("resources", {})
        if request.get("queue") or resources.get("select"):
            raise QueueError("invalid_request", "TRI resources use cpu/mem/gpu; configure the target without queue or PBS select",
                             action_outcome="not_submitted")
        args = ["--json", "--name", request["job_id"], "--request-id", request["request_id"],
                "--external-id", request["request_id"], "--chdir", request["cwd"],
                "--output", "logs/scheduler.stdout", "--error", "logs/scheduler.stderr"]
        for key, flag in (("cpus", "--cpu"), ("memory_mb", "--mem"), ("gpus", "--gpu")):
            if resources.get(key) is not None:
                args += [flag, str(resources[key]) + ("M" if key == "memory_mb" else "")]
        if request.get("timeout_seconds") is not None:
            args += ["--timeout", str(math.ceil(request["timeout_seconds"]))]
        if os.environ.get("CORAGENT_TRI_NODE"):
            args += ["--node", os.environ["CORAGENT_TRI_NODE"]]
        # The verification code and expected digest travel in TRI's task argv.
        # A guard inside run.sh cannot protect against a stale run.sh on a node
        # whose identical path points to a different filesystem.
        digest = hashlib.sha256(Path(request["script"]).read_bytes()).hexdigest()
        reject = "{ printf '%s\\n' CORAGENT_EXECUTION_ERROR=execution_script_changed >&2; exit 125; }"
        # systemd expands braced variables inside argv before the shell runs.
        # Compare GNU sha256sum's complete stdin result without that syntax.
        bootstrap = ('coragent_script_hash=$(sha256sum < "$2") || ' + reject + '\n'
                     'test "$coragent_script_hash" = "$1  -" || ' + reject + '\n'
                     'exec /bin/sh "$2"\n')
        task = native("submit", *args, "--", "/bin/sh", "-c", bootstrap,
                      "coragent-tri", digest, request["script"])["task"]
        return observation(identity(task, request))
    if action == "recover":
        # A read-only lookup by persistent workflow identity. An unavailable
        # server or removed record remains unresolved; recovery never submits.
        task = native("recover", "--json", "--external-id", request["request_id"])
        return observation(identity(task, request))
    if action in {"status", "cancel"}:
        task = identity(native("status", "--json", "--external-id", request["request_id"]), request, existing=True)
        if action == "status":
            return observation(task)
        # Check before the destructive command, then verify its response too.
        # TRI's numeric-only cancel API cannot make this lookup atomic with cancel.
        task = identity(native("cancel", "--json", request["scheduler_id"]), request, existing=True)
        return {**observation(task), "accepted": task["state"] in {"cancel", "done", "fail", "timed_out", "lost"}}
    raise ValueError("unknown external Job action: " + str(action))


def main():
    try:
        response = handle(json.load(sys.stdin))
        print(json.dumps(response))
        return 0
    except QueueError as exc:
        print(json.dumps({"schema_version": SCHEMA, "error": exc.details}))
        return 0
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError) as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
