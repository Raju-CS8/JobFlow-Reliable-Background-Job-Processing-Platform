"""Repository tests against real PostgreSQL: the queue's correctness guarantees."""

import time
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy.exc import IntegrityError

from jobflow.domain.job import AttemptStatus, Job, JobStatus, Priority
from jobflow.domain.retry import RetryPolicy
from tests.helpers import add_job, attempt_rows, expire_lease, job_row, query

NO_JITTER = RetryPolicy(base_seconds=0.05, max_seconds=0.05, jitter=False)


class TestAdd:
    def test_defaults_come_from_the_database_clock(self, repo):
        job = add_job(repo)
        assert job.status is JobStatus.PENDING and job.attempt_count == 0
        assert job.created_at.tzinfo is not None
        assert abs((datetime.now(timezone.utc) - job.created_at).total_seconds()) < 5
        assert job.available_at is not None

    def test_idempotency_key_returns_existing_job(self, repo):
        first, created1 = repo.add(Job.create("order_reconciliation", {"orders": []}, idempotency_key="k1"))
        second, created2 = repo.add(Job.create("order_reconciliation", {"orders": []}, idempotency_key="k1"))
        assert created1 and not created2
        assert first.id == second.id
        assert query("SELECT count(*) AS n FROM jobs")[0]["n"] == 1

    def test_jobs_without_a_key_never_conflict(self, repo):
        add_job(repo)
        add_job(repo)
        assert query("SELECT count(*) AS n FROM jobs")[0]["n"] == 2


class TestClaim:
    def test_empty_queue_returns_none(self, repo):
        assert repo.claim_next("w1", 60) is None

    def test_claim_starts_an_attempt_atomically(self, repo):
        job = add_job(repo)
        claimed = repo.claim_next("w1", 60)
        assert claimed.id == job.id and claimed.status is JobStatus.RUNNING
        assert claimed.attempt_count == 1 and claimed.claimed_by == "w1"
        row = job_row(job.id)
        assert row["lease_expires_at"] > datetime.now(timezone.utc) + timedelta(seconds=50)
        attempts = attempt_rows(job.id)
        assert [(a["attempt_number"], a["status"], a["worker_id"]) for a in attempts] == [
            (1, "RUNNING", "w1")
        ]

    def test_priority_then_fifo(self, repo):
        base = datetime.now(timezone.utc) - timedelta(minutes=10)
        ids = {}
        for name, prio, offset in [
            ("low", Priority.LOW, 0),
            ("normal_old", Priority.NORMAL, 1),
            ("normal_new", Priority.NORMAL, 2),
            ("high", Priority.HIGH, 3),
        ]:
            job = Job.create("order_reconciliation", {"orders": []}, priority=prio)
            job.created_at = base + timedelta(seconds=offset)
            ids[name] = repo.add(job)[0].id
        order = [repo.claim_next("w", 60).id for _ in range(4)]
        assert order == [ids["high"], ids["normal_old"], ids["normal_new"], ids["low"]]

    def test_only_claimable_statuses_are_claimed(self, repo):
        for status in ("RUNNING", "COMPLETED", "FAILED"):
            job = add_job(repo)
            query(
                "UPDATE jobs SET status = :s, claimed_by = 'x', "
                "lease_expires_at = now() + interval '1 hour' WHERE id = :id",
                s=status,
                id=job.id,
            )
        assert repo.claim_next("w", 60) is None

    def test_job_with_future_available_at_is_not_claimable_until_due(self, repo):
        job = add_job(repo)
        query("UPDATE jobs SET available_at = now() + interval '0.3 seconds' WHERE id = :id", id=job.id)
        assert repo.claim_next("w", 60) is None
        time.sleep(0.4)
        assert repo.claim_next("w", 60).id == job.id


class TestFencing:
    def test_owner_can_complete_and_history_is_recorded(self, repo):
        job = add_job(repo)
        repo.claim_next("w1", 60)
        assert repo.complete(job.id, "w1", 1, {"ok": True}) is True
        row = job_row(job.id)
        assert row["status"] == "COMPLETED" and row["result"] == {"ok": True}
        assert row["lease_expires_at"] is None and row["completed_at"] is not None
        assert attempt_rows(job.id)[0]["status"] == "COMPLETED"

    @pytest.mark.parametrize(("worker", "attempt"), [("intruder", 1), ("w1", 2)])
    def test_non_owner_cannot_change_state(self, repo, worker, attempt):
        job = add_job(repo)
        repo.claim_next("w1", 60)
        assert repo.complete(job.id, worker, attempt, {}) is False
        assert repo.fail(job.id, worker, attempt, "x") is False
        assert repo.schedule_retry(job.id, worker, attempt, "x", 1) is False
        assert repo.heartbeat(job.id, worker, attempt, 60) is False
        assert job_row(job.id)["status"] == "RUNNING"

    def test_cannot_finish_twice(self, repo):
        job = add_job(repo)
        repo.claim_next("w1", 60)
        assert repo.complete(job.id, "w1", 1, {}) is True
        assert repo.complete(job.id, "w1", 1, {}) is False
        assert repo.fail(job.id, "w1", 1, "late") is False
        assert job_row(job.id)["status"] == "COMPLETED"

    def test_fail_records_error(self, repo):
        job = add_job(repo)
        repo.claim_next("w1", 60)
        assert repo.fail(job.id, "w1", 1, "bad input")
        row = job_row(job.id)
        assert row["status"] == "FAILED" and row["error"] == "bad input"
        assert attempt_rows(job.id)[0]["error"] == "bad input"


