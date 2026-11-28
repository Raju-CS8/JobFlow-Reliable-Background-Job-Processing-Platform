"""Built-in diagnostic job types.

They exist so the platform's behaviour can be demonstrated and measured honestly:

* ``sleep``  - simulates work of a known duration (used by benchmarks and crash tests).
* ``flaky``  - fails with a transient error for the first N attempts, then succeeds
               (shows retries, back-off and attempt history end to end).
"""

import math
import time
from typing import Any

from jobflow.domain.exceptions import RetryableError, ValidationError
from jobflow.domain.job import JobContext
from jobflow.processors.base import JobProcessor


class SleepProcessor(JobProcessor):
    job_type = "sleep"
    MAX_SECONDS = 60.0

    def validate_payload(self, payload: dict[str, Any]) -> None:
        seconds = payload.get("seconds", 0)
        if isinstance(seconds, bool) or not isinstance(seconds, (int, float)):
            raise ValidationError("'seconds' must be a number")
        if not math.isfinite(seconds) or not 0 <= seconds <= self.MAX_SECONDS:
            raise ValidationError(f"'seconds' must be between 0 and {self.MAX_SECONDS:g}")

    def process(self, payload: dict[str, Any], context: JobContext) -> dict[str, Any]:
        self.validate_payload(payload)
        seconds = float(payload.get("seconds", 0))
        time.sleep(seconds)
        return {"slept_seconds": seconds}


class FlakyProcessor(JobProcessor):
    job_type = "flaky"
    MAX_FAIL_TIMES = 10

    def validate_payload(self, payload: dict[str, Any]) -> None:
        fail_times = payload.get("fail_times", 1)
        if isinstance(fail_times, bool) or not isinstance(fail_times, int):
            raise ValidationError("'fail_times' must be an integer")
        if not 0 <= fail_times <= self.MAX_FAIL_TIMES:
            raise ValidationError(f"'fail_times' must be between 0 and {self.MAX_FAIL_TIMES}")

    def process(self, payload: dict[str, Any], context: JobContext) -> dict[str, Any]:
        self.validate_payload(payload)
        fail_times = payload.get("fail_times", 1)
        if context.attempt_number <= fail_times:
            raise RetryableError(f"simulated transient failure on attempt {context.attempt_number}")
        return {"succeeded_on_attempt": context.attempt_number}
