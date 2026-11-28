"""Registry mapping ``job_type`` strings to processors."""

from functools import lru_cache

from jobflow.domain.exceptions import UnknownJobTypeError
from jobflow.processors.base import JobProcessor


class ProcessorRegistry:
    def __init__(self) -> None:
        self._processors: dict[str, JobProcessor] = {}

    def register(self, processor: JobProcessor) -> JobProcessor:
        job_type = processor.job_type
        if job_type in self._processors:
            raise ValueError(f"processor for {job_type!r} is already registered")
        self._processors[job_type] = processor
        return processor

    def get(self, job_type: str) -> JobProcessor:
        try:
            return self._processors[job_type]
        except KeyError:
            known = ", ".join(self.job_types()) or "none"
            raise UnknownJobTypeError(
                f"unknown job type {job_type!r}; supported types: {known}"
            ) from None

    def job_types(self) -> list[str]:
        return sorted(self._processors)

    def __contains__(self, job_type: object) -> bool:
        return job_type in self._processors


def build_default_registry() -> ProcessorRegistry:
    from jobflow.processors.diagnostics import FlakyProcessor, SleepProcessor
    from jobflow.processors.order_reconciliation import OrderReconciliationProcessor

    registry = ProcessorRegistry()
    registry.register(OrderReconciliationProcessor())
    registry.register(SleepProcessor())
    registry.register(FlakyProcessor())
    return registry


@lru_cache
def get_registry() -> ProcessorRegistry:
    return build_default_registry()
