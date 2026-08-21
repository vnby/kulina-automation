from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Iterable

from .models import MenuCandidate


class GuardrailViolation(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class CheckoutSnapshot:
    lines: tuple[MenuCandidate, ...]
    payment_method: str
    personal_amount_due: int
    total: int


def validate_cart(
    lines: tuple[MenuCandidate, ...],
    total: int,
    approved: dict[date, set[str]],
    max_daily_price: int,
) -> None:
    validate_checkout(
        CheckoutSnapshot(lines, "Corporate Cash", 0, total),
        approved,
        max_daily_price,
    )


def validate_checkout(
    snapshot: CheckoutSnapshot,
    approved: dict[date, set[str]],
    max_daily_price: int,
) -> None:
    if not snapshot.lines:
        raise GuardrailViolation("Cart is empty")
    dates: set[date] = set()
    calculated_total = 0
    for line in snapshot.lines:
        if line.delivery_date in dates:
            raise GuardrailViolation("Multiple cart items share a delivery date")
        dates.add(line.delivery_date)
        if line.delivery_date not in approved:
            raise GuardrailViolation("Cart contains an unapproved delivery date")
        if line.candidate_id not in approved[line.delivery_date]:
            raise GuardrailViolation("Cart contains an unapproved menu")
        if line.price > max_daily_price:
            raise GuardrailViolation("A cart item exceeds the daily limit")
        calculated_total += line.price
    if snapshot.total != calculated_total:
        raise GuardrailViolation("Cart total does not equal line totals")
    if snapshot.total > len(snapshot.lines) * max_daily_price:
        raise GuardrailViolation("Cart total exceeds the aggregate limit")
    if snapshot.payment_method.casefold() != "corporate cash":
        raise GuardrailViolation("Corporate Cash is not selected")
    if snapshot.personal_amount_due != 0:
        raise GuardrailViolation("Personal amount due is not Rp0")


def approved_candidate_ids(
    selections: Iterable[tuple[MenuCandidate, MenuCandidate]],
) -> dict[date, set[str]]:
    result: dict[date, set[str]] = {}
    for primary, backup in selections:
        if primary.delivery_date != backup.delivery_date:
            raise GuardrailViolation("Primary and backup dates differ")
        result[primary.delivery_date] = {primary.candidate_id, backup.candidate_id}
    return result
