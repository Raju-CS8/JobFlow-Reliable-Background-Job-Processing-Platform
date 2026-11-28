"""SQLAlchemy ORM models.

Design notes
------------
* ``timestamptz`` everywhere; "now" is always the *database* clock so that API servers and
  workers on different machines agree.
* ``priority`` is a small integer (0=LOW, 1=NORMAL, 2=HIGH) so it sorts correctly and can be
  served by an index (string priorities sort alphabetically: HIGH < LOW < NORMAL).
* ``available_at`` is the single "may run from" timestamp: new jobs get ``now()``, retries get
  ``now() + backoff``. The claim query is then one simple predicate.
* ``lease_expires_at`` + ``claimed_by`` + ``attempt_count`` implement leases and fencing: only
  the worker that holds the current attempt may finish the job.
"""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


class Job(Base):
    __tablename__ = "jobs"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    job_type: Mapped[str] = mapped_column(String(100), nullable=False)
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, server_default=text("'PENDING'")
    )
    priority: Mapped[int] = mapped_column(SmallInteger, nullable=False, server_default=text("1"))
    payload: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    result: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("3"))
    claimed_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    available_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    idempotency_key: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    attempts: Mapped[list["JobAttempt"]] = relationship(
        back_populates="job", cascade="all, delete-orphan", order_by="JobAttempt.attempt_number"
    )

    __table_args__ = (
        UniqueConstraint("idempotency_key", name="uq_jobs_idempotency_key"),
        CheckConstraint(
            "status IN ('PENDING', 'RUNNING', 'COMPLETED', 'FAILED', 'RETRYING')",
            name="ck_jobs_status",
        ),
        CheckConstraint("priority BETWEEN 0 AND 2", name="ck_jobs_priority"),
        CheckConstraint("attempt_count >= 0", name="ck_jobs_attempt_count"),
        CheckConstraint("max_attempts >= 1", name="ck_jobs_max_attempts"),
        # A RUNNING job must always be owned and leased; this makes "orphaned RUNNING" rows
        # impossible to create by accident.
        CheckConstraint(
            "status <> 'RUNNING' OR (claimed_by IS NOT NULL AND lease_expires_at IS NOT NULL)",
            name="ck_jobs_running_has_lease",
        ),
        # Serves the hot claim query: only claimable rows are indexed, in claim order.
        Index(
            "ix_jobs_claimable",
            text("priority DESC"),
            "available_at",
            "created_at",
            postgresql_where=text("status IN ('PENDING', 'RETRYING')"),
        ),
        # Serves the reaper: expired leases among RUNNING rows.
        Index(
            "ix_jobs_running_lease",
            "lease_expires_at",
            postgresql_where=text("status = 'RUNNING'"),
        ),
        Index("ix_jobs_created_at", text("created_at DESC")),
        Index("ix_jobs_status_created_at", "status", text("created_at DESC")),
    )


class JobAttempt(Base):
    __tablename__ = "job_attempts"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    job_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("jobs.id", ondelete="CASCADE"), nullable=False
    )
    attempt_number: Mapped[int] = mapped_column(Integer, nullable=False)
    worker_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    job: Mapped[Job] = relationship(back_populates="attempts")

    __table_args__ = (
        UniqueConstraint("job_id", "attempt_number", name="uq_job_attempts_job_id_attempt_number"),
        CheckConstraint(
            "status IN ('RUNNING', 'COMPLETED', 'FAILED', 'RETRYING', 'ABANDONED')",
            name="ck_job_attempts_status",
        ),
    )
