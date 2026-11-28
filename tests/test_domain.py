"""Pure unit tests: state machine, priorities, retry back-off. No database needed."""

import itertools
from datetime import datetime, timedelta, timezone

import pytest

from jobflow.domain.exceptions import InvalidTransitionError
from jobflow.domain.job import (
    ALLOWED_TRANSITIONS,
    Job,
    JobStatus,
    Priority,
    can_transition,
)
from jobflow.domain.retry import RetryPolicy

NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


def test_priority_rank_orders_high_first_and_round_trips():
    assert Priority.HIGH.rank > Priority.NORMAL.rank > Priority.LOW.rank
    assert all(Priority.from_rank(p.rank) is p for p in Priority)


@pytest.mark.parametrize(
    ("current", "target"), list(itertools.product(JobStatus, JobStatus))
)
def test_transition_table_is_exactly_the_documented_state_machine(current, target):
    expected = target in ALLOWED_TRANSITIONS[current]
    assert can_transition(current, target) is expected


def test_terminal_states_allow_no_transitions():
    for status in (JobStatus.COMPLETED, JobStatus.FAILED):
        assert ALLOWED_TRANSITIONS[status] == frozenset()


def test_create_defaults():
    job = Job.create("order_reconciliation", {"orders": []})
    assert job.status is JobStatus.PENDING
    assert job.priority is Priority.NORMAL
    assert job.attempt_count == 0 and job.max_attempts == 3
    assert not job.is_terminal


def test_create_rejects_invalid_max_attempts():
    with pytest.raises(ValueError):
        Job.create("x", {}, max_attempts=0)


def test_happy_path_and_attempt_counting():
    job = Job.create("x", {}, max_attempts=2)
    job.mark_running("w1", NOW, NOW + timedelta(seconds=60))
    assert (job.status, job.attempt_count, job.claimed_by) == (JobStatus.RUNNING, 1, "w1")
    assert not job.is_final_attempt
    job.mark_retrying("boom", NOW + timedelta(seconds=1), NOW)
    assert job.status is JobStatus.RETRYING and job.lease_expires_at is None
    job.mark_running("w2", NOW, NOW + timedelta(seconds=60))
    assert job.attempt_count == 2 and job.is_final_attempt
    job.mark_completed({"ok": True}, NOW)
    assert job.is_terminal and job.error is None and job.result == {"ok": True}


def test_illegal_transitions_raise():
    job = Job.create("x", {})
    with pytest.raises(InvalidTransitionError):
        job.mark_completed({}, NOW)  # PENDING -> COMPLETED
    job.mark_running("w", NOW, NOW)
    job.mark_failed("bad", NOW)
    with pytest.raises(InvalidTransitionError):
        job.mark_retrying("again", NOW, NOW)  # FAILED is terminal


class TestRetryPolicy:
    def test_exponential_growth_without_jitter_and_cap(self):
        policy = RetryPolicy(base_seconds=1, max_seconds=10, jitter=False)
        assert [policy.delay_seconds(n) for n in (1, 2, 3, 4, 5, 6)] == [1, 2, 4, 8, 10, 10]

    def test_equal_jitter_stays_between_half_and_full_ceiling(self):
        policy = RetryPolicy(base_seconds=4, max_seconds=100)
        assert policy.delay_seconds(2, rng=lambda: 0.0) == pytest.approx(4.0)  # ceiling 8 -> 8/2
        assert policy.delay_seconds(2, rng=lambda: 1.0) == pytest.approx(8.0)
        for _ in range(200):
            assert 4.0 <= policy.delay_seconds(2) <= 8.0

    def test_huge_attempt_numbers_do_not_overflow(self):
        policy = RetryPolicy(base_seconds=1, max_seconds=300, jitter=False)
        assert policy.delay_seconds(10_000) == 300

    @pytest.mark.parametrize("bad", [0, -1])
    def test_attempt_number_is_one_based(self, bad):
        with pytest.raises(ValueError):
            RetryPolicy().delay_seconds(bad)

    def test_invalid_configuration_rejected(self):
        with pytest.raises(ValueError):
            RetryPolicy(base_seconds=10, max_seconds=1)
