from __future__ import annotations

from datetime import date, datetime
import re
from zoneinfo import ZoneInfo

from .models import (
    A11yElement,
    ActiveOrder,
    MenuCandidate,
    MenuDetail,
    Rect,
    Transaction,
)


ELEMENT_RE = re.compile(
    r"^\s*(?:→)?(?P<kind>[A-Za-z]+(?: \([^)]+\))?), "
    r"\{\{(?P<x>-?\d+(?:\.\d+)?), (?P<y>-?\d+(?:\.\d+)?)\}, "
    r"\{(?P<w>-?\d+(?:\.\d+)?), (?P<h>-?\d+(?:\.\d+)?)\}\}"
)
PRICE_RE = re.compile(r"^Rp\s*([\d.]+)$", re.IGNORECASE)
MONTHS = {
    "january": 1,
    "januari": 1,
    "february": 2,
    "februari": 2,
    "march": 3,
    "maret": 3,
    "april": 4,
    "may": 5,
    "mei": 5,
    "june": 6,
    "juni": 6,
    "july": 7,
    "juli": 7,
    "august": 8,
    "agustus": 8,
    "september": 9,
    "october": 10,
    "oktober": 10,
    "november": 11,
    "december": 12,
    "desember": 12,
    "jan": 1,
    "feb": 2,
    "mar": 3,
    "apr": 4,
    "jun": 6,
    "jul": 7,
    "aug": 8,
    "agu": 8,
    "sep": 9,
    "oct": 10,
    "okt": 10,
    "nov": 11,
    "dec": 12,
    "des": 12,
}
MONTH_RE = re.compile(r"^([A-Za-z]+) (\d{4})$")
ORDER_RE = re.compile(
    r"^\d+\s*x\s+(?P<menu>.+)\n(?:Lunch|Makan Siang)\n[•·]\s*(?P<status>.+)$",
    re.DOTALL | re.IGNORECASE,
)
DATE_DETAIL_RE = re.compile(
    r"^(?:Lunch|Makan Siang)\s*[•·]\s*[^,]+, "
    r"(\d{1,2}) ([A-Za-z]+) (\d{4})$"
)
TRANSACTION_ID_RE = re.compile(r"^#(?P<id>(?:IN-)?[A-Z0-9][A-Z0-9-]*)$")
TRANSACTION_COUNT_RE = re.compile(
    r"^(?P<items>\d+)\s+Items?\s*[•·]\s*"
    r"(?P<days>\d+)\s+(?:Days?|Hari)$",
    re.IGNORECASE,
)
TRANSACTION_TIMESTAMP_RE = re.compile(
    r"^(?P<date>.+?)\s*[•·]\s*"
    r"(?P<hour>\d{1,2}):(?P<minute>\d{2})(?:\s*(?P<ampm>[AP]M))?$",
    re.IGNORECASE,
)
TRANSACTION_DATE_EN_RE = re.compile(
    r"^(?P<month>[A-Za-z]+)\s+(?P<day>\d{1,2}),\s*(?P<year>\d{4})$"
)
QUANTIFIED_ITEM_SPLIT_RE = re.compile(r",\s*(?=\d+\s+(?:x\s+)?)", re.IGNORECASE)
QUANTIFIED_ITEM_RE = re.compile(
    r"^(?P<count>\d+)\s*(?:x\s+)?(?P<name>.+)$", re.IGNORECASE
)
DELIVERY_WINDOW_RE = re.compile(
    r"(?P<window>\d{1,2}:\d{2}\s*[-–]\s*\d{1,2}:\d{2})"
)
DETAIL_STATUS_LABELS = {
    "scheduled",
    "terjadwal",
    "paid",
    "dibayar",
    "lunas",
    "cancelled",
    "canceled",
    "dibatalkan",
    "unavailable",
    "tidak tersedia",
}
DESCRIPTION_HEADINGS = {
    "description",
    "deskripsi",
    "menu description",
    "keterangan menu",
}
COMPOSITION_HEADINGS = {
    "composition",
    "komposisi",
    "meal composition",
    "isi menu",
    "menu contents",
}
EMPTY_ORDER_PHRASES = {
    "no active order",
    "no active orders",
    "no upcoming order",
    "no upcoming orders",
    "no daily order",
    "no daily orders",
    "no order yet",
    "no orders yet",
    "you have no orders",
    "you don't have any orders",
    "you do not have any orders",
    "there are no orders",
    "belum ada pesanan",
    "tidak ada pesanan",
    "belum memiliki pesanan",
    "tidak memiliki pesanan",
    "belum punya pesanan",
    "pesanan masih kosong",
}
EMPTY_TRANSACTION_PHRASES = {
    "no transaction yet",
    "no transactions yet",
    "no transaction history",
    "you have no transactions",
    "you don't have any transactions",
    "you do not have any transactions",
    "there are no transactions",
    "belum ada transaksi",
    "tidak ada transaksi",
    "belum memiliki transaksi",
    "tidak memiliki transaksi",
    "riwayat transaksi kosong",
}
TRANSACTION_CARD_HEADINGS = {
    "catering/acara",
    "catering/event",
}
FAILURE_STATE_PHRASES = {
    "something went wrong",
    "failed to load",
    "unable to load",
    "no internet connection",
    "network error",
    "terjadi kesalahan",
    "gagal memuat",
    "tidak dapat memuat",
    "tidak ada koneksi internet",
    "kesalahan jaringan",
}


