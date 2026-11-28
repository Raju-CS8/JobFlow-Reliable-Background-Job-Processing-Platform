"""Worker tests (in-process): retries end to end, crash recovery, graceful shutdown."""

import threading
import time

from jobflow.domain.job import Priority
from jobflow.domain.retry import RetryPolicy
from jobflow.processors.registry import build_default_registry
from jobflow.worker.worker import Worker, WorkerConfig
from tests.helpers import add_job, attempt_rows, expire_lease, job_row, query, wait_until

CONFIG = WorkerConfig(
    lease_seconds=5.0,
    heartbeat_interval_seconds=0.5,
    job_timeout_seconds=30.0,
    poll_interval_seconds=0.05,
    reaper_interval_seconds=0.1,
    retry_policy=RetryPolicy(base_seconds=0.05, max_seconds=0.05, jitter=False),
)


def make_worker(repo, worker_id="test-worker"):
    return Worker(repo=repo, registry=build_default_registry(), config=CONFIG, worker_id=worker_id)


def drain(worker, timeout=10.0):
    """Run until nothing is runnable *and* nothing is waiting to retry."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if worker.run_once() is None:
            pending = query(
                "SELECT count(*) AS n FROM jobs WHERE status IN ('PENDING','RETRYING','RUNNING')"
            )[0]["n"]
            if pending == 0:
                return
            time.sleep(0.02)
    raise AssertionError("queue did not drain in time")


def test_high_priority_jobs_finish_first(repo):
    low = add_job(repo, priority=Priority.LOW)
    high = add_job(repo, priority=Priority.HIGH)
    normal = add_job(repo, priority=Priority.NORMAL)
    drain(make_worker(repo))
    done = sorted([low, normal, high], key=lambda j: job_row(j.id)["completed_at"])
    assert [j.id for j in done] == [high.id, normal.id, low.id]


def test_flaky_job_is_retried_automatically_until_it_succeeds(repo):
    """Resume claim 'automatic retries': previously jobs stuck in RETRYING forever."""
    job = add_job(repo, job_type="flaky", payload={"fail_times": 2}, max_attempts=3)
    drain(make_worker(repo))
    row = job_row(job.id)
    assert row["status"] == "COMPLETED" and row["result"] == {"succeeded_on_attempt": 3}
    assert row["attempt_count"] == 3
    assert [a["status"] for a in attempt_rows(job.id)] == ["RETRYING", "RETRYING", "COMPLETED"]


def test_job_fails_for_good_when_attempts_run_out(repo):
    job = add_job(repo, job_type="flaky", payload={"fail_times": 5}, max_attempts=3)
    drain(make_worker(repo))
    row = job_row(job.id)
    assert row["status"] == "FAILED" and row["attempt_count"] == 3
    assert "Gave up after 3 attempts" in row["error"]


def test_stuck_job_is_recovered_and_does_not_block_healthy_jobs(repo):
    """Regression for the bug where one stuck job made every worker crash before claiming."""
    stuck = add_job(repo, job_type="sleep", payload={"seconds": 0})
    repo.claim_next("crashed-worker", 60)
    expire_lease(stuck.id)  # the worker died; its lease ran out
    healthy = add_job(repo, job_type="sleep", payload={"seconds": 0})

    worker = make_worker(repo)
    assert worker.reap_expired() == 1
    drain(worker)

    assert job_row(healthy.id)["status"] == "COMPLETED"
    assert job_row(stuck.id)["status"] == "COMPLETED"
    assert [a["status"] for a in attempt_rows(stuck.id)] == ["ABANDONED", "COMPLETED"]


def test_run_loop_processes_jobs_and_stops_gracefully(repo):
    jobs = [add_job(repo, job_type="sleep", payload={"seconds": 0}) for _ in range(5)]
    worker = make_worker(repo)
    thread = threading.Thread(target=worker.run, kwargs={"install_signal_handlers": False})
    thread.start()
    try:
        assert wait_until(
            lambda: all(job_row(j.id)["status"] == "COMPLETED" for j in jobs), timeout=15
        )
    finally:
        worker.stop()
        thread.join(timeout=10)
    assert not thread.is_alive()


def test_loop_survives_database_trouble(repo):
    class FlakyRepo:
        """claim_next fails twice (DB restarting), then behaves."""

        def __init__(self, inner):
            self.inner, self.calls = inner, 0

        def claim_next(self, *a, **kw):
            self.calls += 1
            if self.calls <= 2:
                raise ConnectionError("db restarting")
            return self.inner.claim_next(*a, **kw)

        def __getattr__(self, name):
            return getattr(self.inner, name)

    job = add_job(repo, job_type="sleep", payload={"seconds": 0})
    worker = Worker(repo=FlakyRepo(repo), registry=build_default_registry(), config=CONFIG, worker_id="w")
    thread = threading.Thread(target=worker.run, kwargs={"install_signal_handlers": False})
    thread.start()
    try:
        assert wait_until(lambda: job_row(job.id)["status"] == "COMPLETED", timeout=15)
    finally:
        worker.stop()
        thread.join(timeout=10)
