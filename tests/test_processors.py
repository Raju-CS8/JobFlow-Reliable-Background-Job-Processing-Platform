"""Processor tests: business rules, edge cases that used to crash or silently mislead."""

import uuid
from decimal import Decimal

import pytest

from jobflow.domain.exceptions import (
    PermanentError,
    RetryableError,
    UnknownJobTypeError,
    ValidationError,
)
from jobflow.domain.job import JobContext
from jobflow.processors.diagnostics import FlakyProcessor, SleepProcessor
from jobflow.processors.order_reconciliation import (
    MAX_ORDERS,
    OrderReconciliationProcessor,
    validate_order,
)
from jobflow.processors.registry import ProcessorRegistry, build_default_registry

CTX = JobContext(uuid.uuid4(), attempt_number=1, max_attempts=3)
processor = OrderReconciliationProcessor()


def order(order_id="A1", amount=100, currency="INR", status="PAID", **extra):
    return {"order_id": order_id, "amount": amount, "currency": currency, "status": status, **extra}


def run(*orders):
    return processor.process({"orders": list(orders)}, CTX)


class TestReconciliation:
    def test_valid_orders(self):
        result = run(order("A", 100), order("B", "50.25", "INR"))
        assert result["total_records"] == 2 and result["valid_count"] == 2
        assert result["invalid_count"] == 0 and result["issues"] == []
        assert result["totals_by_currency"] == {"INR": "150.25"}

    def test_totals_are_never_summed_across_currencies(self):
        result = run(order("A", 100, "INR"), order("B", 100, "USD"), order("C", 5, "USD"))
        assert result["totals_by_currency"] == {"INR": "100.00", "USD": "105.00"}

    def test_money_arithmetic_is_exact(self):
        result = run(order("A", "0.10"), order("B", "0.20"))
        assert result["totals_by_currency"] == {"INR": "0.30"}  # floats would give 0.30000000000000004

    def test_duplicate_ids_first_wins(self):
        result = run(order("A", 10), order("A", 99))
        assert result["valid_count"] == 1 and result["invalid_count"] == 1
        assert result["totals_by_currency"] == {"INR": "10.00"}
        assert "duplicate order ID 'A'" in result["issues"][0]

    @pytest.mark.parametrize(
        "amount", [-5, 0, "abc", None, [], {}, True, "NaN", "Infinity", "-Infinity", 1e30, 0.001]
    )
    def test_bad_amounts_are_reported_not_raised(self, amount):
        # "NaN" used to raise decimal.InvalidOperation out of the processor, so the job was
        # retried forever as if it were a transient failure.
        result = run(order("A", amount))
        assert result["valid_count"] == 0 and result["invalid_count"] == 1
        assert result["totals_by_currency"] == {}
        assert result["issues"][0].startswith("Order 0:")

    def test_all_problems_in_one_order_are_collected(self):
        with pytest.raises(ValidationError) as exc:
            validate_order({"order_id": " ", "amount": -1, "currency": "XYZ", "status": "??"})
        message = str(exc.value)
        for fragment in ("order_id", "amount", "currency", "status"):
            assert fragment in message

    def test_case_insensitive_currency_and_status(self):
        result = run(order("A", 1, "inr", "paid"))
        assert result["valid_count"] == 1 and result["totals_by_currency"] == {"INR": "1.00"}

    def test_non_dict_order_is_invalid(self):
        assert run("nope")["invalid_count"] == 1

    def test_empty_batch_is_valid(self):
        result = processor.process({"orders": []}, CTX)
        assert result == {
            "total_records": 0, "valid_count": 0, "invalid_count": 0,
            "totals_by_currency": {}, "issues": [],
        }

    def test_deterministic_and_idempotent(self):
        payload = {"orders": [order("A", 10), order("B", "x"), order("A", 3)]}
        assert processor.process(payload, CTX) == processor.process(payload, CTX)

    @pytest.mark.parametrize("payload", [{}, {"orders": "x"}, {"orders": None}, {"orders": {}}])
    def test_bad_structure_is_permanent_and_fails_fast_at_submit(self, payload):
        with pytest.raises(PermanentError):
            processor.process(payload, CTX)
        with pytest.raises(ValidationError):
            processor.validate_payload(payload)

    def test_size_limit(self):
        with pytest.raises(ValidationError):
            processor.validate_payload({"orders": [None] * (MAX_ORDERS + 1)})

    def test_amount_is_quantised_to_cents(self):
        assert validate_order(order(amount=5)).amount == Decimal("5.00")


class TestRegistry:
    def test_default_registry_contents(self):
        assert build_default_registry().job_types() == ["flaky", "order_reconciliation", "sleep"]

    def test_unknown_type_lists_supported_types(self):
        with pytest.raises(UnknownJobTypeError, match="supported types"):
            build_default_registry().get("nope")

    def test_duplicate_registration_rejected(self):
        registry = ProcessorRegistry()
        registry.register(SleepProcessor())
        with pytest.raises(ValueError):
            registry.register(SleepProcessor())


class TestDiagnostics:
    @pytest.mark.parametrize("seconds", [-1, 61, "x", True, float("nan")])
    def test_sleep_validation(self, seconds):
        with pytest.raises(ValidationError):
            SleepProcessor().validate_payload({"seconds": seconds})

    def test_sleep_runs(self):
        assert SleepProcessor().process({"seconds": 0}, CTX) == {"slept_seconds": 0.0}

    def test_flaky_fails_then_succeeds(self):
        flaky = FlakyProcessor()
        payload = {"fail_times": 2}
        for attempt in (1, 2):
            with pytest.raises(RetryableError):
                flaky.process(payload, JobContext(uuid.uuid4(), attempt, 5))
        assert flaky.process(payload, JobContext(uuid.uuid4(), 3, 5)) == {"succeeded_on_attempt": 3}
