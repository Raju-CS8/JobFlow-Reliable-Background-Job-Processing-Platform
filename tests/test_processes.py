"""End-to-end tests with REAL worker processes (the closest thing to production).

* Several workers race on one queue: nothing may run twice.
* A worker is killed with SIGKILL mid-job: another worker must recover and finish the job.
"""

import os
import signal
import subprocess
import sys

import pytest

from tests.conftest import ROOT
from tests.helpers import add_job, attempt_rows, job_row, query, wait_until

pytestmark = [
    pytest.mark.slow,
    pytest.mark.skipif(sys.platform == "win32", reason="uses POSIX signals"),
]


def start_worker(worker_id: str, **env_overrides: str) -> subprocess.Popen:
    env = {
        **os.environ,
        "JOBFLOW_POLL_INTERVAL_SECONDS": "0.05",
        "JOBFLOW_REAPER_INTERVAL_SECONDS": "0.5",
        "JOBFLOW_RETRY_BASE_SECONDS": "0.1",
        "JOBFLOW_RETRY_MAX_SECONDS": "0.1",
        "PYTHONPATH": str(ROOT),
        **env_overrides,
    }
    return subprocess.Popen(
        [sys.executable, "-m", "jobflow.cli", "worker", "--worker-id", worker_id],
        cwd=ROOT,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def test_concurrent_workers_never_run_a_job_twice(repo):
    job_ids = [add_job(repo, job_type="sleep", payload={"seconds": 0.1}).id for _ in range(60)]
    workers = [start_worker(f"proc-{i}") for i in range(4)]
    try:
        done = wait_until(
            lambda: query("SELECT count(*) AS n FROM jobs WHERE status = 'COMPLETED'")[0]["n"] == 60,
            timeout=90,
        )
        assert done, "jobs did not all complete"
    finally:
        for w in workers:
            w.send_signal(signal.SIGTERM)  # graceful shutdown
        exit_codes = [w.wait(timeout=20) for w in workers]

    assert exit_codes == [0, 0, 0, 0], "workers must exit cleanly on SIGTERM"
    for job_id in job_ids:
        assert job_row(job_id)["attempt_count"] == 1
        assert [a["status"] for a in attempt_rows(job_id)] == ["COMPLETED"]
    claimed_by = {job_row(j)["claimed_by"] for j in job_ids}
    assert len(claimed_by) >= 2, "work should be spread over several workers"


def test_killed_worker_is_recovered_by_another_worker(repo):
    job = add_job(repo, job_type="sleep", payload={"seconds": 2}, max_attempts=3)
    short_lease = {"JOBFLOW_LEASE_SECONDS": "1.5", "JOBFLOW_HEARTBEAT_INTERVAL_SECONDS": "0.3"}

    victim = start_worker("victim", **short_lease)
    survivor = None
    try:
        assert wait_until(lambda: job_row(job.id)["status"] == "RUNNING", timeout=30)
        victim.kill()  # SIGKILL: no cleanup, no goodbye - the harshest possible crash
        victim.wait(timeout=10)

        survivor = start_worker("survivor", **short_lease)
        assert wait_until(lambda: job_row(job.id)["status"] == "COMPLETED", timeout=60), (
            "job was not recovered after its worker was killed"
        )
    finally:
        if survivor:
            survivor.send_signal(signal.SIGTERM)
            survivor.wait(timeout=20)

    row = job_row(job.id)
    assert row["attempt_count"] == 2 and row["claimed_by"] == "survivor"
    attempts = attempt_rows(job.id)
    assert [(a["status"], a["worker_id"]) for a in attempts] == [
        ("ABANDONED", "victim"),
        ("COMPLETED", "survivor"),
    ]
