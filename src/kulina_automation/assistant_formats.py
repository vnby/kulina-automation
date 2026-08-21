from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import asdict
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

from .models import ActiveOrder, MenuCandidate, MenuDetail, Transaction


MAX_TELEGRAM_TEXT = 3_500
_TRUNCATION_MARKER = "\n… Additional captured details omitted."


def rupiah(value: int) -> str:
    return f"Rp{value:,}".replace(",", ".")


def _datetime(value: datetime | str, timezone_name: str) -> datetime:
    parsed = (
        value
        if isinstance(value, datetime)
        else datetime.fromisoformat(value.replace("Z", "+00:00"))
    )
    zone = ZoneInfo(timezone_name)
    return (
        parsed.replace(tzinfo=zone)
        if parsed.tzinfo is None
        else parsed.astimezone(zone)
    )


def format_evidence_source(
    *,
    live: bool,
    captured_at: datetime | str,
    subject: str,
    timezone_name: str = "Asia/Jakarta",
) -> str:
    """Return one deterministic source label for live or saved evidence."""

    observed = _datetime(captured_at, timezone_name)
    timestamp = observed.strftime("%d %b %Y, %H:%M WIB")
    if live:
        label = f"📱 LIVE — checked Kulina {timestamp}."
    else:
        label = (
            f"🧠 MEMORY — captured {timestamp}; "
            "Kulina may have changed."
        )
    if subject and subject.casefold() != "kulina":
        label += f" Data: {subject}."
    return label


def format_with_evidence(
    body: str,
    *,
    source_label: str | None,
    limit: int,
) -> str:
    """Fit a factual answer without ever truncating its evidence label.

    Evidence is deliberately rendered first and reserved before the body is
    shortened. This keeps the LIVE/MEMORY provenance outside generated or
    captured text and prevents a long menu or transaction list from removing it.
    """

    clean_body = body.strip()
    if not source_label:
        return clean_body[:limit]

    evidence = source_label.strip()
    prefix = evidence + ("\n\n" if clean_body else "")
    if len(prefix) > limit:
        raise ValueError("Evidence label exceeds the Telegram text limit")
    remaining = limit - len(prefix)
    if len(clean_body) <= remaining:
        return prefix + clean_body

    marker = _TRUNCATION_MARKER
    if remaining <= len(marker):
        return prefix.rstrip()
    cutoff = remaining - len(marker)
    # Prefer dropping complete trailing lines so captured menu names are not
    # rewritten or sliced in the normal multi-line formatter paths.
    line_boundary = clean_body.rfind("\n", 0, cutoff + 1)
    if line_boundary > 0:
        shortened = clean_body[:line_boundary].rstrip()
    else:
        shortened = clean_body[:cutoff].rstrip()
    return prefix + shortened + marker


