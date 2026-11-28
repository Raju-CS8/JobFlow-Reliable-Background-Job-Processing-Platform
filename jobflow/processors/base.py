"""Processor interface: what a job type has to implement."""

from abc import ABC, abstractmethod
from typing import Any, ClassVar

from jobflow.domain.job import JobContext


class JobProcessor(ABC):
    """Executes one kind of job.

    Contract
    --------
    * ``process`` must be **idempotent**: the queue guarantees *at-least-once* execution, so
      the same job may run more than once (worker crash after the work but before the result
      was saved). Repeating it must not cause duplicate side effects.
    * Raise ``RetryableError`` for transient failures, ``PermanentError`` for hopeless ones.
      Any other exception is treated as a transient bug and retried until attempts run out.
    * The return value must be JSON-serialisable.
    """

    job_type: ClassVar[str]

    def validate_payload(self, payload: dict[str, Any]) -> None:  # noqa: B027 - optional hook
        """Fail fast at submission time. Raise ``ValidationError`` for a malformed payload."""

    @abstractmethod
    def process(self, payload: dict[str, Any], context: JobContext) -> dict[str, Any]:
        """Do the work and return the result."""
