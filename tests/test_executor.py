"""Executor tests: outcome classification, retries, and the failure modes that used to corrupt state."""

import time
from typing import Any

import pytest

from jobflow.domain.exceptions import PermanentError, RetryableError
from jobflow.domain.job import JobContext
from jobflow.domain.retry import RetryPolicy
from jobflow.processors.base import JobProcessor
from jobflow.processors.registry import ProcessorRegistry
from jobflow.worker.job_executor import ExecutionOutcome, ExecutorConfig, JobExecutor
from tests.helpers import add_job, attempt_rows, job_row, query

FAST = RetryPolicy(base_seconds=0.05, max_seconds=0.05, jitter=False)


def make_processor(name: str, fn):
    class _P(JobProcessor):
        job_type = name

        def process(self, payload: dict[str, Any], context: JobContext) -> dict[str, Any]:
            return fn(payload, context)

    return _P()


def raising(exc: Exception):
    def _raise(payload, context):
        raise exc

    return _raise


@pytest.fixture
def registry():
    reg = ProcessorRegistry()
    reg.register(make_processor("ok", lambda p, c: {"attempt": c.attempt_number}))
    reg.register(make_processor("permanent", raising(PermanentError("bad input"))))
    reg.register(make_processor("transient", raising(RetryableError("blip"))))
    reg.register(make_processor("boom", raising(RuntimeError("kaboom"))))
    reg.register(make_processor("badresult", lambda p, c: {"x": object()}))
    return reg


def make_executor(repo, registry, *, lease=5.0, heartbeat=0.1, timeout=30.0, worker="w1"):
    config = ExecutorConfig(lease, heartbeat, timeout, FAST)
    return JobExecutor(repo, registry, config, worker)


def run_one(repo, registry, job_type, **job_kwargs):
    job = add_job(repo, job_type=job_type, payload={}, **job_kwargs)
    claimed = repo.claim_next("w1", 5.0)
    outcome = make_executor(repo, registry).execute(claimed)
    return job, outcome


def test_success(repo, registry):
    job, outcome = run_one(repo, registry, "ok")
    assert outcome is ExecutionOutcome.COMPLETED
    assert job_row(job.id)["result"] == {"attempt": 1}
    assert [a["status"] for a in attempt_rows(job.id)] == ["COMPLETED"]


def test_permanent_error_fails_immediately_without_retry(repo, registry):
    job, outcome = run_one(repo, registry, "permanent", max_attempts=5)
    assert outcome is ExecutionOutcome.FAILED
    row = job_row(job.id)
    assert row["status"] == "FAILED" and row["error"] == "bad input"
    assert len(attempt_rows(job.id)) == 1


def test_unknown_job_type_is_a_permanent_failure(repo, registry):
    job, outcome = run_one(repo, registry, "no_such_type")
    assert outcome is ExecutionOutcome.FAILED
    assert "unknown job type" in job_row(job.id)["error"]


def test_transient_error_schedules_retry_with_backoff(repo, registry):
    job, outcome = run_one(repo, registry, "transient", max_attempts=3)
    assert outcome is ExecutionOutcome.RETRY_SCHEDULED
    row = job_row(job.id)
    assert row["status"] == "RETRYING" and row["error"] == "blip"
    assert row["available_at"] > row["updated_at"] - __import__("datetime").timedelta(seconds=1)


def test_retries_are_exhausted_then_job_fails(repo, registry):
    job = add_job(repo, job_type="transient", payload={}, max_attempts=2)
    executor = make_executor(repo, registry)
    assert executor.execute(repo.claim_next("w1", 5)) is ExecutionOutcome.RETRY_SCHEDULED
    time.sleep(0.15)
    assert executor.execute(repo.claim_next("w1", 5)) is ExecutionOutcome.FAILED
    row = job_row(job.id)
    assert row["status"] == "FAILED" and "Gave up after 2 attempts" in row["error"]
    assert [a["status"] for a in attempt_rows(job.id)] == ["RETRYING", "FAILED"]


def test_unexpected_exception_is_retried_not_lost(repo, registry):
    job, outcome = run_one(repo, registry, "boom", max_attempts=3)
    assert outcome is ExecutionOutcome.RETRY_SCHEDULED
    assert "RuntimeError: kaboom" in job_row(job.id)["error"]


