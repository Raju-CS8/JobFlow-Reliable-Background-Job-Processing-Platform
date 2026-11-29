"""Runs one claimed job and records the outcome.

Two deliberately separate phases
--------------------------------
1. *Run the processor* and classify what happened (success / permanent failure / transient
   failure). Only processor exceptions are classified here.
2. *Persist the outcome.* A failure while saving must **not** be mistaken for a processor
   failure (the original code did, and tried to "retry" jobs it had just completed). If saving
   fails, the job simply stays RUNNING; its lease expires and the reaper recovers it
   (at-least-once semantics).
"""

import json
import logging
from dataclasses import dataclass
from enum import Enum

from jobflow.domain.exceptions import PermanentError, RetryableError
from jobflow.domain.job import Job, JobContext
from jobflow.domain.retry import RetryPolicy
from jobflow.processors.registry import ProcessorRegistry
from jobflow.repository.base import JobRepository
from jobflow.worker.heartbeat import LeaseHeartbeat

logger = logging.getLogger(__name__)


class ExecutionOutcome(str, Enum):
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    RETRY_SCHEDULED = "RETRY_SCHEDULED"
    DISCARDED = "DISCARDED"  # we no longer owned the job; our result was thrown away
    SAVE_ERROR = "SAVE_ERROR"  # could not persist; the reaper will recover the job


@dataclass(frozen=True)
class _Success:
    result: dict


@dataclass(frozen=True)
class _Failure:
    message: str
    permanent: bool


@dataclass(frozen=True)
class ExecutorConfig:
    lease_seconds: float
    heartbeat_interval_seconds: float
    job_timeout_seconds: float
    retry_policy: RetryPolicy


class JobExecutor:
    def __init__(
        self,
        repo: JobRepository,
        registry: ProcessorRegistry,
        config: ExecutorConfig,
        worker_id: str,
    ) -> None:
        self._repo = repo
        self._registry = registry
        self._config = config
        self._worker_id = worker_id

    def execute(self, job: Job) -> ExecutionOutcome:
        """Run a job that this worker has just claimed (``job.attempt_count`` is its attempt)."""
        log_extra = {
            "job_id": str(job.id),
            "job_type": job.job_type,
            "attempt": job.attempt_count,
            "worker_id": self._worker_id,
        }
        with LeaseHeartbeat(
            self._repo,
            job.id,
            self._worker_id,
            job.attempt_count,
            lease_seconds=self._config.lease_seconds,
            interval_seconds=self._config.heartbeat_interval_seconds,
            timeout_seconds=self._config.job_timeout_seconds,
        ) as heartbeat:
            outcome = self._run_processor(job)

        if heartbeat.lease_lost.is_set():
            logger.warning("discarding result: lease was lost", extra=log_extra)
            return ExecutionOutcome.DISCARDED
        if heartbeat.timed_out.is_set():
            # We stopped renewing the lease because the job overran its time limit, so a
            # result that arrives now is not trusted, even if it looks successful.
            logger.warning("attempt exceeded its time limit", extra=log_extra)
            outcome = _Failure(
                f"Exceeded the job time limit of {self._config.job_timeout_seconds:g}s",
                permanent=False,
            )
        try:
            return self._persist(job, outcome, log_extra)
        except Exception:
            logger.exception(
                "could not save job outcome; lease will expire and the job will be recovered",
                extra=log_extra,
            )
            return ExecutionOutcome.SAVE_ERROR

    # -- phase 1: run & classify ------------------------------------------------------
    def _run_processor(self, job: Job) -> _Success | _Failure:
        context = JobContext(job.id, job.attempt_count, job.max_attempts)
        try:
            processor = self._registry.get(job.job_type)
            result = processor.process(job.payload, context)
            try:
                json.dumps(result, allow_nan=False)
            except (TypeError, ValueError) as exc:
                raise PermanentError(f"processor result is not valid JSON: {exc}") from exc
            return _Success(result)
        except PermanentError as exc:
            return _Failure(str(exc), permanent=True)
        except RetryableError as exc:
            return _Failure(str(exc), permanent=False)
        except Exception as exc:  # unexpected: could be transient, so allow retries
            logger.exception(
                "unexpected processor error",
                extra={"job_id": str(job.id), "job_type": job.job_type},
            )
            return _Failure(f"Unexpected error: {type(exc).__name__}: {exc}", permanent=False)

    # -- phase 2: persist ---------------------------------------------------------------
    def _persist(
        self, job: Job, outcome: _Success | _Failure, log_extra: dict
    ) -> ExecutionOutcome:
        attempt = job.attempt_count
        if isinstance(outcome, _Success):
            saved = self._repo.complete(job.id, self._worker_id, attempt, outcome.result)
            result = ExecutionOutcome.COMPLETED
        elif outcome.permanent:
            saved = self._repo.fail(job.id, self._worker_id, attempt, outcome.message)
            result = ExecutionOutcome.FAILED
        elif job.is_final_attempt:
            saved = self._repo.fail(
                job.id,
                self._worker_id,
                attempt,
                f"Gave up after {attempt} attempts: {outcome.message}",
            )
            result = ExecutionOutcome.FAILED
        else:
            delay = self._config.retry_policy.delay_seconds(attempt)
            saved = self._repo.schedule_retry(
                job.id, self._worker_id, attempt, outcome.message, delay
            )
            result = ExecutionOutcome.RETRY_SCHEDULED
            log_extra = {**log_extra, "retry_in_seconds": round(delay, 3)}

        if not saved:
            logger.warning(
                "discarding result: job is no longer owned by this attempt", extra=log_extra
            )
            return ExecutionOutcome.DISCARDED
        logger.info(f"job {result.value.lower()}", extra=log_extra)
        return result