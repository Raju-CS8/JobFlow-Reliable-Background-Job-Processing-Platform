"""Test helpers: raw-SQL access so tests can verify the database independently of the repo."""

import time
import uuid
from collections.abc import Callable
from typing import Any

from sqlalchemy import text

from jobflow.db.database import get_engine
from jobflow.domain.job import Job, Priority
from jobflow.repository.base import JobRepository


def query(sql: str, **params: Any) -> list[dict[str, Any]]:
    with get_engine().begin() as connection:
        result = connection.execute(text(sql), params)
        return [dict(r) for r in result.mappings()] if result.returns_rows else []


def job_row(job_id: uuid.UUID) -> dict[str, Any]:
    return query("SELECT * FROM jobs WHERE id = :id", id=job_id)[0]


def attempt_rows(job_id: uuid.UUID) -> list[dict[str, Any]]:
    return query(
        "SELECT * FROM job_attempts WHERE job_id = :id ORDER BY attempt_number", id=job_id
    )


def expire_lease(job_id: uuid.UUID) -> None:
    query("UPDATE jobs SET lease_expires_at = now() - interval '1 minute' WHERE id = :id", id=job_id)


def add_job(
    repo: JobRepository,
    job_type: str = "order_reconciliation",
    payload: dict | None = None,
    priority: Priority = Priority.NORMAL,
    max_attempts: int = 3,
    idempotency_key: str | None = None,
) -> Job:
    job = Job.create(
        job_type,
        payload if payload is not None else {"orders": []},
        priority=priority,
        max_attempts=max_attempts,
        idempotency_key=idempotency_key,
    )
    stored, _ = repo.add(job)
    return stored


def wait_until(condition: Callable[[], bool], timeout: float = 15.0, interval: float = 0.05) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(interval)
    return condition()
