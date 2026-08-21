from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

from kulina_automation.assistant_formats import (
    active_orders_payload,
    menu_candidates_payload,
    menu_detail_payload,
    transaction_payload,
)
from kulina_automation.assistant_intent import (
    IntentEnvelope,
    IntentName,
    ReadMode,
    classify_intent,
)
from kulina_automation.config import Config
from kulina_automation.models import (
    ActiveOrder,
    DayRecommendation,
    MenuCandidate,
    MenuDetail,
    Transaction,
)
from kulina_automation.store import Store
from kulina_automation.telegram import live_query_callback_data
from kulina_automation.workflow import Workflow


ZONE = ZoneInfo("Asia/Jakarta")
CAPTURED_AT = datetime(2026, 7, 25, 14, 2, tzinfo=ZONE)
DELIVERY_DATE = date(2026, 7, 31)
SECOND_DATE = date(2026, 8, 3)
MEMORY_LABEL = (
    "🧠 MEMORY — captured 25 Jul 2026, 14:02 WIB; "
    "Kulina may have changed."
)


class FakeTelegram:
    def __init__(self) -> None:
        self.messages: list[dict[str, object]] = []
        self.callbacks: list[tuple[str, str]] = []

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


class CountingDriver:
    def __init__(
        self,
        *,
        active: list[ActiveOrder] | None = None,
        transactions: list[Transaction] | None = None,
        candidates: dict[date, list[MenuCandidate]] | None = None,
        details: dict[str, MenuDetail] | None = None,
    ) -> None:
        self.active = list(active or [])
        self.transaction_rows = list(transactions or [])
        self.candidates = dict(candidates or {})
        self.details = dict(details or {})
        self.read_sessions = 0
        self.in_session = False

    @contextmanager
    def read_session(self):
        self.read_sessions += 1
        if self.in_session:
            raise AssertionError("Nested driver session")
        self.in_session = True
        try:
            yield self
        finally:
            self.in_session = False

    def _assert_session(self) -> None:
        if not self.in_session:
            raise AssertionError("Phone data was accessed outside a driver session")

    def active_orders(self):
        self._assert_session()
        return list(self.active)

    def transactions(self):
        self._assert_session()
        return list(self.transaction_rows)

    def collect_candidates(self, dates):
        self._assert_session()
        return {
            delivery_date: list(self.candidates.get(delivery_date, []))
            for delivery_date in dates
        }

    def candidates_for_date(self, delivery_date):
        self._assert_session()
        return list(self.candidates.get(delivery_date, []))

    def menu_detail(self, candidate):
        self._assert_session()
        return self.details.get(candidate.candidate_id)


def message_update(update_id: int, text: str) -> dict[str, object]:
    return {
        "update_id": update_id,
        "message": {
            "message_id": update_id,
            "text": text,
            "authorized": True,
        },
    }


def callback_update(
    update_id: int,
    callback_data: str,
) -> dict[str, object]:
    return {
        "update_id": update_id,
        "callback_query": {
            "id": f"callback-{update_id}",
            "data": callback_data,
            "authorized": True,
            "message": {"message_id": update_id + 1_000},
        },
    }


class WorkflowMemoryFirstTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temporary.name) / "state.sqlite3")
        self.config = Config(
            codex_binary="/nonexistent/codex",
            live_ordering_enabled=False,
            live_cancellation_enabled=False,
            live_replacement_enabled=False,
        )
        self.primary = MenuCandidate.create(
            DELIVERY_DATE,
            "Dapur A",
            "Ayam Bakar Kecap",
            36_000,
        )
        self.backup = MenuCandidate.create(
            DELIVERY_DATE,
            "Dapur B",
            "Ikan Rica Pedas",
            35_000,
        )
        self.live_primary = MenuCandidate.create(
            DELIVERY_DATE,
            "Dapur Live",
            "Nasi Ayam Betutu",
            36_000,
        )
        self.remembered_orders = [
            ActiveOrder(
                DELIVERY_DATE,
                "Nasi Ayam Taliwang & Plecing Kangkung",
                "Terjadwal",
            )
        ]
        self.live_orders = [
            ActiveOrder(DELIVERY_DATE, "Nasi Ayam Betutu", "Terjadwal")
        ]
        self.transactions = [
            Transaction(
                transaction_id="IN-66F53C5329",
                created_at=datetime(2026, 7, 25, 14, 19, tzinfo=ZONE),
                item_names=("Nasi Ayam Taliwang & Plecing Kangkung",),
                item_count=1,
                day_count=1,
                status="Lunas",
                note="Pesanan akan diantarkan sesuai jadwal.",
                total=36_000,
            )
        ]
        self.details = {
            self.primary.candidate_id: MenuDetail(
                delivery_date=DELIVERY_DATE,
                name=self.primary.name,
                vendor=self.primary.vendor,
                price=self.primary.price,
                description="Ayam bakar dengan kecap.",
                composition="Nasi, ayam bakar, sayur.",
                status="Tersedia",
                delivery_window="09:00 - 12:30",
            ),
            self.backup.candidate_id: MenuDetail(
                delivery_date=DELIVERY_DATE,
                name=self.backup.name,
                vendor=self.backup.vendor,
                price=self.backup.price,
                description="Ikan dengan bumbu rica pedas.",
                composition="Nasi, ikan, cabai, sayur.",
                status="Tersedia",
                delivery_window="09:00 - 12:30",
            ),
        }
        self.telegram = FakeTelegram()
        self.driver = CountingDriver(
            active=self.live_orders,
            transactions=self.transactions,
            candidates={DELIVERY_DATE: [self.live_primary, self.backup]},
            details=self.details,
        )
        self.workflow = Workflow.__new__(Workflow)
        self.workflow.config = self.config
        self.workflow.store = self.store
        self.workflow.telegram = self.telegram
        self.workflow.driver = self.driver
        self.workflow.zone = ZONE
        self.workflow._active_update_id = None
        self.workflow._active_reply_sequence = 0

    def tearDown(self) -> None:
        self.store.close()
        self.temporary.cleanup()

    def _put_snapshot(
        self,
        kind: str,
        payload: dict[str, object],
        scope: str,
        *,
        complete: bool = True,
    ) -> str:
        return self.store.put_snapshot(
            kind,
            payload,
            source="test_scan",
            captured_at=CAPTURED_AT,
            # Deliberately expired: normal memory reads must still use it.
            expires_at=CAPTURED_AT + timedelta(minutes=1),
            scope=scope,
            complete=complete,
            locale="id-ID",
        )

    def _seed_all_memory(self) -> None:
        self._put_snapshot(
            "orders",
            active_orders_payload(self.remembered_orders),
            "active_schedule",
        )
        self._put_snapshot(
            "transactions",
            {"items": [transaction_payload(item) for item in self.transactions]},
            "recent_visible",
        )
        self._put_snapshot(
            "menu_offers",
            menu_candidates_payload([self.primary, self.backup]),
            DELIVERY_DATE.isoformat(),
        )
        for candidate in (self.primary, self.backup):
            self._put_snapshot(
                "menu_detail",
                menu_detail_payload(self.details[candidate.candidate_id]),
                f"{DELIVERY_DATE.isoformat()}:{candidate.candidate_id}",
            )

    @staticmethod
    def _recommend(
        _config,
        candidates,
        _history,
        _preferences,
    ):
        recommendations = []
        for delivery_date, choices in candidates.items():
            recommendations.append(
                DayRecommendation(
                    delivery_date=delivery_date,
                    primary_candidate_id=choices[0].candidate_id,
                    backup_candidate_id=choices[1].candidate_id,
                    reason="Deterministic test recommendation.",
                )
            )
        return recommendations, "test"

    def test_read_only_questions_use_timestamped_memory_and_never_open_phone(self):
        self._seed_all_memory()
        questions = (
            ("/orders", "Nasi Ayam Taliwang & Plecing Kangkung"),
            ("/transactions", "IN-66F53C5329"),
            (
                "What menus are available on 2026-07-31?",
                "Ayam Bakar Kecap",
            ),
            (
                "What is in Ikan Rica Pedas on 2026-07-31?",
                "Composition: Nasi, ikan, cabai, sayur.",
            ),
            (
                "Recommend a menu for 2026-07-31",
                "My remembered Kulina recommendation:",
            ),
        )

        with patch(
            "kulina_automation.workflow.recommend",
            side_effect=self._recommend,
        ):
            for index, (question, expected) in enumerate(questions, start=1):
                with self.subTest(question=question):
                    self.workflow._answer_question(question, index)
                    answer = str(self.telegram.messages[-1]["text"])
                    self.assertIn(expected, answer)
                    self.assertIn(MEMORY_LABEL, answer)
            self.assertEqual(self.driver.read_sessions, 0)

    def test_preference_question_uses_verified_history_without_phone(self) -> None:
        repeated = Transaction(
            transaction_id="IN-SECOND123",
            created_at=datetime(2026, 7, 18, 14, 19, tzinfo=ZONE),
            item_names=("Nasi Ayam Taliwang & Plecing Kangkung",),
            item_count=1,
            day_count=1,
            status="Lunas",
            note="Pesanan akan diantarkan sesuai jadwal.",
            total=36_000,
        )
        self.store.upsert_transaction_history(
            self.transactions + [repeated],
            source="test_history",
            capture_id="capture-preference-test",
        )
        history_snapshot = self._put_snapshot(
            "order_history",
            {
                "transaction_count": 1,
                "verified_item_count": 1,
                "cutoff": "2026-05-03T00:00:00+07:00",
            },
            "rolling_12_weeks",
        )

        self.assertTrue(
            self.workflow._handle_update(
                message_update(91, "What’s my food preference?")
            )
        )

        answer = str(self.telegram.messages[-1]["text"])
        self.assertIn("Your recent Kulina ordering pattern", answer)
        self.assertIn("Ayam/chicken: 2/2", answer)
        self.assertIn("Nasi Ayam Taliwang", answer)
        self.assertEqual(self.driver.read_sessions, 0)
        turn = self.store.conversation_turns(limit=1)[0]
        self.assertEqual(turn["metadata"]["intent"], "preference_summary")
        self.assertIn(history_snapshot, turn["metadata"]["evidence_ids"])

    def test_missing_or_partial_memory_offers_24_hour_live_check_without_phone(self):
        self._put_snapshot(
            "menu_offers",
            menu_candidates_payload([self.primary, self.backup]),
            DELIVERY_DATE.isoformat(),
        )
        partial_candidate = MenuCandidate.create(
            SECOND_DATE,
            "Dapur Partial",
            "Ayam Belum Terverifikasi",
            34_000,
        )
        self._put_snapshot(
            "menu_offers",
            menu_candidates_payload([partial_candidate]),
            SECOND_DATE.isoformat(),
            complete=False,
        )
        question = (
            "What menus are available on 2026-07-31 and 2026-08-03?"
        )
        intent = IntentEnvelope(
            intent=IntentName.MENU_AVAILABILITY,
            dates=(DELIVERY_DATE, SECOND_DATE),
            confidence=1.0,
            raw_text=question,
            read_mode=ReadMode.MEMORY,
        )

        self.workflow._answer_question(
            question,
            20,
            intent_override=intent,
        )

        self.assertEqual(self.driver.read_sessions, 0)
        message = self.telegram.messages[-1]
        self.assertIn("Memory has no complete menu scan", str(message["text"]))
        self.assertIn(MEMORY_LABEL, str(message["text"]))
        keyboard = message["reply_markup"]
        button = keyboard["inline_keyboard"][0][0]
        self.assertEqual(button["text"], "📱 Check Live")
        row = self.store.connection.execute(
            "SELECT * FROM live_query_callbacks"
        ).fetchone()
        self.assertEqual(row["scope"], "2026-07-31,2026-08-03")
        created = datetime.fromisoformat(str(row["created_at"]))
        expires = datetime.fromisoformat(str(row["expires_at"]))
        self.assertEqual(expires - created, timedelta(hours=24))
        request = self.store.live_query(str(row["query_key"]))["request"]
        self.assertEqual(
            request["intent"]["dates"],
            ["2026-07-31", "2026-08-03"],
        )

    def test_explicit_live_order_read_uses_one_session_persists_and_labels_live(self):
        self._put_snapshot(
            "orders",
            active_orders_payload(self.remembered_orders),
            "active_schedule",
        )

        self.workflow._answer_question(
            "/live show my orders for 2026-07-31",
            30,
        )

        self.assertEqual(self.driver.read_sessions, 1)
        answer = str(self.telegram.messages[-1]["text"])
        self.assertIn("📱 LIVE — checked Kulina", answer)
        self.assertIn("Nasi Ayam Betutu", answer)
        snapshot = self.store.latest_memory_snapshot(
            "orders",
            scope="active_schedule",
        )
        self.assertEqual(snapshot["source"], "explicit_live")
        self.assertEqual(
            snapshot["payload"],
            active_orders_payload(self.live_orders),
        )

    def test_live_callback_is_absolute_date_bound_idempotent_and_persists(self):
        question = "What menus are available on 2026-07-31?"
        intent = IntentEnvelope(
            intent=IntentName.MENU_AVAILABILITY,
            dates=(DELIVERY_DATE,),
            confidence=1.0,
            raw_text=question,
            read_mode=ReadMode.MEMORY,
        )
        self.workflow._answer_question(
            question,
            40,
            intent_override=intent,
        )
        first_message = self.telegram.messages[-1]
        callback_data = first_message["reply_markup"]["inline_keyboard"][0][0][
            "callback_data"
        ]
        query = self.store.connection.execute(
            "SELECT * FROM live_query_callbacks"
        ).fetchone()
        request = self.store.live_query(str(query["query_key"]))["request"]
        self.assertEqual(request["intent"]["dates"], ["2026-07-31"])
        self.assertEqual(query["scope"], "2026-07-31")

        self.assertTrue(
            self.workflow._handle_update(callback_update(41, callback_data))
        )
        self.assertEqual(self.driver.read_sessions, 1)
        self.assertIn(
            "📱 LIVE — checked Kulina",
            str(self.telegram.messages[-1]["text"]),
        )
        snapshot = self.store.latest_memory_snapshot(
            "menu_offers",
            scope=DELIVERY_DATE.isoformat(),
        )
        self.assertIsNotNone(snapshot)
        self.assertEqual(snapshot["source"], "explicit_live")
        completed = self.store.live_query(str(query["query_key"]))
        self.assertEqual(completed["status"], "completed")
        self.assertEqual(completed["attempts"], 1)
        self.assertTrue(completed["result"]["live_succeeded"])
        self.assertEqual(completed["result"]["result_sources"], ["live"])
        self.assertEqual(
            completed["result"]["live_evidence_ids"],
            completed["result"]["evidence_ids"],
        )
        self.assertEqual(completed["result"]["memory_evidence_ids"], [])
        self.assertEqual(completed["result"]["derived_evidence_ids"], [])

        self.assertTrue(
            self.workflow._handle_update(callback_update(42, callback_data))
        )
        self.assertEqual(self.driver.read_sessions, 1)
        replayed = self.store.live_query(str(query["query_key"]))
        self.assertEqual(replayed["attempts"], 1)
        self.assertEqual(self.telegram.callbacks[-1][1], "Already checked")

    def test_live_callback_exception_stays_failed_and_duplicate_reports_failure(self):
        question = "What menus are available on 2026-07-31?"
        intent = IntentEnvelope(
            intent=IntentName.MENU_AVAILABILITY,
            dates=(DELIVERY_DATE,),
            confidence=1.0,
            raw_text=question,
            read_mode=ReadMode.MEMORY,
        )
        self.workflow._answer_question(
            question,
            43,
            intent_override=intent,
        )
        callback_data = self.telegram.messages[-1]["reply_markup"][
            "inline_keyboard"
        ][0][0]["callback_data"]
        query = self.store.connection.execute(
            "SELECT query_key FROM live_query_callbacks"
        ).fetchone()
        query_key = str(query["query_key"])

        with patch.object(
            self.workflow,
            "_answer_question",
            side_effect=RuntimeError("simulated live read failure"),
        ):
            self.assertTrue(
                self.workflow._handle_update(
                    callback_update(44, callback_data)
                )
            )

        failed = self.store.live_query(query_key)
        self.assertEqual(failed["status"], "failed")
        self.assertIn("RuntimeError", str(failed["error"]))

        self.assertTrue(
            self.workflow._handle_update(callback_update(45, callback_data))
        )
        self.assertEqual(
            self.telegram.callbacks[-1][1],
            "Previous check failed; use /live to try again",
        )
        self.assertEqual(self.driver.read_sessions, 0)

    def test_legacy_live_callback_with_too_many_dates_is_rejected_before_phone(self):
        dates = tuple(
            DELIVERY_DATE + timedelta(days=offset)
            for offset in range(7)
        )
        intent = IntentEnvelope(
            intent=IntentName.ORDER_STATUS,
            dates=dates,
            confidence=1.0,
            raw_text="Have I ordered next week?",
            read_mode=ReadMode.MEMORY,
        )
        self.store.put_live_query(
            "turn:700",
            intent.intent.value,
            ",".join(item.isoformat() for item in dates),
            {
                "question": intent.raw_text,
                "intent": intent.to_dict(),
                "reply_to_message_id": 700,
                "turn_id": 700,
            },
        )
        callback_data = live_query_callback_data(
            700,
            datetime.now(timezone.utc) + timedelta(hours=1),
        )

        self.assertTrue(
            self.workflow._handle_update(
                callback_update(48, callback_data)
            )
        )

        failed = self.store.live_query("turn:700")
        self.assertEqual(failed["status"], "failed")
        self.assertIn(
            "no longer safe",
            str(failed["error"]),
        )
        self.assertEqual(self.driver.read_sessions, 0)
        self.assertEqual(
            self.telegram.callbacks[-1][1],
            "Saved check is invalid; send a new /live request",
        )

    def test_live_recommendation_records_mixed_live_and_memory_sources(self):
        intent = IntentEnvelope(
            intent=IntentName.RECOMMENDATION,
            dates=(DELIVERY_DATE,),
            confidence=1.0,
            raw_text="Check live and recommend a Friday menu",
            read_mode=ReadMode.LIVE,
        )

        with patch(
            "kulina_automation.workflow.recommend",
            side_effect=self._recommend,
        ):
            self.workflow._answer_question(
                intent.raw_text,
                46,
                intent_override=intent,
            )

        metadata = self.store.conversation_turns()[-1]["metadata"]
        self.assertTrue(metadata["live_succeeded"])
        self.assertEqual(metadata["result_sources"], ["live", "memory"])
        self.assertEqual(len(metadata["live_evidence_ids"]), 1)
        self.assertEqual(metadata["memory_evidence_ids"], [])
        self.assertEqual(len(metadata["derived_evidence_ids"]), 1)
        self.assertNotIn(
            metadata["derived_evidence_ids"][0],
            metadata["live_evidence_ids"],
        )
        self.assertEqual(
            metadata["recommendation_input_sources"],
            {
                "inventory": "live",
                "order_history": "memory",
                "preferences": "memory",
            },
        )

    def test_failed_live_recommendation_uses_only_preexisting_memory_fallback(self):
        memory_offer_id = self._put_snapshot(
            "menu_offers",
            menu_candidates_payload([self.primary, self.backup]),
            DELIVERY_DATE.isoformat(),
        )
        self.driver.candidates = {DELIVERY_DATE: []}
        intent = IntentEnvelope(
            intent=IntentName.RECOMMENDATION,
            dates=(DELIVERY_DATE,),
            confidence=1.0,
            raw_text="Check live and recommend a Friday menu",
            read_mode=ReadMode.LIVE,
        )

        with patch(
            "kulina_automation.workflow.recommend",
            side_effect=self._recommend,
        ):
            self.workflow._answer_question(
                intent.raw_text,
                47,
                intent_override=intent,
            )

        answer = str(self.telegram.messages[-1]["text"])
        metadata = self.store.conversation_turns()[-1]["metadata"]
        self.assertIn("Last remembered recommendation", answer)
        self.assertIn("Live catalog coverage failed", answer)
        self.assertFalse(metadata["live_succeeded"])
        self.assertEqual(metadata["result_sources"], ["memory"])
        self.assertEqual(metadata["live_evidence_ids"], [])
        self.assertEqual(metadata["memory_evidence_ids"], [memory_offer_id])
        self.assertEqual(len(metadata["derived_evidence_ids"]), 1)
        self.assertEqual(
            metadata["recommendation_input_sources"]["inventory"],
            "memory",
        )

    def test_expired_live_callback_does_not_scan(self):
        question = "Have I ordered for 2026-07-31?"
        intent = IntentEnvelope(
            intent=IntentName.ORDER_STATUS,
            dates=(DELIVERY_DATE,),
            confidence=1.0,
            raw_text=question,
            read_mode=ReadMode.MEMORY,
        )
        self.workflow._answer_question(
            question,
            50,
            intent_override=intent,
        )
        query = self.store.connection.execute(
            "SELECT * FROM live_query_callbacks"
        ).fetchone()
        turn_id = int(str(query["query_key"]).split(":", 1)[1])
        expired_data = live_query_callback_data(
            turn_id,
            datetime.now(timezone.utc) - timedelta(seconds=1),
        )

        self.assertTrue(
            self.workflow._handle_update(callback_update(51, expired_data))
        )
        self.assertEqual(self.driver.read_sessions, 0)
        self.assertEqual(self.telegram.callbacks[-1][1], "Live-check request expired")
        self.assertEqual(
            self.store.live_query(str(query["query_key"]))["status"],
            "pending",
        )

    def test_forget_memory_confirmation_preserves_receipt_and_audit(self):
        self._seed_all_memory()
        receipt_id = self._put_snapshot(
            "receipt",
            {"order_id": "IN-AUDIT", "result": "paid"},
            "IN-AUDIT",
        )
        self.store.add_history(
            DELIVERY_DATE.isoformat(),
            self.primary.name,
            self.primary.vendor,
            self.primary.price,
            "audit-run",
        )
        self.store.set_preference(
            "explicit:no-beef",
            {"statement": "No beef"},
        )
        self.assertTrue(
            self.store.claim_idempotency(
                "checkout:audit",
                "checkout",
                payload={"order_id": "IN-AUDIT"},
            )
        )
        self.store.complete_idempotency(
            "checkout:audit",
            {"order_id": "IN-AUDIT"},
        )

        self.assertTrue(
            self.workflow._handle_update(message_update(60, "/forget memory"))
        )
        confirmation = self.telegram.messages[-1]
        callback_data = confirmation["reply_markup"]["inline_keyboard"][0][0][
            "callback_data"
        ]
        self.assertTrue(
            self.workflow._handle_update(callback_update(61, callback_data))
        )

        for kind, scope in (
            ("orders", "active_schedule"),
            ("transactions", "recent_visible"),
            ("menu_offers", DELIVERY_DATE.isoformat()),
            (
                "menu_detail",
                f"{DELIVERY_DATE.isoformat()}:{self.primary.candidate_id}",
            ),
        ):
            self.assertIsNone(
                self.store.latest_memory_snapshot(kind, scope=scope)
            )
        receipt = self.store.latest_memory_snapshot(
            "receipt",
            scope="IN-AUDIT",
        )
        self.assertEqual(receipt["snapshot_id"], receipt_id)
        self.assertEqual(self.store.history(), [])
        self.assertEqual(
            self.store.connection.execute(
                "SELECT COUNT(*) FROM history"
            ).fetchone()[0],
            1,
        )
        self.assertIn("explicit:no-beef", self.store.preferences())
        self.assertEqual(
            self.store.idempotency_record("checkout:audit")["result"],
            {"order_id": "IN-AUDIT"},
        )
        action = self.store.connection.execute(
            "SELECT * FROM pending_actions WHERE action_type='forget_memory'"
        ).fetchone()
        self.assertEqual(action["status"], "completed")
        self.assertIn(
            "Operational audit",
            str(self.telegram.messages[-1]["text"]),
        )

    def test_ordinal_followup_reuses_second_saved_entity_without_phone(self):
        self._seed_all_memory()
        self.workflow._answer_question(
            "What menus are available on 2026-07-31?",
            70,
        )

        self.workflow._answer_question("Is the second one spicy?", 71)

        answer = str(self.telegram.messages[-1]["text"])
        self.assertEqual(self.driver.read_sessions, 0)
        self.assertIn("Ikan Rica Pedas", answer)
        self.assertIn("Composition: Nasi, ikan, cabai, sayur.", answer)
        self.assertIn(MEMORY_LABEL, answer)
        last_user = [
            row
            for row in self.store.conversation_turns()
            if row["role"] == "user"
        ][-1]
        self.assertEqual(last_user["metadata"]["menu_name"], "Ikan Rica Pedas")
        self.assertEqual(last_user["metadata"]["dates"], ["2026-07-31"])

    def test_multiple_iso_dates_are_not_double_parsed_and_mutations_stay_strict(self):
        read = classify_intent(
            self.config,
            "What menus are available on 2026-07-31 and 2026-08-03?",
            date(2026, 7, 25),
            [],
        )
        mutation = classify_intent(
            self.config,
            "Cancel my orders on 2026-07-31 and 2026-08-03",
            date(2026, 7, 25),
            [],
        )

        self.assertEqual(read.dates, (DELIVERY_DATE, SECOND_DATE))
        self.assertEqual(mutation.intent, IntentName.CANCEL_ORDER)
        self.assertEqual(mutation.dates, (DELIVERY_DATE, SECOND_DATE))

        self.workflow._answer_question(
            "Cancel my orders on 2026-07-31 and 2026-08-03",
            80,
        )
        self.assertEqual(self.driver.read_sessions, 0)
        self.assertIn(
            "one exact date per confirmation",
            str(self.telegram.messages[-1]["text"]),
        )
        self.assertIsNone(self.store.current_pending_action())


if __name__ == "__main__":
    unittest.main()
