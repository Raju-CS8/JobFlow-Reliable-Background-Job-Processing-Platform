"""Order reconciliation: validate a batch of orders and summarise the valid ones.

Input  : {"orders": [{"order_id": str, "amount": number, "currency": str, "status": str}, ...]}
Output : counts, per-currency totals (never summed across currencies) and a list of issues.

Deterministic and side-effect free, therefore safe to execute more than once.
"""

from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from jobflow.domain.exceptions import PermanentError, ValidationError
from jobflow.domain.job import JobContext
from jobflow.processors.base import JobProcessor

VALID_CURRENCIES = frozenset({"INR", "USD", "EUR", "GBP"})
VALID_STATUSES = frozenset({"PENDING", "PAID", "FAILED", "REFUNDED"})
MIN_AMOUNT = Decimal("0.01")
MAX_AMOUNT = Decimal("999999999.99")
CENT = Decimal("0.01")
MAX_ORDERS = 10_000


@dataclass(frozen=True)
class NormalizedOrder:
    order_id: str
    amount: Decimal
    currency: str
    status: str


def _parse_amount(raw: Any) -> Decimal:
    """Parse an amount; raise ValidationError with a precise reason."""
    if isinstance(raw, bool) or not isinstance(raw, (int, float, str, Decimal)):
        raise ValidationError(f"amount must be a number, got {type(raw).__name__}")
    try:
        amount = Decimal(str(raw).strip())
    except Exception:
        raise ValidationError("amount must be a valid number") from None
    if not amount.is_finite():  # rejects NaN / Infinity, which would otherwise crash comparisons
        raise ValidationError("amount must be a finite number")
    if amount < MIN_AMOUNT:
        raise ValidationError(f"amount must be at least {MIN_AMOUNT}, got {amount}")
    if amount > MAX_AMOUNT:
        raise ValidationError(f"amount must be <= {MAX_AMOUNT}, got {amount}")
    if amount != amount.quantize(CENT):
        raise ValidationError(f"amount must have at most 2 decimal places, got {amount}")
    return amount.quantize(CENT)


def validate_order(order: Any) -> NormalizedOrder:
    """Validate one order, collecting *all* problems into a single ValidationError."""
    if not isinstance(order, dict):
        raise ValidationError("order must be an object")

    issues: list[str] = []

    order_id = order.get("order_id")
    if not isinstance(order_id, str) or not order_id.strip():
        issues.append("order_id must be a non-empty string")

    amount: Decimal | None = None
    if "amount" not in order:
        issues.append("missing required field: amount")
    else:
        try:
            amount = _parse_amount(order["amount"])
        except ValidationError as exc:
            issues.append(str(exc))

    currency = order.get("currency")
    currency_norm = currency.strip().upper() if isinstance(currency, str) else ""
    if currency_norm not in VALID_CURRENCIES:
        issues.append(
            f"currency must be one of {', '.join(sorted(VALID_CURRENCIES))}, got {currency!r}"
        )

    status = order.get("status")
    status_norm = status.strip().upper() if isinstance(status, str) else ""
    if status_norm not in VALID_STATUSES:
        issues.append(f"status must be one of {', '.join(sorted(VALID_STATUSES))}, got {status!r}")

    if issues:
        raise ValidationError("; ".join(issues))
    assert amount is not None and isinstance(order_id, str)
    return NormalizedOrder(order_id.strip(), amount, currency_norm, status_norm)


def _check_structure(payload: Any) -> list[Any]:
    if not isinstance(payload, dict):
        raise ValidationError("payload must be an object")
    if "orders" not in payload:
        raise ValidationError("payload must contain an 'orders' list")
    orders = payload["orders"]
    if not isinstance(orders, list):
        raise ValidationError(f"'orders' must be a list, got {type(orders).__name__}")
    if len(orders) > MAX_ORDERS:
        raise ValidationError(f"too many orders ({len(orders)}); the limit is {MAX_ORDERS}")
    return orders


class OrderReconciliationProcessor(JobProcessor):
    job_type = "order_reconciliation"

    def validate_payload(self, payload: dict[str, Any]) -> None:
        _check_structure(payload)

    def process(self, payload: dict[str, Any], context: JobContext) -> dict[str, Any]:
        try:
            orders = _check_structure(payload)
        except ValidationError as exc:
            raise PermanentError(str(exc)) from exc

        issues: list[str] = []
        seen: set[str] = set()
        totals: dict[str, Decimal] = {}
        valid_count = 0

        for index, raw in enumerate(orders):
            try:
                order = validate_order(raw)
            except ValidationError as exc:
                issues.append(f"Order {index}: {exc}")
                continue
            if order.order_id in seen:
                issues.append(f"Order {index}: duplicate order ID '{order.order_id}'")
                continue
            seen.add(order.order_id)
            valid_count += 1
            totals[order.currency] = totals.get(order.currency, Decimal("0")) + order.amount

        return {
            "total_records": len(orders),
            "valid_count": valid_count,
            "invalid_count": len(orders) - valid_count,
            # Strings, not floats: money must not round-trip through binary floating point.
            "totals_by_currency": {cur: str(total) for cur, total in sorted(totals.items())},
            "issues": issues,
        }
