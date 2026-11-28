"""Job domain entity, enums and the state machine.

The allowed transitions are defined once (``ALLOWED_TRANSITIONS``). The persistence layer
enforces them atomically in SQL; this module is the readable specification and is what the
unit tests check.

    PENDING ──claim──▶ RUNNING ──▶ COMPLETED
                         │  ▲
                         │  └──claim (after back-off)── RETRYING
                         ├──▶ RETRYING   (transient failure, attempts left, or lease expired)
                         └──▶ FAILED     (permanent failure / attempts exhausted)
"""

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any

from jobflow.domain.exceptions import InvalidTransitionError


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class JobStatus(str, Enum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    RETRYING = "RETRYING"


class AttemptStatus(str, Enum):
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    RETRYING = "RETRYING"
    ABANDONED = "ABANDONED"  # the worker vanished; its lease expired


class Priority(str, Enum):
    LOW = "LOW"
    NORMAL = "NORMAL"
    HIGH = "HIGH"

    @property
    def rank(self) -> int:
        """Integer stored in the database; higher runs first."""
        return _PRIORITY_RANK[self]

    @classmethod
    def from_rank(cls, rank: int) -> "Priority":
        return _RANK_PRIORITY[rank]


_PRIORITY_RANK = {Priority.LOW: 0, Priority.NORMAL: 1, Priority.HIGH: 2}
_RANK_PRIORITY = {rank: priority for priority, rank in _PRIORITY_RANK.items()}

CLAIMABLE_STATUSES = frozenset({JobStatus.PENDING, JobStatus.RETRYING})
TERMINAL_STATUSES = frozenset({JobStatus.COMPLETED, JobStatus.FAILED})

ALLOWED_TRANSITIONS: dict[JobStatus, frozenset[JobStatus]] = {
    JobStatus.PENDING: frozenset({JobStatus.RUNNING}),
    JobStatus.RETRYING: frozenset({JobStatus.RUNNING}),
    JobStatus.RUNNING: frozenset({JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.RETRYING}),
    JobStatus.COMPLETED: frozenset(),
    JobStatus.FAILED: frozenset(),
}


def can_transition(current: JobStatus, target: JobStatus) -> bool:
    return target in ALLOWED_TRANSITIONS[current]


def assert_transition(current: JobStatus, target: JobStatus) -> None:
    if not can_transition(current, target):
        raise InvalidTransitionError(f"illegal transition {current.value} -> {target.value}")


@dataclass
class Job:
    """A unit of background work."""

    id: uuid.UUID
    job_type: str
    payload: dict[str, Any]
    priority: Priority = Priority.NORMAL
    status: JobStatus = JobStatus.PENDING
    max_attempts: int = 3
    attempt_count: int = 0  # attempts *started* (incremented when a worker claims the job)
    result: dict[str, Any] | None = None
    error: str | None = None
    claimed_by: str | None = None
    idempotency_key: str | None = None
    available_at: datetime | None = None
    lease_expires_at: datetime | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    started_at: datetime | None = None
    completed_at: datetime | None = None

    # -- construction --------------------------------------------------------------
    @classmethod
    def create(
        cls,
        job_type: str,
        payload: dict[str, Any],
        priority: Priority = Priority.NORMAL,
        max_attempts: int = 3,
        idempotency_key: str | None = None,
    ) -> "Job":
        if max_attempts < 1:
            raise ValueError("max_attempts must be >= 1")
        return cls(
            id=uuid.uuid4(),
            job_type=job_type,
            payload=payload,
            priority=priority,
            max_attempts=max_attempts,
            idempotency_key=idempotency_key,
        )

    # -- queries -------------------------------------------------------------------
    @property
    def is_terminal(self) -> bool:
        return self.status in TERMINAL_STATUSES

    @property
    def is_final_attempt(self) -> bool:
        """True when the attempt in progress is the last one allowed."""
        return self.attempt_count >= self.max_attempts

    # -- transitions (pure; persistence applies the same rules atomically in SQL) -----
    def mark_running(self, worker_id: str, now: datetime, lease_expires_at: datetime) -> None:
        assert_transition(self.status, JobStatus.RUNNING)
        self.status = JobStatus.RUNNING
        self.claimed_by = worker_id
        self.attempt_count += 1
        self.started_at = now
        self.lease_expires_at = lease_expires_at
        self.updated_at = now

    def mark_completed(self, result: dict[str, Any], now: datetime) -> None:
        assert_transition(self.status, JobStatus.COMPLETED)
        self.status = JobStatus.COMPLETED
        self.result = result
        self.error = None
        self.lease_expires_at = None
        self.completed_at = now
        self.updated_at = now

    def mark_failed(self, error: str, now: datetime) -> None:
        assert_transition(self.status, JobStatus.FAILED)
        self.status = JobStatus.FAILED
        self.error = error
        self.lease_expires_at = None
        self.completed_at = now
        self.updated_at = now

    def mark_retrying(self, error: str, available_at: datetime, now: datetime) -> None:
        assert_transition(self.status, JobStatus.RETRYING)
        self.status = JobStatus.RETRYING
        self.error = error
        self.available_at = available_at
        self.lease_expires_at = None
        self.updated_at = now


@dataclass(frozen=True)
class JobAttempt:
    """One execution attempt of a job (the audit trail)."""

    attempt_number: int
    status: AttemptStatus
    worker_id: str | None = None
    error: str | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None


@dataclass(frozen=True)
class JobContext:
    """Per-attempt information handed to a processor."""

    job_id: uuid.UUID
    attempt_number: int
    max_attempts: int
    extra: dict[str, Any] = field(default_factory=dict)
