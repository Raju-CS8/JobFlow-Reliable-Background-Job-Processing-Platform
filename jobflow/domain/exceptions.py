"""Domain-level exceptions.

The split between *retryable* and *permanent* failures drives the whole retry policy:
retrying a permanent failure only wastes capacity, giving up on a transient one loses work.
"""


class JobFlowError(Exception):
    """Base class for all JobFlow errors."""


class RetryableError(JobFlowError):
    """A transient failure (network blip, timeout, dependency briefly down). Will be retried."""


class PermanentError(JobFlowError):
    """A failure that retrying cannot fix (bad input, logic error). The job fails immediately."""


class ValidationError(PermanentError):
    """Input failed validation."""


class UnknownJobTypeError(PermanentError):
    """No processor is registered for the job type."""


class InvalidTransitionError(JobFlowError, ValueError):
    """An illegal job state transition was attempted."""
