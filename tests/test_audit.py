from __future__ import annotations

import json
import logging
from pathlib import Path
import tempfile
import unittest

from kulina_automation.audit import AuditFormatter, configure_audit_log


class AuditTests(unittest.TestCase):
    def test_formatter_emits_structured_json(self) -> None:
        record = logging.LogRecord("test", logging.INFO, __file__, 1, "ignored", (), None)
        record.audit_event = "portal.request.succeeded"
        record.audit_fields = {"path": "/state", "duration_ms": 42}

        result = json.loads(AuditFormatter().format(record))

        self.assertEqual(result["event"], "portal.request.succeeded")
        self.assertEqual(result["path"], "/state")
        self.assertEqual(result["duration_ms"], 42)
        self.assertIn("timestamp", result)

    def test_configured_logger_writes_jsonl(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "audit.jsonl"
            logger = logging.getLogger("kulina.audit")
            handlers = list(logger.handlers)
            for handler in handlers:
                logger.removeHandler(handler)
                handler.close()
            try:
                configure_audit_log(path)
                logger.info(
                    "workflow.update.completed",
                    extra={
                        "audit_event": "workflow.update.completed",
                        "audit_fields": {"update_id": 123},
                    },
                )
                for handler in logger.handlers:
                    handler.flush()
                self.assertEqual(
                    json.loads(path.read_text(encoding="utf-8"))["update_id"], 123
                )
            finally:
                for handler in list(logger.handlers):
                    logger.removeHandler(handler)
                    handler.close()
                for handler in handlers:
                    logger.addHandler(handler)

