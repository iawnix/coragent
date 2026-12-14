#!/usr/bin/env python3
"""PBS/Torque/Slurm command handler for coragent-external-job/1 (stdlib only)."""
from datetime import datetime, timedelta
import fcntl
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET

PROTOCOL = "coragent-external-job/1"


def command(name, *args, cwd=None):
    executable = os.environ.get("CORAGENT_" + name.upper(), name)
    return subprocess.run([executable, *map(str, args)], cwd=cwd, text=True,
                          capture_output=True, timeout=45)


def checked(result):
    if result.returncode:
        raise RuntimeError(result.stderr.strip()[:2000] or "scheduler command failed")
    return result.stdout


def save(path, value):
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            json.dump(value, stream)
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
    fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def pbs_records(scheduler, identity=None):
    args = ["-x", "-f", "-F", "json"] if scheduler == "pbs" else ["-x"]
    result = command("qstat", *args, *([identity] if identity else []))
    if result.returncode:
        stderr = result.stderr.strip()
        if identity and (result.returncode == 153 or "unknown job id" in stderr.lower()):
            return []
        checked(result)
    text = result.stdout
    if scheduler == "pbs":
        if not text.strip():
            return []
        payload = json.loads(text)
        jobs = payload.get("Jobs") if isinstance(payload, dict) else None
        if not isinstance(jobs, dict):
            return []
        return [{**value, "id": key} for key, value in jobs.items()]
    if not text.strip():
        return []
    root = ET.fromstring(text)
    return [{**{child.tag: child.text for child in job}, "id": job.findtext("Job_Id")}
            for job in root.findall("Job")]


def pbs_request(record):
    variables = record.get("Variable_List", {})
    if isinstance(variables, str):
        variables = dict(item.split("=", 1) for item in variables.split(",") if "=" in item)
    return variables.get("CORAGENT_REQUEST_ID")


