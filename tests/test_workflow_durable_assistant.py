from contextlib import contextmanager
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

from kulina_automation.assistant_formats import active_orders_payload
from kulina_automation.assistant_intent import IntentEnvelope, IntentName
from kulina_automation.config import Config
from kulina_automation.models import (
    ActiveOrder,
    DayRecommendation,
    MenuCandidate,
    Proposal,
)
from kulina_automation.store import Store
from kulina_automation.workflow import Workflow


FRIDAY = date(2026, 7, 31)


class FakeTelegram:
    def __init__(self, updates=None):
        self.updates = list(updates or [])
        self.messages: list[dict[str, object]] = []
        self.callbacks: list[tuple[str, str]] = []

    def get_updates(self, offset, timeout=0):
        del timeout
        return [
            update
            for update in self.updates
            if offset is None or int(update["update_id"]) >= offset
        ]

    def send_message(self, text, **kwargs):
        message_id = len(self.messages) + 1
        self.messages.append(
            {"message_id": message_id, "text": text, **kwargs}
        )
        return message_id

    def send_chat_action(self):
        return None

    def answer_callback(self, callback_id, text):
        self.callbacks.append((callback_id, text))
        return True

    def authorized_message(self, message):
        return message.get("authorized") is True

    def authorized_callback(self, callback):
        return callback.get("authorized") is True


class FlakyTelegram(FakeTelegram):
    def __init__(self, failures: int):
        super().__init__()
        self.failures = failures

    def send_message(self, text, **kwargs):
        if self.failures:
            self.failures -= 1
            raise RuntimeError("telegram unavailable")
        return super().send_message(text, **kwargs)


class FakeDriver:
    def __init__(self):
        self.read_sessions = 0
        self.active = [
            ActiveOrder(
                FRIDAY,
                "Nasi Ayam Taliwang & Plecing Kangkung",
                "Terjadwal",
            )
        ]

    @contextmanager
    def read_session(self):
        self.read_sessions += 1
        yield self

    def active_orders(self):
        return list(self.active)


def message_update(update_id: int, text: str) -> dict[str, object]:
    return {
        "update_id": update_id,
        "message": {
            "message_id": update_id,
            "text": text,
            "authorized": True,
        },
    }


class WorkflowDurableAssistantTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name) / "state.sqlite3")
        self.config = Config(
            codex_binary="/nonexistent/codex",
            live_ordering_enabled=False,
            live_cancellation_enabled=False,
            live_replacement_enabled=False,
        )
        self.driver = FakeDriver()
        self.store.put_snapshot(
            "orders",
            active_orders_payload(self.driver.active),
            source="test_fixture",
            captured_at=datetime.now(ZoneInfo("Asia/Jakarta")),
            scope="active_schedule",
            complete=True,
            locale="id-ID",
        )

    def tearDown(self) -> None:
        self.store.close()
        self.temp.cleanup()

    def workflow(self, telegram: FakeTelegram) -> Workflow:
        workflow = Workflow.__new__(Workflow)
        workflow.config = self.config
        workflow.store = self.store
        workflow.telegram = telegram
        workflow.driver = self.driver
        workflow.zone = ZoneInfo("Asia/Jakarta")
        workflow._active_update_id = None
        workflow._active_reply_sequence = 0
        return workflow

    def test_date_specific_cancel_prepares_exact_action_not_discard(self) -> None:
        telegram = FakeTelegram()
        workflow = self.workflow(telegram)

        self.assertTrue(workflow._handle_update(message_update(1, "/cancel Friday")))

        pending = self.store.current_pending_action()
        self.assertIsNotNone(pending)
        self.assertEqual(pending["action_type"], "cancel_order")
        self.assertEqual(pending["payload"]["delivery_date"], "2026-07-31")
        self.assertIn(
            "Nasi Ayam Taliwang & Plecing Kangkung",
            str(telegram.messages[-1]["text"]),
        )
        self.assertNotIn("Proposal discarded", str(telegram.messages[-1]["text"]))

    def test_confirmed_cancel_is_hash_bound_but_noops_while_flag_is_off(self) -> None:
        telegram = FakeTelegram()
        workflow = self.workflow(telegram)
        workflow._handle_update(message_update(1, "Cancel Friday’s order"))
        keyboard = telegram.messages[-1]["reply_markup"]
        callback_data = keyboard["inline_keyboard"][0][0]["callback_data"]

        handled = workflow._handle_update(
            {
                "update_id": 2,
                "callback_query": {
                    "id": "callback-2",
                    "data": callback_data,
                    "authorized": True,
                },
            }
        )

        self.assertTrue(handled)
        row = self.store.connection.execute(
            "SELECT status,result_json FROM pending_actions"
        ).fetchone()
        self.assertEqual(row["status"], "blocked")
        self.assertIn('"changed":false', row["result_json"])
        self.assertEqual(len(self.driver.active), 1)
        self.assertIn("No order changed", str(telegram.messages[-1]["text"]))

    def test_inbox_and_replies_are_durable_and_duplicate_safe(self) -> None:
        duplicate = message_update(10, "/orders")
        telegram = FakeTelegram([duplicate, duplicate])
        workflow = self.workflow(telegram)

        processed = workflow.process_updates(timeout=20)
        processed_again = workflow.process_updates(timeout=20)

        self.assertEqual(processed, 1)
        self.assertEqual(processed_again, 0)
        self.assertEqual(self.store.telegram_inbox_stats(), {"completed": 1})
        self.assertEqual(self.store.telegram_outbox_stats(), {"sent": 1})
        self.assertEqual(len(telegram.messages), 1)
        self.assertEqual(self.driver.read_sessions, 0)
        self.assertIn("🧠 MEMORY", str(telegram.messages[-1]["text"]))

    def test_ingress_acknowledges_before_slow_work_is_processed(self) -> None:
        telegram = FakeTelegram([message_update(15, "/orders")])
        workflow = self.workflow(telegram)

        received = workflow._poll_telegram_updates(
            self.store,
            telegram,
            timeout=20,
            acknowledge=True,
        )

        self.assertEqual(received, 1)
        self.assertEqual(self.store.telegram_inbox_stats(), {"pending": 1})
        self.assertEqual(len(telegram.messages), 1)
        self.assertIn("queued", str(telegram.messages[0]["text"]))
        self.assertEqual(self.driver.read_sessions, 0)

        self.assertEqual(workflow.process_updates(fetch=False), 1)
        self.assertEqual(self.store.telegram_inbox_stats(), {"completed": 1})
        self.assertEqual(self.driver.read_sessions, 0)
        self.assertIn("🧠 MEMORY", str(telegram.messages[-1]["text"]))

    def test_poison_update_dead_letters_without_blocking_later_update(self) -> None:
        poison = message_update(30, "poison")
        healthy = message_update(31, "/orders")
        telegram = FakeTelegram([poison, healthy])
        workflow = self.workflow(telegram)

        def install_poison_handler(target_workflow):
            real_handler = target_workflow._handle_update

            def fail_poison(update):
                if int(update["update_id"]) == 30:
                    raise RuntimeError("permanent poison update")
                return real_handler(update)

            target_workflow._handle_update = fail_poison

        install_poison_handler(workflow)
        self.assertEqual(workflow.process_updates(), 0)
        self.assertEqual(
            self.store.telegram_inbox_stats(),
            {"failed": 1, "pending": 1},
        )
        self.assertEqual(telegram.messages, [])

        database = Path(self.temp.name) / "state.sqlite3"
        for expected_attempt in (2, 3):
            self.store.close()
            self.store = Store(database)
            self.store.connection.execute(
                """
                UPDATE telegram_inbox
                SET available_at='1970-01-01T00:00:00+00:00'
                WHERE update_id=30
                """
            )
            self.store.connection.commit()
            restarted_telegram = FakeTelegram()
            restarted = self.workflow(restarted_telegram)
            install_poison_handler(restarted)
            expected_processed = 1 if expected_attempt == 3 else 0
            self.assertEqual(restarted.process_updates(), expected_processed)
            row = self.store.connection.execute(
                "SELECT status,attempts FROM telegram_inbox WHERE update_id=30"
            ).fetchone()
            self.assertEqual(row["attempts"], expected_attempt)
            if expected_attempt == 3:
                self.assertTrue(
                    any(
                        "stopped retrying to avoid duplicates"
                        in str(message["text"])
                        for message in restarted_telegram.messages
                    )
                )
                self.assertIn(
                    "Nasi Ayam Taliwang & Plecing Kangkung",
                    str(restarted_telegram.messages[-1]["text"]),
                )

        self.assertEqual(row["status"], "dead_lettered")
        self.assertEqual(
            self.store.telegram_inbox_stats(),
            {"completed": 1, "dead_lettered": 1},
        )
        self.assertIsNone(self.store.claim_telegram_update())

    def test_status_command_uses_memory_without_phone_read_session(self) -> None:
        telegram = FakeTelegram()
        workflow = self.workflow(telegram)

        workflow._handle_update(message_update(20, "/status"))

        self.assertEqual(self.driver.read_sessions, 0)
        self.assertIn(
            "Nasi Ayam Taliwang & Plecing Kangkung",
            str(telegram.messages[-1]["text"]),
        )
        self.assertIn("🧠 MEMORY", str(telegram.messages[-1]["text"]))

    def test_proposal_outage_replays_one_persisted_plan_and_links_message(self) -> None:
        telegram = FlakyTelegram(failures=1)
        workflow = self.workflow(telegram)
        workflow._active_update_id = 77
        primary = MenuCandidate.create(FRIDAY, "Vendor A", "Ayam Rica", 36_000)
        backup = MenuCandidate.create(FRIDAY, "Vendor B", "Ikan Bakar", 35_000)
        recommendation = DayRecommendation(
            FRIDAY,
            primary.candidate_id,
            backup.candidate_id,
            "Matches saved preferences.",
        )

        with patch(
            "kulina_automation.workflow.recommend",
            return_value=([recommendation], "test"),
        ):
            with self.assertRaises(RuntimeError):
                workflow._collect_for_dates(
                    [FRIDAY],
                    [],
                    candidates={FRIDAY: [primary, backup]},
                    send=True,
                    reply_to_message_id=77,
                )

        first_row = self.store.connection.execute("SELECT * FROM runs").fetchone()
        self.assertIsNotNone(first_row)
        first_proposal = self.store.proposal(first_row["run_id"])
        self.store.connection.execute(
            "UPDATE telegram_outbox SET available_at='1970-01-01T00:00:00+00:00'"
        )
        self.store.connection.commit()

        telegram.failures = 0
        workflow._active_reply_sequence = 0
        replayed = workflow._collect_for_dates(
            [FRIDAY],
            [],
            candidates={
                FRIDAY: [
                    MenuCandidate.create(
                        FRIDAY, "Changed", "Different live menu", 30_000
                    )
                ]
            },
            send=True,
            reply_to_message_id=77,
        )

        self.assertEqual(replayed.to_dict(), first_proposal.to_dict())
        self.assertEqual(
            self.store.connection.execute("SELECT COUNT(*) FROM runs").fetchone()[0],
            1,
        )
        linked = self.store.get(first_proposal.run_id)
        self.assertEqual(linked["telegram_message_id"], 1)
        self.assertEqual(self.store.telegram_outbox_stats(), {"sent": 1})
        self.assertIn("Ayam Rica", str(telegram.messages[0]["text"]))
        self.assertNotIn("Different live menu", str(telegram.messages[0]["text"]))

    def test_cancel_confirmation_retry_reuses_exact_hash_and_expiry(self) -> None:
        telegram = FlakyTelegram(failures=1)
        workflow = self.workflow(telegram)
        workflow._active_update_id = 88

        with self.assertRaises(RuntimeError):
            workflow._handle_update(message_update(88, "/cancel Friday"))

        action = self.store.current_pending_action()
        original_expiry = action["expires_at"]
        original_hash = action["approval_hash"]
        self.store.connection.execute(
            "UPDATE telegram_outbox SET available_at='1970-01-01T00:00:00+00:00'"
        )
        self.store.connection.commit()

        telegram.failures = 0
        workflow._active_reply_sequence = 0
        workflow._handle_update(message_update(88, "/cancel Friday"))
        replayed = self.store.pending_action(action["action_id"])

        self.assertEqual(replayed["expires_at"], original_expiry)
        self.assertEqual(replayed["approval_hash"], original_hash)
        self.assertEqual(
            self.store.connection.execute(
                "SELECT COUNT(*) FROM pending_actions"
            ).fetchone()[0],
            1,
        )
        callback_data = telegram.messages[-1]["reply_markup"][
            "inline_keyboard"
        ][0][0]["callback_data"]
        self.assertIn(original_hash[:12], callback_data)

    def test_failed_preflight_gates_collection_until_health_recovers(self) -> None:
        telegram = FakeTelegram()
        workflow = self.workflow(telegram)
        workflow._prune_artifacts = lambda: None
        workflow.preflight = MagicMock(side_effect=[False, True])
        workflow.collect = MagicMock(return_value=None)

        class FixedDateTime(datetime):
            current = datetime(
                2026,
                7,
                31,
                10,
                0,
                tzinfo=ZoneInfo("Asia/Jakarta"),
            )

            @classmethod
            def now(cls, tz=None):
                value = cls.current
                return value.astimezone(tz) if tz else value.replace(tzinfo=None)

        with patch("kulina_automation.workflow.datetime", FixedDateTime):
            workflow.scheduled_tick(process_telegram=False)
            self.assertEqual(workflow.preflight.call_count, 1)
            workflow.collect.assert_not_called()

            FixedDateTime.current += timedelta(minutes=5)
            workflow.scheduled_tick(process_telegram=False)

        self.assertEqual(workflow.preflight.call_count, 2)
        workflow.collect.assert_called_once_with(send=True)
        self.assertEqual(
            self.store.meta_get("last_scheduled_collection"),
            "2026-07-31",
        )

    def test_disabled_ordering_go_becomes_terminal_and_does_not_loop(self) -> None:
        telegram = FakeTelegram()
        workflow = self.workflow(telegram)
        primary = MenuCandidate.create(FRIDAY, "A", "Ayam", 36_000)
        backup = MenuCandidate.create(FRIDAY, "B", "Ikan", 35_000)
        proposal = Proposal(
            run_id="blocked-run",
            created_at=datetime.now(ZoneInfo("Asia/Jakarta")),
            expires_at=datetime.now(ZoneInfo("Asia/Jakarta")) + timedelta(hours=1),
            recommendations=(
                DayRecommendation(
                    FRIDAY,
                    primary.candidate_id,
                    backup.candidate_id,
                    "test",
                ),
            ),
            candidates=(primary, backup),
            skipped_dates=(),
            recommender="test",
        )
        self.store.put_proposal(proposal)
        self.store.update_run(proposal.run_id, "approved")

        workflow._execute(proposal.run_id)
        workflow._prune_artifacts = lambda: None
        workflow.scheduled_tick(process_telegram=False)
        workflow.scheduled_tick(process_telegram=False)

        self.assertIsNone(self.store.current())
        self.assertEqual(self.store.get(proposal.run_id)["status"], "blocked")
        self.assertEqual(len(telegram.messages), 1)

    def test_filled_cart_followup_uses_recent_failed_proposal_dates(self) -> None:
        telegram = FakeTelegram()
        workflow = self.workflow(telegram)
        delivery_dates = tuple(date(2026, 8, day) for day in range(3, 8))
        candidates: list[MenuCandidate] = []
        recommendations: list[DayRecommendation] = []
        for delivery_date in delivery_dates:
            primary = MenuCandidate.create(
                delivery_date, "A", f"Ayam {delivery_date.day}", 36_000
            )
            backup = MenuCandidate.create(
                delivery_date, "B", f"Ikan {delivery_date.day}", 35_000
            )
            candidates.extend((primary, backup))
            recommendations.append(
                DayRecommendation(
                    delivery_date,
                    primary.candidate_id,
                    backup.candidate_id,
                    "test",
                )
            )
        proposal = Proposal(
            run_id="recent-failed-cart",
            created_at=datetime.now(ZoneInfo("Asia/Jakarta")),
            expires_at=datetime.now(ZoneInfo("Asia/Jakarta"))
            + timedelta(hours=1),
            recommendations=tuple(recommendations),
            candidates=tuple(candidates),
            skipped_dates=(),
            recommender="test",
        )
        self.store.put_proposal(proposal, status="failed")
        friday_only = IntentEnvelope(
            intent=IntentName.CREATE_ORDER,
            dates=(delivery_dates[-1],),
            needs_clarification=True,
            clarification="Which delivery date?",
            raw_text="pls make the order. The cart already filled in",
        )

        grounded = workflow._ground_cart_order_followup(
            friday_only,
            friday_only.raw_text,
        )

        self.assertEqual(grounded.dates, delivery_dates)
        self.assertFalse(grounded.needs_clarification)
        self.assertIn("recent_failed_cart", grounded.source)

    def test_successful_order_persists_receipt_and_post_action_orders(self) -> None:
        telegram = FakeTelegram()
        workflow = self.workflow(telegram)
        workflow.config = replace(self.config, live_ordering_enabled=True)
        primary = MenuCandidate.create(FRIDAY, "A", "Ayam Rica", 36_000)
        backup = MenuCandidate.create(FRIDAY, "B", "Ikan Bakar", 35_000)
        proposal = Proposal(
            run_id="successful-run",
            created_at=datetime.now(ZoneInfo("Asia/Jakarta")),
            expires_at=datetime.now(ZoneInfo("Asia/Jakarta")) + timedelta(hours=1),
            recommendations=(
                DayRecommendation(
                    FRIDAY,
                    primary.candidate_id,
                    backup.candidate_id,
                    "test",
                ),
            ),
            candidates=(primary, backup),
            skipped_dates=(),
            recommender="test",
        )
        self.store.put_proposal(proposal)
        self.store.update_run(proposal.run_id, "approved")

        class SuccessfulDriver(FakeDriver):
            def execute_proposal(self, _proposal):
                self.active = [ActiveOrder(FRIDAY, primary.name, "Terjadwal")]
                return (primary,), (), "IN-TEST123"

        workflow.driver = SuccessfulDriver()
        workflow._execute(proposal.run_id)

        self.assertEqual(self.store.get(proposal.run_id)["status"], "completed")
        receipt = self.store.latest_memory_snapshot(
            "receipt",
            scope="IN-TEST123",
        )
        self.assertIsNotNone(receipt)
        self.assertEqual(receipt["payload"]["selected"][0]["name"], "Ayam Rica")
        orders = self.store.latest_memory_snapshot(
            "orders",
            scope="active_schedule",
        )
        self.assertEqual(orders["source"], "post_order")
        self.assertEqual(
            orders["payload"]["items"][0]["menu_name"],
            "Ayam Rica",
        )

    def test_uncertain_order_failure_invalidates_affected_memory(self) -> None:
        telegram = FakeTelegram()
        workflow = self.workflow(telegram)
        workflow.config = replace(self.config, live_ordering_enabled=True)
        primary = MenuCandidate.create(FRIDAY, "A", "Ayam Rica", 36_000)
        backup = MenuCandidate.create(FRIDAY, "B", "Ikan Bakar", 35_000)
        proposal = Proposal(
            run_id="uncertain-run",
            created_at=datetime.now(ZoneInfo("Asia/Jakarta")),
            expires_at=datetime.now(ZoneInfo("Asia/Jakarta")) + timedelta(hours=1),
            recommendations=(
                DayRecommendation(
                    FRIDAY,
                    primary.candidate_id,
                    backup.candidate_id,
                    "test",
                ),
            ),
            candidates=(primary, backup),
            skipped_dates=(),
            recommender="test",
        )
        self.store.put_proposal(proposal)
        self.store.update_run(proposal.run_id, "approved")
        workflow._put_menu_offers_memory(
            FRIDAY,
            [primary, backup],
            source="test_fixture",
        )

        class UncertainDriver(FakeDriver):
            def execute_proposal(self, _proposal):
                raise RuntimeError("payment outcome unknown")

        workflow.driver = UncertainDriver()
        workflow._execute(proposal.run_id)

        self.assertEqual(self.store.get(proposal.run_id)["status"], "failed")
        self.assertIsNone(workflow._orders_memory())
        _offers, _snapshots, missing = workflow._offers_memory((FRIDAY,))
        self.assertEqual(missing, (FRIDAY,))
        self.assertIn(
            "invalidated",
            str(telegram.messages[-1]["text"]),
        )

    def test_collection_releases_phone_before_recommendation_and_telegram(self) -> None:
        class SnapshotDriver:
            def __init__(self):
                self.in_session = False

            @contextmanager
            def read_session(self):
                self.in_session = True
                try:
                    yield self
                finally:
                    self.in_session = False

            def active_orders(self):
                return []

            def collect_candidates(self, dates):
                return {
                    day: [
                        MenuCandidate.create(day, "A", f"Ayam {day.day}", 36_000),
                        MenuCandidate.create(day, "B", f"Ikan {day.day}", 35_000),
                    ]
                    for day in dates
                }

        driver = SnapshotDriver()

        class SessionAssertingTelegram(FakeTelegram):
            def send_message(self, text, **kwargs):
                self_outer.assertFalse(driver.in_session)
                return super().send_message(text, **kwargs)

        self_outer = self
        telegram = SessionAssertingTelegram()
        workflow = self.workflow(telegram)
        workflow.driver = driver

        def recommend_after_release(_config, candidates, _history, _preferences):
            self.assertFalse(driver.in_session)
            recommendations = []
            for day, choices in candidates.items():
                recommendations.append(
                    DayRecommendation(
                        day,
                        choices[0].candidate_id,
                        choices[1].candidate_id,
                        "test",
                    )
                )
            return recommendations, "test"

        with patch(
            "kulina_automation.workflow.recommend",
            side_effect=recommend_after_release,
        ):
            proposal = workflow.collect(send=True)

        self.assertIsNotNone(proposal)
        self.assertFalse(driver.in_session)
        self.assertEqual(len(telegram.messages), 1)


if __name__ == "__main__":
    unittest.main()
