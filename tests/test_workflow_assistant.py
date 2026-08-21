from contextlib import contextmanager
from datetime import datetime, timedelta
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

from kulina_automation.assistant_formats import active_orders_payload
from kulina_automation.models import ActiveOrder
from kulina_automation.workflow import Workflow


class FakeStore:
    def __init__(self):
        self.snapshots: dict[tuple[str, str], dict[str, object]] = {}
        self.metadata: dict[str, str] = {}
        self.capture_sessions: dict[str, dict[str, object]] = {}

    def current(self):
        return None

    def latest(self):
        return None

    def conversation_turns(self, **_kwargs):
        return []

    def add_conversation_turn(self, *_args, **_kwargs):
        return 1

    def put_snapshot(self, kind, payload, **kwargs):
        scope = str(kwargs.get("scope", "global"))
        snapshot_id = f"snapshot-{kind}-{scope}"
        captured_at = kwargs.get("captured_at") or datetime.now(
            ZoneInfo("Asia/Jakarta")
        )
        self.snapshots[(kind, scope)] = {
            "snapshot_id": snapshot_id,
            "kind": kind,
            "scope": scope,
            "payload": payload,
            "captured_at": captured_at.isoformat(),
            "provenance": kwargs.get("provenance") or {},
        }
        return snapshot_id

    def start_capture_session(self, kind, *, scope="global", **kwargs):
        capture_id = f"capture-{kind}-{scope}"
        self.capture_sessions[capture_id] = {
            "capture_id": capture_id,
            "kind": kind,
            "scope": scope,
            "source": kwargs.get("source", "test"),
            "status": "running",
            "complete": 0,
            "started_at": datetime.now(ZoneInfo("Asia/Jakarta")).isoformat(),
        }
        return capture_id

    def complete_capture_session(
        self, capture_id, *, complete, status=None, **_kwargs
    ):
        self.capture_sessions[capture_id].update(
            {
                "complete": int(complete),
                "status": status or ("completed" if complete else "partial"),
            }
        )

    def latest_capture_session(self, kind, *, scope):
        return next(
            (
                value
                for value in reversed(list(self.capture_sessions.values()))
                if value["kind"] == kind and value["scope"] == scope
            ),
            None,
        )

    def latest_memory_snapshot(self, kind, *, scope=None):
        return self.snapshots.get((kind, scope or "global"))

    def snapshot_observations(self, kind, **_kwargs):
        return [
            snapshot
            for (snapshot_kind, _scope), snapshot in self.snapshots.items()
            if snapshot_kind == kind
        ]

    def meta_set(self, key, value):
        self.metadata[key] = str(value)

    def meta_get(self, key, default=None):
        return self.metadata.get(key, default)

    def history(self):
        return []

    def preferences(self):
        return {}


class FakeTelegram:
    def __init__(self):
        self.messages: list[str] = []

    def send_message(self, text, **_kwargs):
        self.messages.append(text)
        return len(self.messages)


class FakeDriver:
    def __init__(self, active):
        self.active = active
        self.collect_called = False
        self.read_sessions = 0

    @contextmanager
    def read_session(self):
        self.read_sessions += 1
        yield self

    def active_orders(self):
        return self.active

    def collect_candidates(self, _dates):
        self.collect_called = True
        raise AssertionError("An already-scheduled date must not collect candidates")


def workflow_with_friday_order() -> tuple[Workflow, FakeDriver, FakeTelegram]:
    zone = ZoneInfo("Asia/Jakarta")
    today = datetime.now(zone).date()
    friday = today + timedelta(days=(4 - today.weekday()) % 7)
    menu = "Nasi Ayam Taliwang & Plecing Kangkung"
    driver = FakeDriver([ActiveOrder(friday, menu, "Terjadwal")])
    telegram = FakeTelegram()
    store = FakeStore()
    store.put_snapshot(
        "orders",
        active_orders_payload(driver.active),
        scope="active_schedule",
        captured_at=datetime.now(zone),
    )
    workflow = Workflow.__new__(Workflow)
    workflow.zone = zone
    workflow.store = store
    workflow.driver = driver
    workflow.telegram = telegram
    workflow.config = SimpleNamespace(
        assistant_context_turns=20,
        assistant_context_days=30,
        live_snapshot_ttl_seconds=120,
        codex_binary="/nonexistent/codex",
        codex_timeout_seconds=1,
        timezone="Asia/Jakarta",
    )

    def reply(text, reply_to_message_id=None, **_kwargs):
        return telegram.send_message(
            text,
            reply_to_message_id=reply_to_message_id,
        )

    workflow._reply = reply
    return workflow, driver, telegram


class WorkflowAssistantTests(unittest.TestCase):
    def test_order_request_checks_live_and_does_not_duplicate(self) -> None:
        workflow, driver, telegram = workflow_with_friday_order()
        workflow._answer_question("Pls order menu for Friday", 100)
        self.assertFalse(driver.collect_called)
        self.assertIn(
            "Nasi Ayam Taliwang & Plecing Kangkung — Terjadwal",
            telegram.messages[-1],
        )
        self.assertIn("No duplicate order was created", telegram.messages[-1])

    def test_status_question_uses_memory_without_opening_phone(self) -> None:
        workflow, driver, telegram = workflow_with_friday_order()
        workflow._answer_question("Why my Friday still doesn’t have order?", 101)
        self.assertEqual(driver.read_sessions, 0)
        self.assertIn(
            "Nasi Ayam Taliwang & Plecing Kangkung — Terjadwal",
            telegram.messages[-1],
        )
        self.assertIn("🧠 MEMORY", telegram.messages[-1])
        self.assertIn("all transactions", telegram.messages[-1])

    def test_memory_prefixed_mutation_never_preflights_the_phone(self) -> None:
        workflow, driver, telegram = workflow_with_friday_order()
        with patch.object(workflow, "_prepare_cancel_action") as prepare:
            workflow._answer_question(
                "/memory cancel my Friday order",
                102,
            )
        prepare.assert_not_called()
        self.assertEqual(driver.read_sessions, 0)
        self.assertIn("/memory is read-only", telegram.messages[-1])

    def test_memory_prefixed_proposal_discard_never_changes_state(self) -> None:
        workflow, driver, telegram = workflow_with_friday_order()
        with patch.object(workflow.store, "current") as current:
            workflow._answer_question("/memory cancel proposal", 103)
        current.assert_not_called()
        self.assertEqual(driver.read_sessions, 0)
        self.assertIn("/memory is read-only", telegram.messages[-1])


if __name__ == "__main__":
    unittest.main()
