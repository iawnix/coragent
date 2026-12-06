"""Domain agnostic durable job execution primitives.

The package deliberately knows nothing about scientific programs, parsers, or
provider registries.  A job is a command plus declared inputs and outputs.
Interpretation of those outputs belongs to the caller (usually a Skill).
"""

from .models import (
    ACTIVE_JOB_STATES,
    COMPLETED_JOB_STATES,
    JobOutput,
    JobReceipt,
    JobSpec,
    JobState,
    JobStatus,
    TERMINAL_JOB_STATES,
)
from .platform import ExecutionPlatform
from .external import ExternalJobPlatform
from .config import load_job_config, platforms_from_config
from .manager import JobManager

__all__ = [
    "ACTIVE_JOB_STATES", "COMPLETED_JOB_STATES", "TERMINAL_JOB_STATES",
    "ExecutionPlatform", "JobOutput", "JobReceipt", "JobManager", "JobSpec",
    "JobState", "JobStatus", "ExternalJobPlatform",
    "load_job_config", "platforms_from_config",
]
