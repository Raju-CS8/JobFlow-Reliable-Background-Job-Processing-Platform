"""Repository interface: everything the application needs from the job store."""

import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Literal

from jobflow.domain.job import Job, JobAttempt, JobStatus
from jobflow.domain.retry import RetryPolicy


@dataclass(frozen=True)
class ReapedJob:
    """A job whose worker disappeared (lease expired) and what was done about it."""

    job_id: uuid.UUID
    attempt_number: int
    outcome: Literal["requeued", "failed"]


class JobRepository(ABC):
    """Persistence contract.

    Every method that changes a job's state *after it was claimed* takes ``worker_id`` and
    ``attempt_number`` and returns ``False`` when the caller no longer owns that attempt
    (its lease expired and the job was recovered or re-claimed). This is "fencing": a slow or
    partitioned worker can never overwrite the outcome of a newer attempt.
    """

    # -- producers / readers ----------------------------------------------------------
    @abstractmethod
    def add(self, job: Job) -> tuple[Job, bool]:
        """Insert a job. Returns ``(job, created)``.

        If ``job.idempotency_key`` already exists, nothing is inserted and the existing job
        is returned with ``created=False``.
        """

    @abstractmethod
    def get(self, job_id: uuid.UUID) -> Job | None: ...

    @abstractmethod
    def get_attempts(self, job_id: uuid.UUID) -> list[JobAttempt]: ...

    @abstractmethod
    def list_jobs(
        self, *, limit: int, offset: int, status: JobStatus | None = None
    ) -> tuple[list[Job], int]:
        """Newest first. Returns ``(page, total_matching)``."""

    @abstractmethod
    def stats(self) -> dict[str, int]:
        """Job counts per status (all five statuses always present) plus ``total``."""

    # -- worker side ------------------------------------------------------------------
    @abstractmethod
    def claim_next(self, worker_id: str, lease_seconds: float) -> Job | None:
        """Atomically claim the best runnable job and start a new attempt.

        Runnable = PENDING/RETRYING with ``available_at <= now``. Order: priority (high first),
        then availability time (oldest first). Safe under any number of concurrent workers.
        """

    @abstractmethod
    def heartbeat(
        self, job_id: uuid.UUID, worker_id: str, attempt_number: int, lease_seconds: float
    ) -> bool:
        """Extend the lease. ``False`` means the lease was lost."""

    @abstractmethod
    def complete(
        self, job_id: uuid.UUID, worker_id: str, attempt_number: int, result: dict
    ) -> bool: ...

    @abstractmethod
    def fail(
        self, job_id: uuid.UUID, worker_id: str, attempt_number: int, error: str
    ) -> bool: ...

    @abstractmethod
    def schedule_retry(
        self,
        job_id: uuid.UUID,
        worker_id: str,
        attempt_number: int,
        error: str,
        delay_seconds: float,
    ) -> bool: ...

    @abstractmethod
    def reap_expired(self, policy: RetryPolicy, limit: int = 100) -> list[ReapedJob]:
        """Recover RUNNING jobs whose lease expired (crashed/partitioned workers)."""
