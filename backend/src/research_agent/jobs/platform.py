from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any

from .log_reader import DEFAULT_JOB_LOGS_LIMIT
from .models import JobReceipt, JobSpec, JobStatus


class ExecutionPlatform(ABC):
    """Execution adapter contract shared by local and remote platforms."""

    name: str
    target_config_digest: str | None = None
    driver: str | None = None
    scope: str = "local"
    cluster_name: str | None = None

    @abstractmethod
    def probe(self, spec: JobSpec) -> dict[str, Any]:
        """Return observations needed before submission; never run the job."""

    @abstractmethod
    def start(self, spec: JobSpec) -> JobReceipt:
        """Stage and submit one job."""

    @abstractmethod
    def status(self, receipt: JobReceipt) -> JobStatus: ...

    @abstractmethod
    def collect(self, receipt: JobReceipt) -> dict[str, Any]: ...

    @abstractmethod
    def cancel(self, receipt: JobReceipt) -> JobStatus: ...

    def reconcile(self, receipt: JobReceipt) -> JobStatus:
        """Reconcile after a runtime restart; adapters may override."""
        return self.status(receipt)

    def logs(
        self,
        receipt: JobReceipt,
        *,
        stream: str = "stdout",
        offset: int | None = None,
        limit: int = DEFAULT_JOB_LOGS_LIMIT,
        identity: str | None = None,
    ) -> dict[str, Any]:
        """Read a bounded slice of one Job log stream without mutating execution state."""
        raise NotImplementedError(f"{self.name} does not support incremental Job log reads")
