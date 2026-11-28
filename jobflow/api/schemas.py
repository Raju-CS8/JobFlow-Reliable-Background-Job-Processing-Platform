"""API request/response models (the public contract)."""

import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from jobflow.domain.job import Job, JobAttempt, JobStatus, Priority


class JobSubmitRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    job_type: str = Field(min_length=1, max_length=100)
    payload: dict[str, Any] = Field(default_factory=dict)
    priority: Priority = Priority.NORMAL
    max_attempts: int | None = Field(
        default=None, ge=1, le=10, description="Defaults to the server setting when omitted."
    )


class JobSubmitResponse(BaseModel):
    id: uuid.UUID
    status: JobStatus
    created: bool = Field(description="False when an Idempotency-Key matched an existing job.")
    message: str


class JobAttemptResponse(BaseModel):
    attempt_number: int
    status: str
    worker_id: str | None
    error: str | None
    started_at: datetime | None
    finished_at: datetime | None

    @classmethod
    def from_domain(cls, attempt: JobAttempt) -> "JobAttemptResponse":
        return cls(
            attempt_number=attempt.attempt_number,
            status=attempt.status.value,
            worker_id=attempt.worker_id,
            error=attempt.error,
            started_at=attempt.started_at,
            finished_at=attempt.finished_at,
        )


class JobResponse(BaseModel):
    id: uuid.UUID
    job_type: str
    status: JobStatus
    priority: Priority
    payload: dict[str, Any]
    result: dict[str, Any] | None
    error: str | None
    attempt_count: int
    max_attempts: int
    claimed_by: str | None
    created_at: datetime | None
    updated_at: datetime | None
    started_at: datetime | None
    completed_at: datetime | None
    next_attempt_at: datetime | None = Field(
        description="When a RETRYING job becomes runnable again; null otherwise."
    )

    @classmethod
    def from_domain(cls, job: Job) -> "JobResponse":
        return cls(
            id=job.id,
            job_type=job.job_type,
            status=job.status,
            priority=job.priority,
            payload=job.payload,
            result=job.result,
            error=job.error,
            attempt_count=job.attempt_count,
            max_attempts=job.max_attempts,
            claimed_by=job.claimed_by,
            created_at=job.created_at,
            updated_at=job.updated_at,
            started_at=job.started_at,
            completed_at=job.completed_at,
            next_attempt_at=job.available_at if job.status is JobStatus.RETRYING else None,
        )


class JobDetailResponse(JobResponse):
    attempts: list[JobAttemptResponse]


class JobListResponse(BaseModel):
    jobs: list[JobResponse]
    total_count: int
    limit: int
    offset: int


class StatsResponse(BaseModel):
    total_count: int
    pending: int
    running: int
    completed: int
    failed: int
    retrying: int


class JobTypesResponse(BaseModel):
    job_types: list[str]
