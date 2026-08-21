"""Structured, privacy-conscious operational audit logging."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any


AUDIT_LOGGER = "kulina.audit"


class AuditFormatter(logging.Formatter):
    """Write one JSON object per line so incidents are easy to reconstruct."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(
                record.created, tz=timezone.utc
            ).isoformat(),
            "event": getattr(record, "audit_event", record.getMessage()),
            "level": record.levelname,
        }
        fields = getattr(record, "audit_fields", {})
        if isinstance(fields, dict):
            payload.update(fields)
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)


def configure_audit_log(path: Path) -> None:
    """Configure a bounded local JSONL trail once per process."""

    logger = logging.getLogger(AUDIT_LOGGER)
    if logger.handlers:
        return
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    handler = RotatingFileHandler(
        path, maxBytes=5_000_000, backupCount=10, encoding="utf-8"
    )
    handler.setFormatter(AuditFormatter())
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False


def audit(event: str, /, **fields: object) -> None:
    """Record operation metadata only; callers must never pass secrets or text."""

    logging.getLogger(AUDIT_LOGGER).info(
        event,
        extra={"audit_event": event, "audit_fields": fields},
    )