def _payload_items(payload: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    raw_items = payload.get("items")
    if not isinstance(raw_items, list):
        raise ValueError("Snapshot payload items must be a list")
    if not all(isinstance(item, Mapping) for item in raw_items):
        raise ValueError("Snapshot payload contains a non-object item")
    return list(raw_items)


def active_orders_payload(
    orders: Iterable[ActiveOrder],
) -> dict[str, object]:
    return {
        "items": [
            {
                "delivery_date": order.delivery_date.isoformat(),
                "menu_name": order.menu_name,
                "status": order.status,
            }
            for order in orders
        ]
    }


def active_orders_from_payload(
    payload: Mapping[str, Any],
) -> list[ActiveOrder]:
    result: list[ActiveOrder] = []
    for item in _payload_items(payload):
        result.append(
            ActiveOrder(
                delivery_date=date.fromisoformat(str(item["delivery_date"])),
                menu_name=str(item["menu_name"]),
                status=str(item["status"]),
            )
        )
    return result


def transaction_payload(transaction: Transaction) -> dict[str, object]:
    value = asdict(transaction)
    value["created_at"] = (
        transaction.created_at.isoformat() if transaction.created_at else None
    )
    value["item_names"] = list(transaction.item_names)
    return value


def transactions_from_payload(
    payload: Mapping[str, Any],
) -> list[Transaction]:
    result: list[Transaction] = []
    for item in _payload_items(payload):
        raw_created_at = item.get("created_at")
        raw_names = item.get("item_names")
        if not isinstance(raw_names, list):
            raise ValueError("Transaction item_names must be a list")
        result.append(
            Transaction(
                transaction_id=str(item["transaction_id"]),
                created_at=(
                    datetime.fromisoformat(str(raw_created_at).replace("Z", "+00:00"))
                    if raw_created_at
                    else None
                ),
                item_names=tuple(str(name) for name in raw_names),
                item_count=int(item["item_count"]),
                day_count=int(item["day_count"]),
                status=str(item["status"]),
                note=str(item.get("note", "")),
                total=int(item["total"]),
            )
        )
    return result


def menu_candidates_payload(
    candidates: Iterable[MenuCandidate],
) -> dict[str, object]:
    return {"items": [candidate.to_dict() for candidate in candidates]}


def menu_candidates_from_payload(
    payload: Mapping[str, Any],
) -> dict[date, list[MenuCandidate]]:
    result: dict[date, list[MenuCandidate]] = {}
    for item in _payload_items(payload):
        delivery_date = date.fromisoformat(str(item["delivery_date"]))
        vendor = str(item["vendor"])
        name = str(item["name"])
        price = int(item["price"])
        expected_id = MenuCandidate.create(
            delivery_date,
            vendor,
            name,
            price,
        ).candidate_id
        candidate_id = str(item.get("candidate_id") or expected_id)
        if candidate_id != expected_id:
            raise ValueError("Menu candidate snapshot ID does not match its fields")
        result.setdefault(delivery_date, []).append(
            MenuCandidate(
                candidate_id=candidate_id,
                delivery_date=delivery_date,
                vendor=vendor,
                name=name,
                price=price,
            )
        )
    return result


def menu_detail_payload(detail: MenuDetail) -> dict[str, object]:
    value = asdict(detail)
    value["delivery_date"] = (
        detail.delivery_date.isoformat() if detail.delivery_date else None
    )
    return value


def menu_detail_from_payload(payload: Mapping[str, Any]) -> MenuDetail:
    raw_delivery_date = payload.get("delivery_date")
    return MenuDetail(
        delivery_date=(
            date.fromisoformat(str(raw_delivery_date))
            if raw_delivery_date
            else None
        ),
        name=str(payload["name"]),
        vendor=str(payload.get("vendor", "")),
        price=(
            int(payload["price"]) if payload.get("price") is not None else None
        ),
        description=str(payload.get("description", "")),
        composition=str(payload.get("composition", "")),
        status=str(payload.get("status", "")),
        delivery_window=str(payload.get("delivery_window", "")),
    )


def format_transactions(
    transactions: list[Transaction],
    *,
    order_id: str | None = None,
    dates: tuple[date, ...] = (),
    source_label: str | None = None,
) -> str:
    filtered = list(transactions)
    if order_id:
        canonical = order_id.upper().lstrip("#")
        if not canonical.startswith("IN-"):
            canonical = "IN-" + canonical
        filtered = [
            item for item in filtered if item.transaction_id.upper() == canonical
        ]
    if dates:
        requested = set(dates)
        filtered = [
            item
            for item in filtered
            if item.created_at and item.created_at.date() in requested
        ]
    if not filtered:
        lines = [
            "No matching Kulina transaction is shown in the captured rolling "
            "history."
        ]
        if dates:
            lines.append(
                "The date filter refers to the transaction purchase date, not a "
                "food delivery date."
            )
        return format_with_evidence(
            "\n".join(lines),
            source_label=source_label,
            limit=MAX_TELEGRAM_TEXT,
        )

    lines = ["Captured Kulina transaction history:"]
    for transaction in filtered[:8]:
        when = (
            transaction.created_at.strftime("%d %b %Y %H:%M WIB")
            if transaction.created_at
            else "time unavailable"
        )
        lines.extend(
            [
                "",
                f"• {transaction.transaction_id} — {transaction.status}",
                f"  {when} • {transaction.item_count} item / "
                f"{transaction.day_count} day • {rupiah(transaction.total)}",
                "  " + "; ".join(transaction.item_names[:5]),
            ]
        )
        if len(transaction.item_names) > 5:
            lines.append(f"  +{len(transaction.item_names) - 5} more")
        if transaction.note:
            lines.append(f"  {transaction.note}")
    lines.extend(
        [
            "",
            "This scan covers up to the configured 12-week history window exposed "
            "by Kulina. Transaction timestamps are purchase dates, not food "
            "delivery dates.",
            "A transaction is one receipt. The Orders schedule remains authoritative "
            "for scheduled deliveries across receipts.",
        ]
    )
    return format_with_evidence(
        "\n".join(lines),
        source_label=source_label,
        limit=MAX_TELEGRAM_TEXT,
    )


def format_menu_detail(
    detail: MenuDetail,
    *,
    source_label: str | None = None,
) -> str:
    lines = [detail.name]
    if detail.vendor:
        lines.append(f"Vendor: {detail.vendor}")
    if detail.delivery_date:
        lines.append(f"Date: {detail.delivery_date.strftime('%a, %d %b %Y')}")
    if detail.price is not None:
        lines.append(f"Price: {rupiah(detail.price)}")
    if detail.status:
        lines.append(f"Status: {detail.status}")
    if detail.delivery_window:
        lines.append(f"Delivery: {detail.delivery_window}")
    if detail.description:
        lines.extend(["", f"Description: {detail.description}"])
    if detail.composition:
        lines.extend(["", f"Composition: {detail.composition}"])
    lines.extend(
        [
            "",
            "This description came from Kulina. It is not an allergen guarantee.",
        ]
    )
    return format_with_evidence(
        "\n".join(lines),
        source_label=source_label,
        limit=MAX_TELEGRAM_TEXT,
    )
