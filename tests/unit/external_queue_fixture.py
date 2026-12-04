"""A persistent deterministic queue CLI for external Job integration tests."""
import fcntl
import json
import os
from pathlib import Path
import sys
import subprocess
import time


def main():
    root = Path(os.environ["QUEUE_FIXTURE_ROOT"])
    with (root / "fixture.lock").open("a") as lock_handle:
        fcntl.flock(lock_handle, fcntl.LOCK_EX)
        return _run(root)


def _run(root):
    command = Path(sys.argv[0]).name
    args = sys.argv[1:]
    if command == "tri":
        subcommand = args[0]
        args = args[1:]
        action = {"sub": "submit", "ls": "list", "show": "show", "cancel": "cancel", "node": "node"}[subcommand]
        override_keys = (f"tri {subcommand}", subcommand,
                         {"sub": "tri_sub", "ls": "tri_stat", "show": "tri_stat", "cancel": "tri_del", "node": "tri_node"}[subcommand])
    else:
        action = {"tri_sub": "submit", "tri_del": "cancel"}.get(command, "list" if len(args) == 1 else "show")
        override_keys = (command,)
    state_file = root / "tasks.json"
    tasks = json.loads(state_file.read_text()) if state_file.exists() else []
    overrides = root / 'response-overrides.json'
    changes = json.loads(overrides.read_text()) if overrides.exists() else {}

    def merged_override():
        for key in override_keys:
            if key in changes:
                return changes[key]
        return {}

    if action == "submit":
        failure = root / 'submit-error.json'
        if failure.exists():
            print(json.dumps({'error': json.loads(failure.read_text())}))
            return 1
        def option(name, default=None):
            return args[args.index(name) + 1] if name in args else default
        request = option("--external-id")
        task = next((item for item in tasks if item["external_id"] == request), None)
        created = task is None
        if task is None:
            task = {"id": len(tasks) + 1, "owner": "fixture", "external_id": request, "state": "wait", "attempt": 0,
                    "started_at": None, "finished_at": None, "lease_id": None, "lease_expires_at": None,
                    "recovery_pending": False, "cancel_confirmed": False, "completion_reason": None,
                    "exit_code": None, "created_at": str(time.time()), "node": None,
                    "assigned_cpus": None, "assigned_gpus": None,
                    "spec": {"requested_cpu": int(option('--cpu', '1')),
                             "requested_mem_bytes": int(option('--mem', '64M')[:-1]) * 1024**2,
                             "requested_gpus": int(option('--gpu', '0'))},
                    "cwd": option("--chdir"), "script": args[-1],
                    "command": args[args.index('--') + 1:], "arguments": args}
            if (root / 'auto-run').exists():
                result = subprocess.run(task['command'], cwd=task['cwd'], capture_output=True)
                task.update(node=option('--node', 'fed1'), state='done' if result.returncode == 0 else 'fail',
                            exit_code=result.returncode, started_at=str(time.time()), finished_at=str(time.time()),
                            assigned_cpus='0', assigned_gpus='')
            tasks.append(task)
            state_file.write_text(json.dumps(tasks))
        if (root / "lose-submit-response").exists():
            print("lost response", file=sys.stderr)
            return 1
        print(json.dumps({"task": {**task, **merged_override()}, "created": created, "deduplicated": not created}))
        return 0
    if action == "node":
        nodes_file = root / "nodes.json"
        if not nodes_file.exists():
            print(json.dumps({"error": {"code": "unsupported", "message": "nodes not configured"}}))
            return 1
        print(nodes_file.read_text())
        return 0
    if action == "list":
        print(json.dumps(tasks))
        return 0
    if action == "show" and (root / "hang-status").exists():
        time.sleep(60)
    if "--external-id" in args:
        task = next(item for item in tasks if item["external_id"] == args[args.index("--external-id") + 1])
    else:
        task = next(item for item in tasks if item["id"] == int(args[-1]))
    if action == "cancel":
        (root / 'cancel-called').touch()
        task["state"] = "cancel"
        if not task["started_at"]:
            task["finished_at"] = "now"
            task["cancel_confirmed"] = True
            task["completion_reason"] = "cancelled_before_start"
        state_file.write_text(json.dumps(tasks))
    if (root / "invalid-status").exists():
        print("bad json")
    else:
        print(json.dumps({**task, **merged_override()}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
