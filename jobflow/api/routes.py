"""HTTP routes.

Routes are plain ``def`` (not ``async def``): the database layer is synchronous, so FastAPI
runs them in its thread pool. An ``async def`` route doing blocking I/O would freeze the whole
event loop for every client.
"""

import json
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response, status

from jobflow.api.schemas import (
    JobAttemptResponse,
    JobDetailResponse,
    JobListResponse,
    JobResponse,
    JobSubmitRequest,
    JobSubmitResponse,
    JobTypesResponse,
    StatsResponse,
)
from jobflow.config import Settings, get_settings
from jobflow.db.database import check_database, get_session_factory
from jobflow.domain.exceptions import UnknownJobTypeError, ValidationError
from jobflow.domain.job import Job, JobStatus
from jobflow.processors.registry import ProcessorRegistry, get_registry
from jobflow.repository.base import JobRepository
from jobflow.repository.postgres_repo import PostgresJobRepository

router = APIRouter()


def get_repository() -> JobRepository:
    return PostgresJobRepository(get_session_factory())


def get_processor_registry() -> ProcessorRegistry:
    return get_registry()


def get_app_settings() -> Settings:
    return get_settings()


RepoDep = Annotated[JobRepository, Depends(get_repository)]
RegistryDep = Annotated[ProcessorRegistry, Depends(get_processor_registry)]
SettingsDep = Annotated[Settings, Depends(get_app_settings)]


@router.post(
    "/jobs",
    response_model=JobSubmitResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Submit a job",
    responses={
        200: {"description": "Idempotency-Key matched an existing identical job."},
        409: {"description": "Idempotency-Key was already used for a different request."},
        413: {"description": "Payload too large."},
        422: {"description": "Unknown job type or invalid payload."},
    },
)
def submit_job(
    request: JobSubmitRequest,
    response: Response,
    repo: RepoDep,
    registry: RegistryDep,
    settings: SettingsDep,
    idempotency_key: Annotated[
        str | None,
        Header(alias="Idempotency-Key", min_length=1, max_length=255),
    ] = None,
) -> JobSubmitResponse:
    """Persist a job and return immediately; workers execute it asynchronously.

    Send an ``Idempotency-Key`` header to make retries of this call safe: the same key with the
    same body returns the original job instead of creating a duplicate.
    """
    try:
        encoded = json.dumps(request.payload, allow_nan=False).encode()
    except ValueError:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY, "payload must be valid JSON (no NaN/Infinity)"
        ) from None
    if len(encoded) > settings.max_payload_bytes:
        raise HTTPException(
            status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            f"payload exceeds {settings.max_payload_bytes} bytes",
        )

    try:
        processor = registry.get(request.job_type)
        processor.validate_payload(request.payload)
    except (UnknownJobTypeError, ValidationError) as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc

    max_attempts = request.max_attempts or settings.default_max_attempts
    job = Job.create(
        job_type=request.job_type,
        payload=request.payload,
        priority=request.priority,
        max_attempts=max_attempts,
        idempotency_key=idempotency_key,
    )
    stored, created = repo.add(job)

    if not created:
        same = (
            stored.job_type == request.job_type
            and stored.payload == request.payload
            and stored.priority == request.priority
            and (request.max_attempts is None or stored.max_attempts == request.max_attempts)
        )
        if not same:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                "Idempotency-Key was already used with a different request",
            )
        response.status_code = status.HTTP_200_OK

    return JobSubmitResponse(
        id=stored.id,
        status=stored.status,
        created=created,
        message="Job submitted successfully" if created else "Duplicate request; existing job",
    )


@router.get("/jobs", response_model=JobListResponse, summary="List jobs (newest first)")
def list_jobs(
    repo: RepoDep,
    limit: Annotated[int, Query(ge=1, le=500)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    status_filter: Annotated[JobStatus | None, Query(alias="status")] = None,
) -> JobListResponse:
    jobs, total = repo.list_jobs(limit=limit, offset=offset, status=status_filter)
    return JobListResponse(
        jobs=[JobResponse.from_domain(j) for j in jobs],
        total_count=total,
        limit=limit,
        offset=offset,
    )


@router.get("/jobs/{job_id}", response_model=JobDetailResponse, summary="Job details + attempts")
def get_job(job_id: uuid.UUID, repo: RepoDep) -> JobDetailResponse:
    job = repo.get(job_id)
    if job is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"Job {job_id} not found")
    attempts = [JobAttemptResponse.from_domain(a) for a in repo.get_attempts(job_id)]
    return JobDetailResponse(**JobResponse.from_domain(job).model_dump(), attempts=attempts)


@router.get("/stats", response_model=StatsResponse, summary="Job counts by status")
def get_stats(repo: RepoDep) -> StatsResponse:
    counts = repo.stats()
    return StatsResponse(
        total_count=counts["total"],
        pending=counts[JobStatus.PENDING.value],
        running=counts[JobStatus.RUNNING.value],
        completed=counts[JobStatus.COMPLETED.value],
        failed=counts[JobStatus.FAILED.value],
        retrying=counts[JobStatus.RETRYING.value],
    )


@router.get("/job-types", response_model=JobTypesResponse, summary="Supported job types")
def job_types(registry: RegistryDep) -> JobTypesResponse:
    return JobTypesResponse(job_types=registry.job_types())


@router.get("/health", summary="Liveness probe (process is up)")
def health() -> dict[str, str]:
    return {"status": "healthy"}


@router.get("/ready", summary="Readiness probe (database reachable)")
def ready(response: Response) -> dict[str, str]:
    try:
        check_database()
    except Exception:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        return {"status": "unavailable"}
    return {"status": "ready"}
