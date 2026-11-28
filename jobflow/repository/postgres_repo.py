"""PostgreSQL implementation of the job repository.

Concurrency techniques used here
--------------------------------
1. **Claiming** - one ``UPDATE ... FROM (SELECT ... FOR UPDATE SKIP LOCKED LIMIT 1)``.
   ``FOR UPDATE`` locks the chosen row, ``SKIP LOCKED`` makes competing workers skip rows
   another worker is claiming instead of waiting, so workers never block or double-claim.
   Selecting, marking RUNNING, incrementing the attempt counter, setting the lease and writing
   the attempt-history row all happen in one transaction: a crash cannot leave a half-claimed job.
2. **Fencing / compare-and-set** - state changes after claiming are
   ``UPDATE ... WHERE id=? AND status='RUNNING' AND claimed_by=? AND attempt_count=?``.
   Zero rows updated means the caller lost ownership; its result is discarded.
3. **Idempotent insert** - ``INSERT ... ON CONFLICT (idempotency_key) DO NOTHING``.
4. **Database clock** - every timestamp comes from ``now()`` on the server, so workers on
   different machines cannot disagree about lease expiry.
"""

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta
from typing import Any

from sqlalchemy import func, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session, sessionmaker

from jobflow.db.models import Job as JobModel
from jobflow.db.models import JobAttempt as JobAttemptModel
from jobflow.domain.job import (
    AttemptStatus,
    Job,
    JobAttempt,
    JobStatus,
    Priority,
    assert_transition,
)
from jobflow.domain.retry import RetryPolicy
from jobflow.repository.base import JobRepository, ReapedJob

MAX_ERROR_LENGTH = 10_000

_CLAIM_SQL = text(
    """
    WITH next AS MATERIALIZED (
        SELECT id
        FROM jobs
        WHERE status IN ('PENDING', 'RETRYING')
          AND available_at <= now()
        ORDER BY priority DESC, available_at ASC, created_at ASC
        FOR UPDATE SKIP LOCKED
        LIMIT 1
    )
    UPDATE jobs AS j
    SET status = 'RUNNING',
        claimed_by = :worker_id,
        attempt_count = j.attempt_count + 1,
        started_at = now(),
        completed_at = NULL,
        lease_expires_at = now() + :lease * interval '1 second',
        updated_at = now()
    FROM next
    WHERE j.id = next.id
    RETURNING j.*
    """
)


def _truncate(message: str) -> str:
    if len(message) <= MAX_ERROR_LENGTH:
        return message
    return message[: MAX_ERROR_LENGTH - 15] + "... [truncated]"


def _to_domain(row: Any) -> Job:
    """Map an ORM row or a RETURNING row (same attribute names) to a domain Job."""
    get = row.get if isinstance(row, dict) else (lambda name: getattr(row, name))
    return Job(
        id=get("id"),
        job_type=get("job_type"),
        payload=get("payload"),
        priority=Priority.from_rank(get("priority")),
        status=JobStatus(get("status")),
        max_attempts=get("max_attempts"),
        attempt_count=get("attempt_count"),
        result=get("result"),
        error=get("error"),
        claimed_by=get("claimed_by"),
        idempotency_key=get("idempotency_key"),
        available_at=get("available_at"),
        lease_expires_at=get("lease_expires_at"),
        created_at=get("created_at"),
        updated_at=get("updated_at"),
        started_at=get("started_at"),
        completed_at=get("completed_at"),
    )


