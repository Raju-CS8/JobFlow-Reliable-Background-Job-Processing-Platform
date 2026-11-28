"""Lease heartbeat: keeps a running job's lease alive while the processor works.

Without it a job running longer than the lease would be mistaken for a crashed one and run
twice. With it, a lease only expires when the worker process really died (no more beats) -
or when the job exceeds ``job_timeout_seconds``, after which we deliberately stop renewing so a
hung job is eventually recovered by the reaper.
"""

import logging
import threading
import time
import uuid
from types import TracebackType

from jobflow.repository.base import JobRepository

logger = logging.getLogger(__name__)


class LeaseHeartbeat:
    def __init__(
        self,
        repo: JobRepository,
        job_id: uuid.UUID,
        worker_id: str,
        attempt_number: int,
        *,
        lease_seconds: float,
        interval_seconds: float,
        timeout_seconds: float,
    ) -> None:
        self._repo = repo
        self._job_id = job_id
        self._worker_id = worker_id
        self._attempt_number = attempt_number
        self._lease_seconds = lease_seconds
        self._interval = interval_seconds
        self._timeout = timeout_seconds
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._run, name=f"heartbeat-{job_id}", daemon=True
        )
        self.lease_lost = threading.Event()
        self.timed_out = threading.Event()

    def __enter__(self) -> "LeaseHeartbeat":
        self._thread.start()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self._stop.set()
        self._thread.join(timeout=5)

    def _run(self) -> None:
        started = time.monotonic()
        while not self._stop.wait(self._interval):
            if time.monotonic() - started > self._timeout:
                self.timed_out.set()
                logger.error(
                    "job exceeded its time limit; no longer renewing the lease",
                    extra={"job_id": str(self._job_id), "timeout_seconds": self._timeout},
                )
                return
            try:
                still_owned = self._repo.heartbeat(
                    self._job_id, self._worker_id, self._attempt_number, self._lease_seconds
                )
            except Exception:
                # A transient DB error must not kill the job: the lease is still valid until
                # it expires, and the next beat will try again.
                logger.warning(
                    "heartbeat failed; will retry",
                    exc_info=True,
                    extra={"job_id": str(self._job_id)},
                )
                continue
            if not still_owned:
                self.lease_lost.set()
                logger.warning(
                    "lease lost; the result of this attempt will be discarded",
                    extra={"job_id": str(self._job_id)},
                )
                return
