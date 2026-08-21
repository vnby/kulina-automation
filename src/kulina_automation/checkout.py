from __future__ import annotations

from datetime import date
import re

from .a11y import parse_elements, parse_localized_date
from .guardrails import CheckoutSnapshot, GuardrailViolation
from .models import MenuCandidate


DELIVERY_RE = re.compile(
    r"^(?:Delivery Schedule|Jadwal Pengiriman|Jadwal Pengantaran)\n(?P<date>.+)\n"
    r"(?:Remaining Daily Budget|Sisa Anggaran Harian)\nRp[\d.]+$",
    re.IGNORECASE,
)
ITEM_RE = re.compile(
    r"^(?P<name>.+)\nRp(?P<price>[\d.]+)\n"
    r"(?:Includes delivery|Termasuk ongkos kirim|Termasuk biaya pengiriman|"
    r"Termasuk Ongkir)\n1$",
    re.DOTALL | re.IGNORECASE,
)
PRICE_RE = re.compile(r"^-?Rp(?P<price>[\d.]+)$")
SUBTOTAL_RE = re.compile(r"^Subtotal\s*[•·]\s*(?P<count>\d+) Items?$")
ORDER_ID_RE = re.compile(
    r"(?:order|pesanan) #(?:IN-)?(?P<order>[A-Z0-9]+)", re.IGNORECASE
)


def rupiah(value: int) -> str:
    return f"Rp{value:,}".replace(",", ".")


def _parse_date(value: str) -> date:
    try:
        return parse_localized_date(value)
    except ValueError as error:
        raise GuardrailViolation(f"Unknown cart delivery date: {value}") from error


def parse_cart(
    tree: str,
    approved_candidates: tuple[MenuCandidate, ...],
) -> tuple[tuple[MenuCandidate, ...], int]:
    labels = [item.label.strip() for item in parse_elements(tree) if item.label.strip()]
    candidate_lookup: dict[tuple[date, str, int], list[MenuCandidate]] = {}
    for candidate in approved_candidates:
        candidate_lookup.setdefault(
            (candidate.delivery_date, candidate.name.casefold(), candidate.price), []
        ).append(candidate)
    current_date: date | None = None
    lines: list[MenuCandidate] = []
    total: int | None = None
    for index, label in enumerate(labels):
        delivery = DELIVERY_RE.match(label)
        if delivery:
            current_date = _parse_date(delivery.group("date"))
            continue
        item = ITEM_RE.match(label)
        if item and current_date:
            price = int(item.group("price").replace(".", ""))
            matches = candidate_lookup.get(
                (current_date, item.group("name").strip().casefold(), price), []
            )
            if len(matches) != 1:
                raise GuardrailViolation("Cart line is not uniquely approved")
            lines.append(matches[0])
            current_date = None
            continue
        if label in {"Total payment", "Total pembayaran"} and index + 1 < len(labels):
            price_match = PRICE_RE.match(labels[index + 1])
            if price_match:
                total = int(price_match.group("price").replace(".", ""))
    if total is None:
        raise GuardrailViolation("Cart total is missing")
    if not lines:
        raise GuardrailViolation("Cart has no recognized approved lines")
    return tuple(lines), total


def parse_payment(
    tree: str,
    cart_lines: tuple[MenuCandidate, ...],
    cart_total: int,
    max_daily_price: int,
) -> CheckoutSnapshot:
    elements = parse_elements(tree)
    labels = [item.label.strip() for item in elements if item.label.strip()]
    subtotal_counts = [
        int(match.group("count"))
        for label in labels
        if (match := SUBTOTAL_RE.match(label))
    ]
    if len(cart_lines) not in subtotal_counts:
        raise GuardrailViolation("Payment item count differs from the cart")
    if "Corporate Cash" not in labels:
        raise GuardrailViolation("Corporate Cash is not available")
    if f"-{rupiah(cart_total)}" not in labels:
        raise GuardrailViolation("Corporate Cash does not cover the full total")
    if "Total" not in labels or "Rp0" not in labels:
        raise GuardrailViolation("Payment page does not show Rp0 personally due")
    if "Batas anggaran harian" not in labels or rupiah(max_daily_price) not in labels:
        raise GuardrailViolation("Daily Corporate Cash limit is not confirmed")
    bayar_lines = [
        line
        for line in tree.splitlines()
        if "label: 'Bayar'" in line and "Button," in line
    ]
    if not bayar_lines or any("Disabled" in line for line in bayar_lines):
        raise GuardrailViolation("Pay button is missing or disabled")
    return CheckoutSnapshot(cart_lines, "Corporate Cash", 0, cart_total)


def parse_payment_success(tree: str) -> str | None:
    if not any(
        label in tree for label in ("Payment Successful", "Pembayaran Berhasil")
    ):
        return None
    match = ORDER_ID_RE.search(tree)
    return match.group("order") if match else None