class PostgresJobRepository(JobRepository):
    """Thread-safe: each operation uses its own short-lived session/transaction."""

    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self._session_factory = session_factory

    @contextmanager
    def _tx(self) -> Iterator[Session]:
        with self._session_factory() as session, session.begin():
            yield session

    # ------------------------------------------------------------------ producers/readers
    def add(self, job: Job) -> tuple[Job, bool]:
        values: dict[str, Any] = {
            "id": job.id,
            "job_type": job.job_type,
            "status": JobStatus.PENDING.value,
            "priority": job.priority.rank,
            "payload": job.payload,
            "max_attempts": job.max_attempts,
            "idempotency_key": job.idempotency_key,
        }
        # Timestamps default to the database clock; explicit values are for tests/backfills.
        if job.created_at is not None:
            values["created_at"] = values["updated_at"] = job.created_at
        available_at = job.available_at or job.created_at
        if available_at is not None:
            values["available_at"] = available_at

        statement = (
            pg_insert(JobModel)
            .values(**values)
            .on_conflict_do_nothing(index_elements=[JobModel.idempotency_key])
            .returning(JobModel)
        )
        with self._tx() as session:
            row = session.execute(statement).scalars().first()
            if row is not None:
                return _to_domain(row), True
            existing = session.execute(
                select(JobModel).where(JobModel.idempotency_key == job.idempotency_key)
            ).scalar_one()
            return _to_domain(existing), False

    def get(self, job_id: uuid.UUID) -> Job | None:
        with self._tx() as session:
            row = session.get(JobModel, job_id)
            return _to_domain(row) if row is not None else None

    def get_attempts(self, job_id: uuid.UUID) -> list[JobAttempt]:
        with self._tx() as session:
            rows = session.scalars(
                select(JobAttemptModel)
                .where(JobAttemptModel.job_id == job_id)
                .order_by(JobAttemptModel.attempt_number)
            ).all()
            return [
                JobAttempt(
                    attempt_number=r.attempt_number,
                    status=AttemptStatus(r.status),
                    worker_id=r.worker_id,
                    error=r.error,
                    started_at=r.started_at,
                    finished_at=r.finished_at,
                )
                for r in rows
            ]

    def list_jobs(
        self, *, limit: int, offset: int, status: JobStatus | None = None
    ) -> tuple[list[Job], int]:
        filters = [JobModel.status == status.value] if status is not None else []
        with self._tx() as session:
            total = session.scalar(select(func.count()).select_from(JobModel).where(*filters))
            rows = session.scalars(
                select(JobModel)
                .where(*filters)
                .order_by(JobModel.created_at.desc(), JobModel.id.desc())
                .limit(limit)
                .offset(offset)
            ).all()
            return [_to_domain(r) for r in rows], int(total or 0)

    def stats(self) -> dict[str, int]:
        counts = {status.value: 0 for status in JobStatus}
        with self._tx() as session:
            for status, count in session.execute(
                select(JobModel.status, func.count()).group_by(JobModel.status)
            ):
                counts[status] = count
        counts["total"] = sum(counts.values())
        return counts

    # ------------------------------------------------------------------------ worker side
    def claim_next(self, worker_id: str, lease_seconds: float) -> Job | None:
        with self._tx() as session:
            row = session.execute(
                _CLAIM_SQL, {"worker_id": worker_id, "lease": float(lease_seconds)}
            ).mappings().first()
            if row is None:
                return None
            session.add(
                JobAttemptModel(
                    id=uuid.uuid4(),
                    job_id=row["id"],
                    attempt_number=row["attempt_count"],
                    worker_id=worker_id,
                    status=AttemptStatus.RUNNING.value,
                    started_at=func.now(),
                )
            )
            return _to_domain(dict(row))

    def heartbeat(
        self, job_id: uuid.UUID, worker_id: str, attempt_number: int, lease_seconds: float
    ) -> bool:
        with self._tx() as session:
            result = session.execute(
                update(JobModel)
                .where(*self._owned(job_id, worker_id, attempt_number))
                .values(
                    lease_expires_at=func.now() + timedelta(seconds=lease_seconds),
                    updated_at=func.now(),
                )
                .execution_options(synchronize_session=False)
            )
            return result.rowcount == 1

    def complete(
        self, job_id: uuid.UUID, worker_id: str, attempt_number: int, result: dict
    ) -> bool:
        assert_transition(JobStatus.RUNNING, JobStatus.COMPLETED)
        return self._finish(
            job_id,
            worker_id,
            attempt_number,
            job_values={
                "status": JobStatus.COMPLETED.value,
                "result": result,
                "error": None,
                "completed_at": func.now(),
            },
            attempt_status=AttemptStatus.COMPLETED,
            attempt_error=None,
        )

    def fail(
        self, job_id: uuid.UUID, worker_id: str, attempt_number: int, error: str
    ) -> bool:
        assert_transition(JobStatus.RUNNING, JobStatus.FAILED)
        error = _truncate(error)
        return self._finish(
            job_id,
            worker_id,
            attempt_number,
            job_values={
                "status": JobStatus.FAILED.value,
                "error": error,
                "completed_at": func.now(),
            },
            attempt_status=AttemptStatus.FAILED,
            attempt_error=error,
        )

    def schedule_retry(
        self,
        job_id: uuid.UUID,
        worker_id: str,
        attempt_number: int,
        error: str,
        delay_seconds: float,
    ) -> bool:
        assert_transition(JobStatus.RUNNING, JobStatus.RETRYING)
        error = _truncate(error)
        return self._finish(
            job_id,
            worker_id,
            attempt_number,
            job_values={
                "status": JobStatus.RETRYING.value,
                "error": error,
                "available_at": func.now() + timedelta(seconds=delay_seconds),
            },
            attempt_status=AttemptStatus.RETRYING,
            attempt_error=error,
        )

    def reap_expired(self, policy: RetryPolicy, limit: int = 100) -> list[ReapedJob]:
        reaped: list[ReapedJob] = []
        with self._tx() as session:
            rows = session.scalars(
                select(JobModel)
                .where(JobModel.status == JobStatus.RUNNING.value)
                .where(JobModel.lease_expires_at < func.now())
                .order_by(JobModel.lease_expires_at)
                .limit(limit)
                .with_for_update(skip_locked=True)
            ).all()
            for row in rows:
                attempt_number = row.attempt_count
                message = (
                    f"worker {row.claimed_by!r} stopped responding "
                    f"(lease expired during attempt {attempt_number})"
                )
                session.execute(
                    update(JobAttemptModel)
                    .where(
                        JobAttemptModel.job_id == row.id,
                        JobAttemptModel.attempt_number == attempt_number,
                    )
                    .values(
                        status=AttemptStatus.ABANDONED.value,
                        error=message,
                        finished_at=func.now(),
                    )
                    .execution_options(synchronize_session=False)
                )
                row.lease_expires_at = None
                row.updated_at = func.now()
                if attempt_number >= row.max_attempts:
                    assert_transition(JobStatus.RUNNING, JobStatus.FAILED)
                    row.status = JobStatus.FAILED.value
                    row.error = f"{message}; no attempts left"
                    row.completed_at = func.now()
                    outcome = "failed"
                else:
                    assert_transition(JobStatus.RUNNING, JobStatus.RETRYING)
                    row.status = JobStatus.RETRYING.value
                    row.error = message
                    row.available_at = func.now() + timedelta(
                        seconds=policy.delay_seconds(attempt_number)
                    )
                    outcome = "requeued"
                reaped.append(ReapedJob(row.id, attempt_number, outcome))
        return reaped

    # ---------------------------------------------------------------------------- helpers
    @staticmethod
    def _owned(job_id: uuid.UUID, worker_id: str, attempt_number: int) -> tuple:
        """WHERE-clause proving the caller still owns the attempt (the fencing check)."""
        return (
            JobModel.id == job_id,
            JobModel.status == JobStatus.RUNNING.value,
            JobModel.claimed_by == worker_id,
            JobModel.attempt_count == attempt_number,
        )

    def _finish(
        self,
        job_id: uuid.UUID,
        worker_id: str,
        attempt_number: int,
        *,
        job_values: dict[str, Any],
        attempt_status: AttemptStatus,
        attempt_error: str | None,
    ) -> bool:
        with self._tx() as session:
            updated = session.execute(
                update(JobModel)
                .where(*self._owned(job_id, worker_id, attempt_number))
                .values(**job_values, lease_expires_at=None, updated_at=func.now())
                .execution_options(synchronize_session=False)
            )
            if updated.rowcount != 1:
                return False  # fenced: someone else owns (or finished) this job now
            session.execute(
                update(JobAttemptModel)
                .where(
                    JobAttemptModel.job_id == job_id,
                    JobAttemptModel.attempt_number == attempt_number,
                )
                .values(
                    status=attempt_status.value, error=attempt_error, finished_at=func.now()
                )
                .execution_options(synchronize_session=False)
            )
            return True