class TestRetry:
    def test_retry_waits_for_backoff_then_becomes_attempt_two(self, repo):
        job = add_job(repo)
        repo.claim_next("w1", 60)
        assert repo.schedule_retry(job.id, "w1", 1, "blip", delay_seconds=0.3)
        row = job_row(job.id)
        assert row["status"] == "RETRYING" and row["error"] == "blip" and row["lease_expires_at"] is None
        assert repo.claim_next("w2", 60) is None  # still backing off
        time.sleep(0.4)
        again = repo.claim_next("w2", 60)
        assert again.id == job.id and again.attempt_count == 2
        assert [a["status"] for a in attempt_rows(job.id)] == ["RETRYING", "RUNNING"]


class TestHeartbeat:
    def test_heartbeat_extends_the_lease(self, repo):
        job = add_job(repo)
        repo.claim_next("w1", 1)
        before = job_row(job.id)["lease_expires_at"]
        assert repo.heartbeat(job.id, "w1", 1, 60) is True
        assert job_row(job.id)["lease_expires_at"] > before + timedelta(seconds=30)


class TestReaper:
    def test_requeues_job_of_dead_worker(self, repo):
        job = add_job(repo, max_attempts=3)
        repo.claim_next("dead-worker", 60)
        expire_lease(job.id)
        reaped = repo.reap_expired(NO_JITTER)
        assert [(r.job_id, r.attempt_number, r.outcome) for r in reaped] == [(job.id, 1, "requeued")]
        row = job_row(job.id)
        assert row["status"] == "RETRYING" and row["lease_expires_at"] is None
        assert attempt_rows(job.id)[0]["status"] == AttemptStatus.ABANDONED.value
        time.sleep(0.1)
        assert repo.claim_next("w2", 60).attempt_count == 2

    def test_fails_job_when_no_attempts_left(self, repo):
        job = add_job(repo, max_attempts=1)
        repo.claim_next("dead-worker", 60)
        expire_lease(job.id)
        assert [r.outcome for r in repo.reap_expired(NO_JITTER)] == ["failed"]
        row = job_row(job.id)
        assert row["status"] == "FAILED" and "no attempts left" in row["error"]

    def test_leaves_live_jobs_alone(self, repo):
        job = add_job(repo)
        repo.claim_next("alive", 60)
        assert repo.reap_expired(NO_JITTER) == []
        assert job_row(job.id)["status"] == "RUNNING"

    def test_old_owner_is_fenced_after_recovery(self, repo):
        job = add_job(repo)
        repo.claim_next("slow-worker", 60)
        expire_lease(job.id)
        repo.reap_expired(NO_JITTER)
        # the "dead" worker wakes up and tries to report success
        assert repo.complete(job.id, "slow-worker", 1, {"late": True}) is False
        assert job_row(job.id)["status"] == "RETRYING"


class TestReadModels:
    def test_stats_always_contain_every_status(self, repo):
        add_job(repo)
        stats = repo.stats()
        assert stats["PENDING"] == 1 and stats["total"] == 1
        assert {"RUNNING", "COMPLETED", "FAILED", "RETRYING"} <= stats.keys()

    def test_list_pagination_and_filter(self, repo):
        for _ in range(5):
            add_job(repo)
        page, total = repo.list_jobs(limit=2, offset=0)
        assert len(page) == 2 and total == 5
        _, completed_total = repo.list_jobs(limit=10, offset=0, status=JobStatus.COMPLETED)
        assert completed_total == 0
        newest_first = [j.created_at for j in repo.list_jobs(limit=5, offset=0)[0]]
        assert newest_first == sorted(newest_first, reverse=True)


class TestDatabaseConstraints:
    def test_running_job_must_have_owner_and_lease(self, repo):
        job = add_job(repo)
        with pytest.raises(IntegrityError):
            query("UPDATE jobs SET status = 'RUNNING' WHERE id = :id", id=job.id)

    def test_invalid_priority_rejected(self, repo):
        job = add_job(repo)
        with pytest.raises(IntegrityError):
            query("UPDATE jobs SET priority = 9 WHERE id = :id", id=job.id)

    def test_attempt_numbers_are_unique_per_job(self, repo):
        job = add_job(repo)
        repo.claim_next("w", 60)
        with pytest.raises(IntegrityError):
            query(
                "INSERT INTO job_attempts (id, job_id, attempt_number, status) "
                "VALUES (gen_random_uuid(), :id, 1, 'RUNNING')",
                id=job.id,
            )
