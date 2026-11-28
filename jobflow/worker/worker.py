"""Worker process: claim -> execute -> repeat, plus crash recovery and graceful shutdown."""

import logging
import os
import random
import signal
import socket
import threading
import time
import uuid
from dataclasses import dataclass

from jobflow.config import Settings, get_settings
from jobflow.db.database import get_session_factory
from jobflow.domain.retry import RetryPolicy
from jobflow.processors.registry import ProcessorRegistry, get_registry
from jobflow.repository.base import JobRepository
from jobflow.repository.postgres_repo import PostgresJobRepository
from jobflow.worker.job_executor import ExecutionOutcome, ExecutorConfig, JobExecutor

logger = logging.getLogger(__name__)

_MAX_ERROR_BACKOFF_SECONDS = 30.0


@dataclass(frozen=True)
class WorkerConfig:
    lease_seconds: float = 60.0
    heartbeat_interval_seconds: float = 20.0
    job_timeout_seconds: float = 900.0
    poll_interval_seconds: float = 1.0
    reaper_interval_seconds: float = 15.0
    retry_policy: RetryPolicy = RetryPolicy()

    @classmethod
    def from_settings(cls, settings: Settings) -> "WorkerConfig":
        return cls(
            lease_seconds=settings.lease_seconds,
            heartbeat_interval_seconds=settings.effective_heartbeat_interval,
            job_timeout_seconds=settings.job_timeout_seconds,
            poll_interval_seconds=settings.poll_interval_seconds,
            reaper_interval_seconds=settings.reaper_interval_seconds,
            retry_policy=RetryPolicy(settings.retry_base_seconds, settings.retry_max_seconds),
        )


def default_worker_id() -> str:
    """Unique per process *instance*: host + pid + random suffix (pids get reused)."""
    return f"{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:6]}"


class Worker:
    """Single-threaded job runner. Run several processes for parallelism."""

    def __init__(
        self,
        repo: JobRepository | None = None,
        registry: ProcessorRegistry | None = None,
        config: WorkerConfig | None = None,
        worker_id: str | None = None,
    ) -> None:
        self.worker_id = worker_id or default_worker_id()
        self.config = config or WorkerConfig.from_settings(get_settings())
        self._repo = repo or PostgresJobRepository(get_session_factory())
        self._registry = registry or get_registry()
        self._executor = JobExecutor(
            self._repo,
            self._registry,
            ExecutorConfig(
                lease_seconds=self.config.lease_seconds,
                heartbeat_interval_seconds=self.config.heartbeat_interval_seconds,
                job_timeout_seconds=self.config.job_timeout_seconds,
                retry_policy=self.config.retry_policy,
            ),
            self.worker_id,
        )
        self._stop = threading.Event()
        self._next_reap = 0.0  # monotonic time of the next recovery sweep

    # -- one unit of work -----------------------------------------------------------------
    def run_once(self) -> ExecutionOutcome | None:
        """Claim and execute at most one job. ``None`` means the queue had nothing runnable."""
        job = self._repo.claim_next(self.worker_id, self.config.lease_seconds)
        if job is None:
            return None
        logger.info(
            "claimed job",
            extra={
                "job_id": str(job.id),
                "job_type": job.job_type,
                "attempt": job.attempt_count,
                "worker_id": self.worker_id,
            },
        )
        return self._executor.execute(job)

    def reap_expired(self) -> int:
        """Recover jobs whose worker died. Safe to run from every worker concurrently."""
        reaped = self._repo.reap_expired(self.config.retry_policy)
        for item in reaped:
            logger.warning(
                "recovered job from dead worker",
                extra={
                    "job_id": str(item.job_id),
                    "attempt": item.attempt_number,
                    "outcome": item.outcome,
                    "worker_id": self.worker_id,
                },
            )
        return len(reaped)

    # -- main loop --------------------------------------------------------------------------
    def run(self, install_signal_handlers: bool = True) -> None:
        if install_signal_handlers:
            signal.signal(signal.SIGINT, self._handle_signal)
            signal.signal(signal.SIGTERM, self._handle_signal)
        logger.info("worker started", extra={"worker_id": self.worker_id})

        error_backoff = 1.0
        while not self._stop.is_set():
            try:
                self._reap_if_due()
                processed = self.run_once() is not None
                error_backoff = 1.0
            except Exception:
                # Infrastructure problem (e.g. database restarting): back off, never spin.
                logger.exception("worker iteration failed", extra={"worker_id": self.worker_id})
                self._stop.wait(error_backoff)
                error_backoff = min(error_backoff * 2, _MAX_ERROR_BACKOFF_SECONDS)
                continue
            if not processed:
                # Jitter keeps many idle workers from polling the database in lock-step.
                self._stop.wait(self.config.poll_interval_seconds * random.uniform(0.8, 1.2))
        logger.info("worker stopped", extra={"worker_id": self.worker_id})

    def stop(self) -> None:
        """Ask the loop to exit after the current job (graceful shutdown)."""
        self._stop.set()

    def _reap_if_due(self) -> None:
        now = time.monotonic()
        if now >= self._next_reap:
            self._next_reap = now + self.config.reaper_interval_seconds * random.uniform(0.8, 1.2)
            self.reap_expired()

    def _handle_signal(self, signum: int, frame: object) -> None:
        logger.info(
            "shutdown requested; finishing the current job",
            extra={"worker_id": self.worker_id, "signal": signum},
        )
        self._stop.set()