def parse_elements(tree: str) -> list[A11yElement]:
    elements: list[A11yElement] = []
    lines = tree.splitlines()
    starts = [
        index for index, line in enumerate(lines) if ELEMENT_RE.match(line)
    ]
    for position, index in enumerate(starts):
        line = lines[index]
        match = ELEMENT_RE.match(line)
        if not match:
            continue
        end = starts[position + 1] if position + 1 < len(starts) else len(lines)
        block = "\n".join(lines[index:end])
        label = ""
        identifier = ""
        identifier_match = re.search(
            r"identifier: '(.*?)'(?:, [A-Za-z]|\n|$)", block, re.DOTALL
        )
        if identifier_match:
            identifier = identifier_match.group(1)
        label_match = re.search(
            r"label: '(.*?)'(?:, [A-Za-z]|\n|$)", block, re.DOTALL
        )
        if label_match:
            label = re.sub(
                "[\U000e0000-\U000e007f]", "", label_match.group(1)
            )
        elements.append(
            A11yElement(
                kind=match.group("kind"),
                rect=Rect(
                    float(match.group("x")),
                    float(match.group("y")),
                    float(match.group("w")),
                    float(match.group("h")),
                ),
                label=label,
                identifier=identifier,
            )
        )
    return elements


def find_visible(
    elements: list[A11yElement], label: str, *, contains: bool = False
) -> A11yElement | None:
    for element in elements:
        matched = label.casefold() in element.label.casefold() if contains else (
            element.label.casefold() == label.casefold()
        )
        if matched and element.rect.visible:
            return element
    return None