def _skewed_since(since):
    if not since:
        return None
    try:
        parsed = datetime.strptime(since, "%Y-%m-%dT%H:%M:%S")
        return (parsed - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return since


def slurm_records(identity=None, *, since=None):
    squeue_filter = ["--jobs", identity] if identity else ["--me"]
    live = command("squeue", "--noheader", "--format=%i|%k|%T|%R", *squeue_filter)
    records = []
    if live.returncode == 0:
        for line in live.stdout.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            fields = stripped.split("|", 3)
            if len(fields) != 4:
                raise ValueError("invalid squeue response")
            records.append(dict(zip(("id", "request_id", "state", "reason"), fields)))
    if identity and any(record["id"] == identity for record in records):
        return records
    args = ["-X", "-n", "-P", "--format=JobIDRaw,Comment%128,State%64,ExitCode"]
    if identity:
        args += ["--jobs", identity]
    elif since:
        args += ["--starttime", _skewed_since(since)]
    accounting = command("sacct", *args)
    # Recovery also searches history even when live tasks exist.
    if accounting.returncode:
        raise RuntimeError(accounting.stderr.strip()[:2000] or "Slurm accounting unavailable")
    for line in accounting.stdout.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        fields = stripped.split("|")
        if len(fields) < 4:
            raise ValueError("invalid sacct response")
        records.append(dict(zip(("id", "request_id", "state", "exit"), fields[:4])))
    return records


def recover(scheduler, request, journal):
    if journal.get("scheduler_id"):
        return journal["scheduler_id"]
    if scheduler == "slurm":
        records = slurm_records(since=journal.get("created_at"))
        matches = {r["id"] for r in records if r["request_id"] == request["request_id"]}
    else:
        matches = {r["id"] for r in pbs_records(scheduler) if pbs_request(r) == request["request_id"]}
    if len(matches) > 1:
        raise RuntimeError("multiple scheduler jobs match request_id; inspect scheduler records")
    return next(iter(matches), None)


RESERVED_LONG_EXTRA_FLAGS = frozenset({
    "--", "--parsable", "--comment", "--job-name", "--chdir",
    "--output", "--error", "--wrap", "--requeue", "--no-requeue", "--export",
    "--prolog", "--epilog", "--task-prolog", "--task-epilog", "--get-user-env", "--input",
})
RESERVED_SHORT_EXTRA_FLAGS = frozenset({
    "-J", "-D", "-o", "-e", "-N", "-v", "-V", "-r", "-m", "-S", "-d", "-i",
})
RESERVED_PBS_W_ATTRS = frozenset({
    "stagein", "stageout", "depend", "umask", "sandbox", "prolog", "epilog",
})


def _extra_args(request):
    raw = request.get("extra_args")
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > 32:
        raise ValueError("extra_args must be an array of at most 32 strings")
    checked_args = []
    for idx, item in enumerate(raw):
        if not isinstance(item, str) or not item or len(item) > 256 or any(ch in item for ch in "\n\r\0"):
            raise ValueError("extra_args contains an invalid argument")
        head = item.split("=", 1)[0]
        if head in RESERVED_LONG_EXTRA_FLAGS or (
            head.startswith("--") and len(head) >= 4
            and any(flag.startswith(head) for flag in RESERVED_LONG_EXTRA_FLAGS if flag != "--")
        ):
            raise ValueError("extra_args cannot override reserved scheduler flag: " + head)
        if any(item == flag or item.startswith(flag) for flag in RESERVED_SHORT_EXTRA_FLAGS):
            raise ValueError("extra_args cannot override reserved scheduler flag: " + item[:2])
        if item == "-W" or item.startswith("-W"):
            spec = item[2:] if len(item) > 2 else (raw[idx + 1] if idx + 1 < len(raw) else "")
            if isinstance(spec, str):
                for part in spec.split(","):
                    attr = part.split("=", 1)[0].strip().lower()
                    if attr in RESERVED_PBS_W_ATTRS:
                        raise ValueError("extra_args cannot override reserved PBS -W attribute: " + attr)
        checked_args.append(item)
    return checked_args


def submit_arguments(scheduler, request):
    resources = request.get("resources", {})
    timeout = request.get("timeout_seconds")
    if timeout is not None and (not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or not math.isfinite(timeout) or timeout <= 0):
        raise ValueError("timeout_seconds must be positive")
    if resources.get("walltime"):
        parts = str(resources["walltime"]).split(":")
        if len(parts) != 3:
            raise ValueError("walltime must use HH:MM:SS format")
        h, m, s = map(int, parts)
        if h < 0 or not 0 <= m < 60 or not 0 <= s < 60:
            raise ValueError("walltime must have h >= 0 and 0 <= m, s < 60")
        seconds = h * 3600 + m * 60 + s
        if seconds <= 0:
            raise ValueError("walltime must be positive")
        timeout = min(timeout, seconds) if timeout is not None else seconds
    directory = request["cwd"]
    extra = _extra_args(request)
    if scheduler == "slurm":
        if "select" in resources:
            raise ValueError("Slurm resources use cpus, memory_mb and gpus")
        if request.get("gres") and "gpus" in resources:
            raise ValueError("Slurm accepts gres or resources.gpus, not both")
        args = ["--parsable", "--no-requeue", "--comment=" + request["request_id"],
                "--job-name=" + request["job_id"], "--chdir=" + directory,
                "--output=" + directory + "/logs/scheduler.stdout", "--error=" + directory + "/logs/scheduler.stderr"]
        for field, flag in (("cpus", "cpus-per-task"), ("memory_mb", "mem"), ("gpus", "gpus")):
            if field in resources:
                args.append(f"--{flag}={resources[field]}")
        if request.get("queue"):
            args.append("--partition=" + request["queue"])
        for field, flag in (("account", "account"), ("qos", "qos"), ("constraint", "constraint"), ("gres", "gres")):
            if request.get(field):
                args.append(f"--{flag}={request[field]}")
        if timeout is not None:
            args.append("--time=" + str(math.ceil(timeout / 60)))
        return "sbatch", args + extra + [request["script"]]
    for unsupported in ("qos", "constraint"):
        if request.get(unsupported):
            raise ValueError(f"{scheduler} does not support {unsupported}")
    if scheduler == "pbs" and request.get("gres"):
        raise ValueError("pbs does not support gres; use select or resources.gpus")
    args = ["-N", "ca" + request["request_id"][-12:], "-v", "CORAGENT_REQUEST_ID=" + request["request_id"],
            "-m", "n", "-r", "n", "-o", directory + "/logs/scheduler.stdout", "-e", directory + "/logs/scheduler.stderr"]
    if request.get("queue"):
        args += ["-q", request["queue"]]
    if request.get("account"):
        args += ["-A", request["account"]]
    if scheduler == "torque":
        if "select" in resources:
            raise ValueError("Torque does not support PBS select; use cpus, memory_mb, gpus or gres")
        if request.get("gres") and "gpus" in resources:
            raise ValueError("Torque accepts gres or resources.gpus, not both")
        node_spec = ["1"]
        if "cpus" in resources:
            node_spec.append("ppn=" + str(resources["cpus"]))
        if "gpus" in resources:
            node_spec.append("gpus=" + str(resources["gpus"]))
        if len(node_spec) > 1:
            args += ["-l", "nodes=" + ":".join(node_spec)]
        if "memory_mb" in resources:
            args += ["-l", "mem=" + str(resources["memory_mb"]) + "mb"]
        if request.get("gres"):
            args += ["-l", "gres=" + request["gres"]]
    else:
        if "select" in resources and {"cpus", "memory_mb", "gpus"} & resources.keys():
            raise ValueError("use select or individual resource fields")
        select = resources.get("select", "1")
        for field, name, suffix in (("cpus", "ncpus", ""), ("memory_mb", "mem", "mb"), ("gpus", "ngpus", "")):
            if field in resources:
                select += f":{name}={resources[field]}{suffix}"
        args += ["-l", "select=" + select]
    if timeout is not None:
        seconds = math.ceil(timeout)
        args += ["-l", f"walltime={seconds//3600:02}:{seconds//60%60:02}:{seconds%60:02}"]
    return "qsub", args + extra + [request["script"]]


def status(scheduler, request, journal):
    identity = request["scheduler_id"]
    result = {"scheduler_id": identity, "state": "unknown", "execution_finished": False}
    if scheduler == "slurm":
        records = [r for r in slurm_records(identity, since=journal.get("created_at")) if r["id"] == identity]
        if len(records) != 1:
            return {**result, "error": "scheduler record unavailable or ambiguous"}
        record = records[0]
        if record["request_id"] != request["request_id"]:
            raise ValueError("Slurm request identity mismatch")
        native = record["state"].split()[0].rstrip("+")
        state = {"PENDING": "queued", "CONFIGURING": "submitted", "RUNNING": "running",
                 "COMPLETING": "running", "SUSPENDED": "held", "COMPLETED": "succeeded",
                 "FAILED": "failed", "OUT_OF_MEMORY": "failed", "NODE_FAIL": "failed",
                 "BOOT_FAIL": "failed", "DEADLINE": "timed_out", "TIMEOUT": "timed_out",
                 "CANCELLED": "cancelled", "PREEMPTED": "failed"}.get(native, "unknown")
        code = None
        if "exit" in record:
            exit_code, signal = map(int, record["exit"].split(":"))
            code = 128 + signal if signal else exit_code
        if state == "succeeded" and code != 0:
            state = "failed" if code is not None else "unknown"
    else:
        records = [r for r in pbs_records(scheduler, identity) if r["id"] == identity]
        if len(records) != 1:
            return {**result, "error": "scheduler record unavailable or ambiguous"}
        record = records[0]
        if pbs_request(record) != request["request_id"]:
            raise ValueError("PBS request identity mismatch")
        native = record.get("job_state")
        code = record.get("Exit_status", record.get("exit_status"))
        code = int(code) if code is not None else None
        state = {"Q": "queued", "W": "queued", "H": "held", "R": "running", "E": "running",
                 "T": "submitted", "S": "held", "B": "running"}.get(native, "unknown")
        if native in {"F", "C"}:
            state = "succeeded" if code == 0 else "cancelled" if journal.get("cancellation_requested") else "failed" if code is not None else "unknown"
    finished = state in {"succeeded", "failed", "cancelled", "timed_out"}
    if finished:
        marker = Path(request["cwd"]) / "status.state"
        if marker.is_file() and marker.read_text().strip() == "timed_out":
            state = "timed_out"
    return {**result, "state": state, "exit_code": code, "execution_finished": finished,
            "diagnostics": {"scheduler_state": native, "scheduler_record": record}}


def handle(scheduler, request):
    if request.get("schema_version") != PROTOCOL:
        raise ValueError("unsupported external Job protocol")
    action = request["action"]
    if action == "probe":
        names = ("sbatch", "squeue", "sacct", "scancel") if scheduler == "slurm" else ("qsub", "qstat", "qdel")
        missing = [name for name in names if not shutil.which(os.environ.get("CORAGENT_" + name.upper(), name))]
        return {"available": not missing, "error": ", ".join(missing) or None}
    if not re.fullmatch(r"coragent-[a-f0-9]{64}", request["request_id"]):
        raise ValueError("invalid request_id")
    folder = Path(request["cwd"]) / ".coragent"
    # Staging creates this private directory before the handler is invoked.
    path = folder / "batch-submission.json"
    with (folder / "batch-submission.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        journal = json.loads(path.read_text()) if path.exists() else {}
        if journal and (journal["request_id"] != request["request_id"] or journal["scheduler"] != scheduler):
            raise ValueError("submission journal identity mismatch")
        if action == "recover":
            identity = recover(scheduler, request, journal)
            if identity and journal and not journal.get("scheduler_id"):
                journal = {**journal, "scheduler_id": identity}
                save(path, journal)
            return {"found": bool(identity), **({"scheduler_id": identity} if identity else {})}
        if action == "submit":
            if journal:
                identity = recover(scheduler, request, journal)
                if identity:
                    if not journal.get("scheduler_id"):
                        save(path, {**journal, "scheduler_id": identity})
                    return {"scheduler_id": identity}
                raise RuntimeError("submission outcome unresolved; inspect scheduler history before creating another Job")
            name, args = submit_arguments(scheduler, request)
            journal = {"request_id": request["request_id"], "scheduler": scheduler,
                       "created_at": datetime.now().strftime("%Y-%m-%dT%H:%M:%S")}
            save(path, journal)
            output = checked(command(name, *args, cwd=request["cwd"])).strip()
            identity = output.split(";", 1)[0] if scheduler == "slurm" else output
            pattern = r"[1-9][0-9]*" if scheduler == "slurm" else r"[1-9][0-9]*(?:\.[A-Za-z0-9_.-]+)?"
            if not re.fullmatch(pattern, identity):
                raise ValueError("invalid submission response; recover by request_id")
            save(path, {**journal, "scheduler_id": identity})
            return {"scheduler_id": identity}
        identity = request["scheduler_id"]
        recovered = recover(scheduler, request, journal)
        if recovered != identity:
            raise ValueError("scheduler identity does not match submission journal")
        if journal and not journal.get("scheduler_id"):
            journal = {**journal, "scheduler_id": identity}
            save(path, journal)
        if action == "status":
            return status(scheduler, request, journal)
        if action == "cancel":
            current = status(scheduler, request, journal)
            if current["execution_finished"]:
                return {"scheduler_id": identity, "accepted": True}
            checked(command("scancel" if scheduler == "slurm" else "qdel", identity))
            save(path, {**journal, "cancellation_requested": True})
            return {"scheduler_id": identity, "accepted": True}
        raise ValueError("unknown action")


def main():
    try:
        scheduler = sys.argv[1]
        if scheduler not in {"pbs", "torque", "slurm"}:
            raise ValueError("select pbs, torque or slurm")
        response = handle(scheduler, json.load(sys.stdin))
        print(json.dumps({"schema_version": PROTOCOL, **response}))
    except Exception as error:
        print(str(error), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
