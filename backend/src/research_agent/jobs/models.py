from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Mapping
import math

from .process_environment import validate_environment


class JobState(StrEnum):
    CREATED = "created"
    SUBMITTED = "submitted"
    RUNNING = "running"
    QUEUED = "queued"
    HELD = "held"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    TIMED_OUT = "timed_out"
    CANCELLED = "cancelled"
    UNKNOWN = "unknown"
    COLLECTED = "collected"


TERMINAL_JOB_STATES: frozenset[JobState] = frozenset({
    JobState.SUCCEEDED,
    JobState.FAILED,
    JobState.CANCELLED,
    JobState.TIMED_OUT,
})
COMPLETED_JOB_STATES: frozenset[JobState] = frozenset({
    *TERMINAL_JOB_STATES,
    JobState.COLLECTED,
})
ACTIVE_JOB_STATES: frozenset[JobState] = frozenset({
    JobState.CREATED,
    JobState.SUBMITTED,
    JobState.QUEUED,
    JobState.HELD,
    JobState.RUNNING,
    JobState.UNKNOWN,
})


_JOB_OUTPUT_FIELDS: frozenset[str] = frozenset({"path", "required", "media_type", "min_bytes", "recursive"})
RESERVED_JOB_PATHS: frozenset[str] = frozenset({
    "spec.json",
    "receipt.json",
    "status.json",
    "input_manifest.json",
    "supervisor.json",
    "remote.json",
    "cancel.request",
    ".coragent",
    ".scratch",
    "logs",
})


def check_output_input_overlap(input_rel_paths: tuple[str | Path, ...] | list[str | Path], outputs: tuple["JobOutput", ...] | list["JobOutput"]) -> None:
    """Reject any output that equals, encloses, or falls inside a staged input path."""
    inputs = [Path(item) for item in input_rel_paths if str(item) not in {"", "."}]
    if not inputs:
        return
    for output in outputs:
        out_path = Path(output.path)
        for inp_path in inputs:
            if out_path == inp_path or out_path.is_relative_to(inp_path) or inp_path.is_relative_to(out_path):
                raise ValueError(
                    f"job_output_overlaps_input: output {output.path!r} overlaps staged input {inp_path.as_posix()!r}"
                )


@dataclass(frozen=True)
class JobOutput:
    """An output explicitly requested by the caller."""

    path: str
    required: bool = False
    media_type: str | None = None
    min_bytes: int = 0
    recursive: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.path, str) or not self.path.strip() or "\0" in self.path:
            raise ValueError("each Job output requires a non-empty string path")
        if type(self.required) is not bool:
            raise ValueError("Job output required flag must be a boolean")
        if self.media_type is not None and (not isinstance(self.media_type, str) or not self.media_type.strip()):
            raise ValueError("Job output media_type must be a non-empty string or null")
        if type(self.min_bytes) is not int or self.min_bytes < 0:
            raise ValueError("min_bytes must be a nonnegative integer")
        if type(self.recursive) is not bool:
            raise ValueError("recursive output must be a boolean")
        path = Path(self.path)
        if path.is_absolute() or ".." in path.parts or path == Path("."):
            raise ValueError(f"job output path must stay below cwd: {self.path!r}")
        if self.path.endswith(("/", "\\")) and not self.recursive:
            raise ValueError(
                "output_directory_hint: job output path ends with a directory separator; "
                "set recursive=true or declare a file path"
            )

    @classmethod
    def from_dict(cls, row: object) -> "JobOutput":
        if not isinstance(row, Mapping):
            raise ValueError("each Job output must be an object")
        extra = set(row) - _JOB_OUTPUT_FIELDS
        if extra:
            raise ValueError(f"unsupported Job output fields: {', '.join(sorted(map(str, extra)))}")
        if "path" not in row:
            raise ValueError("each Job output requires a non-empty string path")
        return cls(
            path=row["path"],
            required=row.get("required", False),
            media_type=row.get("media_type"),
            min_bytes=row.get("min_bytes", 0),
            recursive=row.get("recursive", False),
        )


@dataclass(frozen=True)
class JobSpec:
    command: tuple[str, ...]
    cwd: Path
    job_id: str | None = None
    env: Mapping[str, str] = field(default_factory=dict)
    inputs: tuple[Path, ...] = ()
    outputs: tuple[JobOutput, ...] = ()
    stdin: Path | None = None
    timeout_seconds: float | None = None
    metadata: Mapping[str, object] = field(default_factory=dict)
    workspace_id: str | None = None

    def __post_init__(self) -> None:
        if 'submission_error' in self.metadata:
            raise ValueError('job_submission_error_runtime_only: submission evidence cannot be supplied by a caller')
        if not self.command or not all(isinstance(item, str) and item and '\0' not in item for item in self.command):
            raise ValueError("job command must contain at least one non-empty argument")
        if self.timeout_seconds is not None and (type(self.timeout_seconds) not in {int, float}
                or not math.isfinite(self.timeout_seconds) or self.timeout_seconds <= 0):
            raise ValueError("job timeout_seconds must be positive")
        validate_environment(self.env)
        for output in self.outputs:
            if not isinstance(output, JobOutput):
                raise ValueError("each JobSpec output must be a JobOutput")
        if self.inputs and self.outputs:
            cwd_resolved = self.cwd.resolve()
            rel_inputs: list[Path] = []
            for item in self.inputs:
                resolved = item.resolve()
                if resolved.is_relative_to(cwd_resolved):
                    rel = resolved.relative_to(cwd_resolved)
                    if rel != Path("."):
                        rel_inputs.append(rel)
                else:
                    rel_inputs.append(Path(item.name))
            check_output_input_overlap(rel_inputs, self.outputs)


@dataclass(frozen=True)
class JobReceipt:
    job_id: str
    platform: str
    submitted_at: str
    command: tuple[str, ...]
    cwd: str
    pid: int | None = None
    metadata: Mapping[str, object] = field(default_factory=dict)
    workspace_id: str | None = None


@dataclass(frozen=True)
class JobStatus:
    job_id: str
    state: JobState
    platform: str
    exit_code: int | None = None
    started_at: str | None = None
    finished_at: str | None = None
    error: str | None = None
    outputs: tuple[JobOutput, ...] = ()
    diagnostics: Mapping[str, object] = field(default_factory=dict)