def _normalize_label(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip().casefold()


def _has_empty_state(labels: list[str], phrases: set[str]) -> bool:
    normalized = [_normalize_label(label) for label in labels]
    return any(
        phrase in label
        for label in normalized
        for phrase in phrases
    )


def _raise_for_failure_state(labels: list[str]) -> None:
    normalized = [_normalize_label(label) for label in labels]
    matched = next(
        (
            phrase
            for label in normalized
            for phrase in FAILURE_STATE_PHRASES
            if phrase in label
        ),
        None,
    )
    if matched:
        raise ValueError(f"Kulina screen reports a failure state: {matched}")


def parse_menu_candidates(tree: str, delivery_date: date) -> list[MenuCandidate]:
    elements = parse_elements(tree)
    labels = [element.label.strip() for element in elements if element.label.strip()]
    _raise_for_failure_state(labels)
    menu_headers = {
        "All Menu\nSee all",
        "Semua Menu\nLihat semua",
        "Complete Meals\nSee all",
        "Koleksi Menu Lengkap\nLihat semua",
    }
    start = next(
        (index + 1 for index, label in enumerate(labels) if label in menu_headers),
        None,
    )
    if start is None:
        raise ValueError("Complete menu catalog section is missing")
    end = next(
        (
            index
            for index in range(start, len(labels))
            if labels[index].endswith(("\nSee all", "\nLihat semua"))
        ),
        None,
    )
    if end is None:
        raise ValueError("Complete menu catalog section boundary is missing")
    # Selected catalog cards expose their cart quantity as a standalone numeric
    # accessibility label between otherwise strict vendor/name/price triplets.
    values = [
        label
        for label in labels[start:end]
        if not re.fullmatch(r"[1-9]\d*", label)
    ]
    if not values:
        raise ValueError(f"No menu candidates found for {delivery_date.isoformat()}")
    if len(values) % 3:
        raise ValueError(
            "Menu catalog contains an incomplete vendor/name/price card"
        )
    candidates: list[MenuCandidate] = []
    seen: set[str] = set()
    for index in range(0, len(values), 3):
        vendor, name, price_label = values[index : index + 3]
        price_match = PRICE_RE.fullmatch(price_label)
        if (
            not price_match
            or "\n" in vendor
            or "\n" in name
            or PRICE_RE.fullmatch(vendor)
            or PRICE_RE.fullmatch(name)
            or vendor.endswith(("\nSee all", "\nLihat semua"))
            or name.endswith(("\nSee all", "\nLihat semua"))
        ):
            raise ValueError(
                f"Menu catalog card {index // 3 + 1} is malformed"
            )
        price = int(price_match.group(1).replace(".", ""))
        candidate = MenuCandidate.create(delivery_date, vendor, name, price)
        if candidate.candidate_id not in seen:
            candidates.append(candidate)
            seen.add(candidate.candidate_id)
    if not candidates:
        raise ValueError(f"No menu candidates found for {delivery_date.isoformat()}")
    return candidates


def parse_active_orders(tree: str) -> list[ActiveOrder]:
    elements = parse_elements(tree)
    labels = [element.label.strip() for element in elements if element.label.strip()]
    _raise_for_failure_state(labels)
    has_empty_state = _has_empty_state(labels, EMPTY_ORDER_PHRASES)
    result: list[ActiveOrder] = []
    current_month: int | None = None
    current_year: int | None = None
    pending_day: int | None = None
    for label in labels:
        month_match = MONTH_RE.match(label)
        if month_match:
            if pending_day is not None:
                raise ValueError(
                    f"Order card for day {pending_day} is incomplete"
                )
            current_month = MONTHS.get(month_match.group(1).casefold())
            if current_month is None:
                raise ValueError(
                    f"Unsupported order month: {month_match.group(1)}"
                )
            current_year = int(month_match.group(2))
            pending_day = None
            continue
        if label.isdigit() and 1 <= int(label) <= 31 and current_month and current_year:
            if pending_day is not None:
                raise ValueError(
                    f"Order card for day {pending_day} is incomplete"
                )
            pending_day = int(label)
            continue
        order_match = ORDER_RE.match(label)
        if order_match:
            if pending_day is None or current_month is None or current_year is None:
                raise ValueError("Order card is missing its delivery date")
            try:
                delivery_date = date(current_year, current_month, pending_day)
            except ValueError as error:
                raise ValueError("Order card has an invalid delivery date") from error
            result.append(
                ActiveOrder(
                    delivery_date,
                    order_match.group("menu").strip(),
                    order_match.group("status").strip(),
                )
            )
            pending_day = None
            continue
        if re.match(r"^\d+\s*x(?:\s|$)", label, re.IGNORECASE):
            raise ValueError("Order card is malformed")
    if pending_day is not None:
        raise ValueError(f"Order card for day {pending_day} is incomplete")
    if result and has_empty_state:
        raise ValueError("Orders screen contains both orders and an empty state")
    if not result and not has_empty_state:
        raise ValueError(
            "Orders screen has neither verified order cards nor an explicit empty state"
        )
    return result


def _parse_rupiah(value: str) -> int | None:
    match = PRICE_RE.match(value.strip())
    return int(match.group(1).replace(".", "")) if match else None


def _parse_transaction_timestamp(
    value: str, timezone: str
) -> datetime | None:
    match = TRANSACTION_TIMESTAMP_RE.match(value.strip())
    if not match:
        return None
    raw_date = match.group("date").strip()
    try:
        parsed_date = parse_localized_date(raw_date)
    except ValueError:
        english = TRANSACTION_DATE_EN_RE.match(raw_date)
        if not english:
            return None
        month = MONTHS.get(english.group("month").casefold())
        if not month:
            return None
        parsed_date = date(
            int(english.group("year")),
            month,
            int(english.group("day")),
        )
    hour = int(match.group("hour"))
    ampm = (match.group("ampm") or "").upper()
    if ampm:
        if not 1 <= hour <= 12:
            return None
        hour = hour % 12 + (12 if ampm == "PM" else 0)
    if hour > 23:
        return None
    minute = int(match.group("minute"))
    if minute > 59:
        return None
    return datetime(
        parsed_date.year,
        parsed_date.month,
        parsed_date.day,
        hour,
        minute,
        tzinfo=ZoneInfo(timezone),
    )


def _parse_transaction_items(value: str) -> tuple[str, ...]:
    result: list[str] = []
    for part in QUANTIFIED_ITEM_SPLIT_RE.split(value.strip()):
        match = QUANTIFIED_ITEM_RE.match(part.strip().rstrip(","))
        if not match:
            continue
        name = match.group("name").strip()
        if name:
            result.extend(name for _ in range(int(match.group("count"))))
    return tuple(result)


def _normalize_transaction_id(value: str) -> str:
    transaction_id = value.strip().lstrip("#").upper()
    return transaction_id if transaction_id.startswith("IN-") else f"IN-{transaction_id}"


def parse_transactions(
    tree: str, *, timezone: str = "Asia/Jakarta"
) -> list[Transaction]:
    """Parse transaction summary cards in either Indonesian or English.

    Kulina exposes each card as one multiline accessibility label. Detail-sheet
    fields are intentionally ignored here because they do not carry the complete
    item/count/total fingerprint as one atomic card.
    """

    elements = parse_elements(tree)
    labels = [element.label.strip() for element in elements if element.label.strip()]
    _raise_for_failure_state(labels)
    has_empty_state = _has_empty_state(labels, EMPTY_TRANSACTION_PHRASES)
    result: list[Transaction] = []
    seen: dict[str, Transaction] = {}
    for element in elements:
        lines = [line.strip() for line in element.label.splitlines() if line.strip()]
        if not lines:
            continue
        id_indices = [
            index
            for index, line in enumerate(lines)
            if TRANSACTION_ID_RE.fullmatch(line)
        ]
        raw_id_indices = [
            index for index, line in enumerate(lines) if line.startswith("#")
        ]
        count_indices = [
            index
            for index, line in enumerate(lines)
            if TRANSACTION_COUNT_RE.fullmatch(line)
        ]
        count_like_indices = [
            index
            for index, line in enumerate(lines)
            if re.match(r"^\d+\s+Items?\s*[•·]", line, re.IGNORECASE)
        ]
        total_indices = [
            index
            for index, line in enumerate(lines)
            if _parse_rupiah(line) is not None
        ]
        card_like = bool(
            raw_id_indices
            or count_like_indices
            or _normalize_label(lines[0]) in TRANSACTION_CARD_HEADINGS
        )
        if not card_like:
            continue
        if len(id_indices) != 1 or raw_id_indices != id_indices:
            raise ValueError("Transaction card has a missing or malformed ID")
        if len(count_indices) != 1 or count_like_indices != count_indices:
            raise ValueError("Transaction card has a malformed item/day count")
        if len(total_indices) != 1:
            raise ValueError("Transaction card has a missing or ambiguous total")

        id_index = id_indices[0]
        count_index = count_indices[0]
        total_index = total_indices[0]
        if (
            not id_index < count_index
            or total_index < count_index + 4
        ):
            raise ValueError("Transaction card fields are incomplete or out of order")

        identifier = TRANSACTION_ID_RE.fullmatch(lines[id_index])
        counts = TRANSACTION_COUNT_RE.fullmatch(lines[count_index])
        if not identifier or not counts:
            raise ValueError("Transaction card fingerprint is incomplete")
        transaction_id = _normalize_transaction_id(identifier.group("id"))
        timestamp_values = [
            _parse_transaction_timestamp(line, timezone)
            for line in lines[id_index + 1 : count_index]
            if TRANSACTION_TIMESTAMP_RE.fullmatch(line)
        ]
        if len(timestamp_values) != 1 or timestamp_values[0] is None:
            raise ValueError("Transaction card has a missing or invalid purchase time")
        timestamp = timestamp_values[0]
        status_index = total_index - 2
        note_index = total_index - 1
        item_names = _parse_transaction_items(
            " ".join(lines[count_index + 1 : status_index])
        )
        total = _parse_rupiah(lines[total_index])
        if total is None:
            raise ValueError("Transaction card total is invalid")
        item_count = int(counts.group("items"))
        day_count = int(counts.group("days"))
        if item_count <= 0 or day_count <= 0:
            raise ValueError("Transaction card item/day count must be positive")
        if len(item_names) != item_count:
            raise ValueError(
                "Transaction card item count does not match its parsed menu names"
            )
        transaction = Transaction(
            transaction_id=transaction_id,
            created_at=timestamp,
            item_names=item_names,
            item_count=item_count,
            day_count=day_count,
            status=lines[status_index],
            note=lines[note_index],
            total=total,
        )
        previous = seen.get(transaction_id)
        if previous is not None and previous != transaction:
            raise ValueError(
                f"Transaction {transaction_id} appears with conflicting fields"
            )
        if previous is None:
            result.append(transaction)
            seen[transaction_id] = transaction
    if result and has_empty_state:
        raise ValueError(
            "Transactions screen contains both transactions and an empty state"
        )
    if not result and not has_empty_state:
        raise ValueError(
            "Transactions screen has neither verified cards nor an explicit empty state"
        )
    return result


def parse_detail_date(tree: str) -> date | None:
    for element in parse_elements(tree):
        match = DATE_DETAIL_RE.match(element.label.strip())
        if match:
            month = MONTHS.get(match.group(2).casefold())
            if month:
                return date(int(match.group(3)), month, int(match.group(1)))
    return None


def _section_value(labels: list[str], headings: set[str]) -> str:
    all_headings = DESCRIPTION_HEADINGS | COMPOSITION_HEADINGS
    for index, label in enumerate(labels):
        parts = [part.strip() for part in label.splitlines() if part.strip()]
        if not parts:
            continue
        first = parts[0].rstrip(":").casefold()
        if first not in headings:
            continue
        if len(parts) > 1:
            return "\n".join(parts[1:]).strip()
        if index + 1 < len(labels):
            candidate = labels[index + 1].strip()
            if (
                candidate
                and candidate.rstrip(":").casefold() not in all_headings
                and _parse_rupiah(candidate) is None
            ):
                return candidate
    return ""


def parse_menu_detail(
    tree: str, candidate: MenuCandidate | None = None
) -> MenuDetail:
    labels = [element.label.strip() for element in parse_elements(tree) if element.label.strip()]
    delivery_date = parse_detail_date(tree)

    price_index: int | None = None
    price: int | None = None
    for index, label in enumerate(labels):
        parsed_price = _parse_rupiah(label)
        if parsed_price is not None:
            price_index = index
            price = parsed_price
            break

    parsed_name = ""
    if candidate and any(label == candidate.name for label in labels):
        parsed_name = candidate.name
    elif price_index is not None:
        for label in reversed(labels[:price_index]):
            folded = label.casefold()
            if (
                "\n" not in label
                and not DATE_DETAIL_RE.match(label)
                and not DELIVERY_WINDOW_RE.search(label)
                and folded not in {"order", "pesan", "scrim"}
            ):
                parsed_name = label
                break
    name = parsed_name or (candidate.name if candidate else "")
    if not name:
        raise ValueError("Menu detail name is missing")

    vendor = ""
    for label in labels:
        parts = [part.strip() for part in label.splitlines() if part.strip()]
        folded_parts = {part.casefold() for part in parts[1:]}
        if parts and (
            "preferred brand" in folded_parts
            or "menu lain" in folded_parts
            or "other menus" in folded_parts
            or "other menu" in folded_parts
        ):
            vendor = parts[0]
            break
    if not vendor:
        for index, label in enumerate(labels[:-1]):
            if label.rstrip(":").casefold() in {"vendor", "merchant"}:
                vendor = labels[index + 1].strip()
                break
    if not vendor and candidate:
        vendor = candidate.vendor

    status = ""
    for label in labels:
        for line in label.splitlines():
            normalized = line.strip().lstrip("•·").strip()
            if normalized.casefold() in DETAIL_STATUS_LABELS:
                status = normalized
                break
        if status:
            break

    delivery_window = ""
    for label in labels:
        if match := DELIVERY_WINDOW_RE.search(label):
            delivery_window = re.sub(r"\s*[-–]\s*", " - ", match.group("window"))
            break

    return MenuDetail(
        delivery_date=delivery_date or (candidate.delivery_date if candidate else None),
        name=name,
        vendor=vendor,
        price=price if price is not None else (candidate.price if candidate else None),
        description=_section_value(labels, DESCRIPTION_HEADINGS),
        composition=_section_value(labels, COMPOSITION_HEADINGS),
        status=status,
        delivery_window=delivery_window,
    )


def parse_localized_date(value: str) -> date:
    match = re.search(r"(?:^|,\s*)(\d{1,2}) ([A-Za-z]+) (\d{4})$", value.strip())
    if not match:
        raise ValueError(value)
    month = MONTHS.get(match.group(2).casefold())
    if not month:
        raise ValueError(value)
    return date(int(match.group(3)), month, int(match.group(1)))