def test_non_json_result_is_a_permanent_failure(repo, registry):
    job, outcome = run_one(repo, registry, "badresult")
    assert outcome is ExecutionOutcome.FAILED
    assert "not valid JSON" in job_row(job.id)["error"]


class FailingSaveRepo:
    """Delegates to the real repo but cannot save a successful result (simulates a DB blip)."""

    def __init__(self, inner):
        self._inner = inner

    def complete(self, *args, **kwargs):
        raise ConnectionError("database went away")

    def __getattr__(self, name):
        return getattr(self._inner, name)


def test_failure_while_saving_does_not_corrupt_state_and_is_recovered(repo, registry):
    """Regression: the old executor treated a save error as a processor failure and tried to
    mark an already-completed job as RETRYING. Now the job stays RUNNING until the reaper
    recovers it (at-least-once)."""
    job = add_job(repo, job_type="ok", payload={})
    claimed = repo.claim_next("w1", 5)
    outcome = make_executor(FailingSaveRepo(repo), registry).execute(claimed)
    assert outcome is ExecutionOutcome.SAVE_ERROR
    assert job_row(job.id)["status"] == "RUNNING"

    query("UPDATE jobs SET lease_expires_at = now() - interval '1 minute' WHERE id = :id", id=job.id)
    assert len(repo.reap_expired(FAST)) == 1
    assert job_row(job.id)["status"] == "RETRYING"
    time.sleep(0.1)
    second = make_executor(repo, registry, worker="w2")
    assert second.execute(repo.claim_next("w2", 5)) is ExecutionOutcome.COMPLETED
    assert [a["status"] for a in attempt_rows(job.id)] == ["ABANDONED", "COMPLETED"]


def test_result_is_discarded_when_the_lease_is_lost(repo, registry):
    job = add_job(repo, job_type="steal", payload={})

    def steal_ownership(payload, context):
        # Another worker takes over while we are busy (simulated directly in the database).
        query("UPDATE jobs SET claimed_by = 'other-worker' WHERE id = :id", id=job.id)
        time.sleep(0.5)  # long enough for a heartbeat to notice
        return {"late": True}

    registry.register(make_processor("steal", steal_ownership))
    outcome = make_executor(repo, registry).execute(repo.claim_next("w1", 5))
    assert outcome is ExecutionOutcome.DISCARDED
    row = job_row(job.id)
    assert row["status"] == "RUNNING" and row["claimed_by"] == "other-worker" and row["result"] is None


def test_hung_job_stops_renewing_its_lease_and_is_fenced_after_recovery(repo, registry):
    """job_timeout: after the limit we stop heartbeating, so a hung job gets recovered, and the
    hung worker's late result is thrown away instead of overwriting the new attempt."""
    job = add_job(repo, job_type="hang", payload={}, max_attempts=3)

    def hang(payload, context):
        time.sleep(1.4)
        return {"too": "late"}

    registry.register(make_processor("hang", hang))
    executor = make_executor(repo, registry, lease=0.6, heartbeat=0.1, timeout=0.3)
    claimed = repo.claim_next("w1", 0.6)

    import threading

    reaped: list = []
    threading.Timer(1.0, lambda: reaped.extend(repo.reap_expired(FAST))).start()
    outcome = executor.execute(claimed)

    assert reaped and reaped[0].outcome == "requeued"
    assert outcome is ExecutionOutcome.DISCARDED
    assert job_row(job.id)["status"] == "RETRYING"
    assert attempt_rows(job.id)[0]["status"] == "ABANDONED"


def test_attempt_that_overruns_the_time_limit_is_not_saved_as_success(repo, registry):
    """A late result from a timed-out attempt must be treated as a failure, not as success."""

    def slow(payload, context):
        time.sleep(0.9)
        return {"looks": "successful"}

    registry.register(make_processor("slow", slow))
    job = add_job(repo, job_type="slow", payload={}, max_attempts=3)
    executor = make_executor(repo, registry, lease=5.0, heartbeat=0.1, timeout=0.3)
    outcome = executor.execute(repo.claim_next("w1", 5.0))

    assert outcome is ExecutionOutcome.RETRY_SCHEDULED
    row = job_row(job.id)
    assert row["status"] == "RETRYING" and row["result"] is None
    assert "time limit" in row["error"]
