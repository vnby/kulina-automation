from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date, datetime
import hashlib
import json
from typing import Any


@dataclass(frozen=True, slots=True)
class Rect:
    x: float
    y: float
    width: float
    height: float

    @property
    def visible(self) -> bool:
        return self.width > 0 and self.height > 0

    def portal_value(self) -> str:
        return f"{{{{{self.x},{self.y}}},{{{self.width},{self.height}}}}}"


@dataclass(frozen=True, slots=True)
class A11yElement:
    kind: str
    rect: Rect
    label: str = ""
    identifier: str = ""


@dataclass(frozen=True, slots=True)
class MenuCandidate:
    candidate_id: str
    delivery_date: date
    vendor: str
    name: str
    price: int

    @classmethod
    def create(
        cls, delivery_date: date, vendor: str, name: str, price: int
    ) -> "MenuCandidate":
        canonical = "\x1f".join(
            [delivery_date.isoformat(), vendor.strip(), name.strip(), str(price)]
        )
        candidate_id = hashlib.sha256(canonical.encode()).hexdigest()[:16]
        return cls(candidate_id, delivery_date, vendor.strip(), name.strip(), price)

    def to_dict(self) -> dict[str, Any]:
        result = asdict(self)
        result["delivery_date"] = self.delivery_date.isoformat()
        return result


@dataclass(frozen=True, slots=True)
class ActiveOrder:
    delivery_date: date
    menu_name: str
    status: str


@dataclass(frozen=True, slots=True)
class Transaction:
    transaction_id: str
    created_at: datetime | None
    item_names: tuple[str, ...]
    item_count: int
    day_count: int
    status: str
    note: str
    total: int


@dataclass(frozen=True, slots=True)
class MenuDetail:
    delivery_date: date | None
    name: str
    vendor: str
    price: int | None
    description: str
    composition: str
    status: str
    delivery_window: str


@dataclass(frozen=True, slots=True)
class DayRecommendation:
    delivery_date: date
    primary_candidate_id: str
    backup_candidate_id: str
    reason: str

    def to_dict(self) -> dict[str, Any]:
        result = asdict(self)
        result["delivery_date"] = self.delivery_date.isoformat()
        return result


@dataclass(frozen=True, slots=True)
class Proposal:
    run_id: str
    created_at: datetime
    expires_at: datetime
    recommendations: tuple[DayRecommendation, ...]
    candidates: tuple[MenuCandidate, ...]
    skipped_dates: tuple[date, ...]
    recommender: str
    history_summary: str = ""

    def canonical_payload(self) -> dict[str, Any]:
        candidate_map = {candidate.candidate_id: candidate for candidate in self.candidates}
        days = []
        for recommendation in sorted(
            self.recommendations, key=lambda item: item.delivery_date
        ):
            primary = candidate_map[recommendation.primary_candidate_id]
            backup = candidate_map[recommendation.backup_candidate_id]
            days.append(
                {
                    "date": recommendation.delivery_date.isoformat(),
                    "primary": {
                        "id": primary.candidate_id,
                        "name": primary.name,
                        "vendor": primary.vendor,
                        "price": primary.price,
                    },
                    "backup": {
                        "id": backup.candidate_id,
                        "name": backup.name,
                        "vendor": backup.vendor,
                        "price": backup.price,
                    },
                }
            )
        return {
            "run_id": self.run_id,
            "expires_at": self.expires_at.isoformat(),
            "days": days,
            "skipped_dates": sorted(item.isoformat() for item in self.skipped_dates),
        }

    @property
    def approval_hash(self) -> str:
        raw = json.dumps(
            self.canonical_payload(), sort_keys=True, separators=(",", ":")
        ).encode()
        return hashlib.sha256(raw).hexdigest()

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "created_at": self.created_at.isoformat(),
            "expires_at": self.expires_at.isoformat(),
            "recommendations": [item.to_dict() for item in self.recommendations],
            "candidates": [item.to_dict() for item in self.candidates],
            "skipped_dates": [item.isoformat() for item in self.skipped_dates],
            "recommender": self.recommender,
            "history_summary": self.history_summary,
            "approval_hash": self.approval_hash,
        }

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> "Proposal":
        return cls(
            run_id=value["run_id"],
            created_at=datetime.fromisoformat(value["created_at"]),
            expires_at=datetime.fromisoformat(value["expires_at"]),
            recommendations=tuple(
                DayRecommendation(
                    delivery_date=date.fromisoformat(item["delivery_date"]),
                    primary_candidate_id=item["primary_candidate_id"],
                    backup_candidate_id=item["backup_candidate_id"],
                    reason=item["reason"],
                )
                for item in value["recommendations"]
            ),
            candidates=tuple(
                MenuCandidate(
                    candidate_id=item["candidate_id"],
                    delivery_date=date.fromisoformat(item["delivery_date"]),
                    vendor=item["vendor"],
                    name=item["name"],
                    price=int(item["price"]),
                )
                for item in value["candidates"]
            ),
            skipped_dates=tuple(date.fromisoformat(item) for item in value["skipped_dates"]),
            recommender=value["recommender"],
            history_summary=str(value.get("history_summary", "")),
        )
