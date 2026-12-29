"""Shared read-only projection of persisted Job intents and observations."""
import re
from pathlib import Path

from .path_safety import path_has_symlink
from .transactions import read_json


def execution(root, job_id):
    path = Path(root) / 'operations/executions' / (job_id + '.json')
    if path_has_symlink(path):
        raise ValueError('execution_path_symlink')
    return read_json(path)


def list_execution_summaries(root: str | Path) -> list[dict]:
    """Read persisted job observations for research views, including interrupted dispatches."""
    root = Path(root)
    jobs_dir = root / "operations/jobs"
    executions_dir = root / "operations/executions"
    if path_has_symlink(jobs_dir):
        raise ValueError("job_path_symlink")
    if path_has_symlink(executions_dir):
        raise ValueError("execution_path_symlink")
    if not jobs_dir.is_dir():
        return []
    output = []
    for path in jobs_dir.glob("*.json"):
        if path_has_symlink(path):
            raise ValueError("job_path_symlink")
        intent = read_json(path)
        if not isinstance(intent, dict):
            continue
        job_id = intent.get("job_id")
        # Interrupted historical intents can have nonnumeric IDs. Only read
        # the matching observation within this directory.
        if job_id != path.stem or not re.fullmatch(r"job_[A-Za-z0-9_-]+", job_id):
            continue
        try:
            current = execution(root, job_id)
        except FileNotFoundError:
            current = {}
        if not isinstance(current, dict):
            current = {}
        row = {key: current.get(key, intent.get(key)) for key in (
            "job_id", "node_id", "node_revision", "state", "collection_state",
            "latest_result_receipt_ref", "error", "execution_conflict")}
        row["job_id"] = job_id
        row["state"] = current.get("state", "unknown")
        row["collection_state"] = current.get("collection_state", "not_collected")
        output.append(row)
    output.sort(key=lambda row: (0, int(row["job_id"][4:]))
                if re.fullmatch(r"job_[1-9][0-9]*", row["job_id"]) else (1, row["job_id"]))
    return output
