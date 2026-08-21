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
)
from kulina_automation.assistant_intent import (
    IntentEnvelope,
    IntentName,
    ReadMode,
)
from kulina_automation.config import Config
from kulina_automation.models import (
    ActiveOrder,
    DayRecommendation,
    MenuCandidate,
    Proposal,
)
from kulina_automation.store import Store, pending_action_identity
from kulina_automation.telegram import ActionName, action_callback_data
from kulina_automation.workflow import Workflow


ZONE = ZoneInfo("Asia/Jakarta")
CAPTURED_AT = datetime(2026, 7, 25, 14, 2, tzinfo=ZONE)
FRIDAY = date(2026, 7, 31)
MONDAY = date(2026, 8, 3)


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


class FailFinalLiveAnswerOnce(FakeTelegram):
    def __init__(self) -> None:
        super().__init__()
        self.fail_final_answer = False
        self.failed = False

    def send_message(self, text, **kwargs):
        if (
            self.fail_final_answer
            and not self.failed
            and "📱 LIVE" in str(text)
        ):
            self.failed = True
            raise RuntimeError("telegram unavailable after live capture")
        return super().send_message(text, **kwargs)


class AuditDriver:
    def __init__(self) -> None:
        self.read_sessions = 0
        self.in_session = False
        self.active: list[ActiveOrder] = []
        self.candidates: dict[date, list[MenuCandidate]] = {}

    @contextmanager
    def read_session(self):
        self.read_sessions += 1
        if self.in_session:
            raise AssertionError("nested phone session")
        self.in_session = True
        try:
            yield self
        finally:
            self.in_session = False

    def _assert_session(self) -> None:
        if not self.in_session:
            raise AssertionError("phone read outside a read session")

    def active_orders(self):
        self._assert_session()
        return list(self.active)

    def collect_candidates(self, dates):
        self._assert_session()
        return {
            delivery_date: list(self.candidates.get(delivery_date, []))
            for delivery_date in dates
        }


def callback_update(update_id: int, data: str) -> dict[str, object]:
    return {
        "update_id": update_id,
        "callback_query": {
            "id": f"callback-{update_id}",
            "data": data,
            "authorized": True,
            "message": {"message_id": update_id + 1_000},
        },
    }


class WorkflowMemoryAuditRegressionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.database = Path(self.temporary.name) / "state.sqlite3"
        self.store = Store(self.database)
        self.config = Config(
            codex_binary="/nonexistent/codex",
            live_ordering_enabled=False,
            live_cancellation_enabled=False,
            live_replacement_enabled=False,
        )
        self.telegram = FakeTelegram()
        self.driver = AuditDriver()
        self.workflow = self._workflow(self.telegram)
        self.old_primary = MenuCandidate.create(
            FRIDAY,
            "Dapur Lama",
            "Ayam Proposal Lama",
            36_000,
        )
        self.old_backup = MenuCandidate.create(
            FRIDAY,
            "Dapur Lama Dua",
            "Ikan Proposal Lama",
            35_000,
        )
        self.new_primary = MenuCandidate.create(
            FRIDAY,
            "Dapur Baru",
            "Nasi Ayam Betutu Baru",
            36_000,
        )
        self.new_backup = MenuCandidate.create(
            FRIDAY,
            "Dapur Baru Dua",
            "Ikan Bakar Sambal Matah Baru",
            35_000,
        )

    def tearDown(self) -> None:
        self.store.close()
        self.temporary.cleanup()

    def _workflow(self, telegram: FakeTelegram) -> Workflow:
        workflow = Workflow.__new__(Workflow)
        workflow.config = self.config
        workflow.store = self.store
        workflow.telegram = telegram
        workflow.driver = self.driver
        workflow.zone = ZONE
        workflow._active_update_id = None
        workflow._active_reply_sequence = 0
        workflow._active_live_query_key = None
        return workflow

    @staticmethod
    def _proposal(
        run_id: str,
        created_at: datetime,
        primary: MenuCandidate,
        backup: MenuCandidate,
        *,
        reason: str = "Saved structured recommendation reason.",
    ) -> Proposal:
        return Proposal(
            run_id=run_id,
            created_at=created_at,
            expires_at=created_at + timedelta(days=7),
            recommendations=(
                DayRecommendation(
                    FRIDAY,
                    primary.candidate_id,
                    backup.candidate_id,
                    reason,
                ),
            ),
            candidates=(primary, backup),
            skipped_dates=(),
            recommender="test",
        )

    @staticmethod
    def _recommend(_config, candidates, _history, _preferences):
        recommendations = [
            DayRecommendation(
                delivery_date,
                choices[0].candidate_id,
                choices[1].candidate_id,
                "Recommendation generated from the selected observation.",
            )
            for delivery_date, choices in sorted(candidates.items())
        ]
        return recommendations, "test"

    def _put_offer(
        self,
        delivery_date: date,
        candidates: list[MenuCandidate],
        *,
        captured_at: datetime = CAPTURED_AT,
    ) -> str:
        return self.store.put_snapshot(
            "menu_offers",
            menu_candidates_payload(candidates),
            source="test_scan",
            captured_at=captured_at,
            scope=delivery_date.isoformat(),
            complete=True,
            locale="id-ID",
            provenance={
                "delivery_date": delivery_date.isoformat(),
                "semantic_date_verified": True,
            },
        )

    def test_expired_terminal_or_mismatched_callback_cannot_rewrite_audit(self):
        row_expiry = datetime.now(timezone.utc) + timedelta(hours=1)
        callback_expiry = datetime.now(timezone.utc) - timedelta(seconds=1)

        terminal_payload = {
            "delivery_date": FRIDAY.isoformat(),
            "menu_name": "Ayam Betutu",
            "status": "Terjadwal",
        }
        terminal_id, terminal_hash = pending_action_identity(
            "cancel_order",
            terminal_payload,
            row_expiry,
            "terminal-cancel",
        )
        self.store.put_pending_action(
            terminal_id,
            "cancel_order",
            terminal_hash,
            terminal_payload,
            row_expiry,
            "terminal-cancel",
        )
        terminal_result = {"changed": True, "cancelled": terminal_payload}
        self.store.update_pending_action(
            terminal_id,
            "completed",
            result=terminal_result,
        )
        terminal_callback = action_callback_data(
            ActionName.CANCEL,
            terminal_id,
            terminal_hash,
            callback_expiry,
        )

        self.assertTrue(
            self.workflow._handle_update(
                callback_update(1, terminal_callback)
            )
        )
        terminal = self.store.pending_action(terminal_id)
        self.assertEqual(terminal["status"], "completed")
        self.assertEqual(terminal["result"], terminal_result)
        self.assertEqual(self.telegram.callbacks[-1][1], "Already processed")

        mismatch_payload = {
            "delivery_date": MONDAY.isoformat(),
            "menu_name": "Ikan Bakar",
            "status": "Terjadwal",
        }
        mismatch_id, mismatch_hash = pending_action_identity(
            "cancel_order",
            mismatch_payload,
            row_expiry,
            "mismatched-cancel",
        )
        self.store.put_pending_action(
            mismatch_id,
            "cancel_order",
            mismatch_hash,
            mismatch_payload,
            row_expiry,
            "mismatched-cancel",
        )
        mismatched_callback = action_callback_data(
            ActionName.REPLACE,
            mismatch_id,
            mismatch_hash,
            callback_expiry,
        )

        self.assertTrue(
            self.workflow._handle_update(
                callback_update(2, mismatched_callback)
            )
        )
        mismatched = self.store.pending_action(mismatch_id)
        self.assertEqual(mismatched["status"], "awaiting_confirmation")
        self.assertIsNone(mismatched.get("result"))
        self.assertEqual(
            self.telegram.callbacks[-1][1],
            "Stale or invalid action",
        )

    def test_restart_recovery_invalidates_mutation_memory_and_resumes_forget(self):
        self.store.put_snapshot(
            "orders",
            active_orders_payload(
                [
                    ActiveOrder(FRIDAY, "Ayam Betutu", "Terjadwal"),
                    ActiveOrder(MONDAY, "Ikan Bakar", "Terjadwal"),
                ]
            ),
            source="test_scan",
            captured_at=CAPTURED_AT,
            scope="active_schedule",
            complete=True,
            locale="id-ID",
            provenance={
                "coverage": "complete_active_orders_schedule",
                "all_active_orders": True,
            },
        )
        self._put_offer(
            FRIDAY,
            [self.old_primary, self.old_backup],
        )
        monday_primary = MenuCandidate.create(
            MONDAY,
            "Dapur Senin",
            "Ayam Bakar Senin",
            36_000,
        )
        monday_backup = MenuCandidate.create(
            MONDAY,
            "Dapur Senin Dua",
            "Ikan Bakar Senin",
            35_000,
        )
        self._put_offer(MONDAY, [monday_primary, monday_backup])

        expiry = CAPTURED_AT + timedelta(days=2)
        cancel_payload = {
            "delivery_date": FRIDAY.isoformat(),
            "menu_name": "Ayam Betutu",
            "status": "Terjadwal",
        }
        cancel_id, cancel_hash = pending_action_identity(
            "cancel_order",
            cancel_payload,
            expiry,
            "recover-cancel",
        )
        self.store.put_pending_action(
            cancel_id,
            "cancel_order",
            cancel_hash,
            cancel_payload,
            expiry,
            "recover-cancel",
            status="executing",
            created_at=CAPTURED_AT,
        )
        replacement_payload = {
            "old_order": {
                "delivery_date": MONDAY.isoformat(),
                "menu_name": "Ikan Bakar",
                "status": "Terjadwal",
            },
            "proposal": self._proposal(
                "replacement",
                CAPTURED_AT,
                monday_primary,
                monday_backup,
            ).to_dict(),
        }
        replace_id, replace_hash = pending_action_identity(
            "replace_order",
            replacement_payload,
            expiry,
            "recover-replace",
        )
        self.store.put_pending_action(
            replace_id,
            "replace_order",
            replace_hash,
            replacement_payload,
            expiry,
            "recover-replace",
            status="executing",
            created_at=CAPTURED_AT,
        )

        recovered_at = CAPTURED_AT + timedelta(hours=1)
        recovered = self.store.recover_pending_actions_after_restart(
            recovered_at=recovered_at
        )

        self.assertEqual(recovered["recovery_required"], 2)
        self.assertEqual(
            self.store.pending_action(cancel_id)["status"],
            "recovery_required",
        )
        self.assertEqual(
            self.store.pending_action(replace_id)["status"],
            "recovery_required",
        )
        self.assertEqual(
            self.store.meta_get(
                "memory_invalidated:orders:active_schedule"
            ),
            recovered_at.astimezone(timezone.utc).isoformat(),
        )
        self.assertEqual(
            self.store.meta_get(
                f"memory_invalidated:menu_offers:{FRIDAY.isoformat()}"
            ),
            recovered_at.astimezone(timezone.utc).isoformat(),
        )
        self.assertEqual(
            self.store.meta_get(
                f"memory_invalidated:menu_offers:{MONDAY.isoformat()}"
            ),
            recovered_at.astimezone(timezone.utc).isoformat(),
        )
        self.assertIsNone(self.workflow._orders_memory((FRIDAY,)))
        self.assertEqual(
            self.workflow._offers_memory((FRIDAY, MONDAY))[2],
            (FRIDAY, MONDAY),
        )

        forget_payload = {"snapshot_count": 4, "preserves_audit": True}
        forget_expiry = datetime.now(timezone.utc) + timedelta(hours=1)
        forget_id, forget_hash = pending_action_identity(
            "forget_memory",
            forget_payload,
            forget_expiry,
            "recover-forget",
        )
        self.store.put_pending_action(
            forget_id,
            "forget_memory",
            forget_hash,
            forget_payload,
            forget_expiry,
            "recover-forget",
            status="executing",
        )

        restart_result = self.workflow._recover_interrupted_pending_actions()

        self.assertGreaterEqual(restart_result["retained_approved"], 1)
        self.assertEqual(
            self.store.pending_action(forget_id)["status"],
            "completed",
        )
        self.assertIsNone(
            self.store.latest_memory_snapshot(
                "orders",
                scope="active_schedule",
            )
        )
        self.assertIn(
            "Scanned Kulina memory cleared",
            "\n".join(str(item["text"]) for item in self.telegram.messages),
        )

    def test_new_offer_beats_old_proposal_and_recommendation_is_structured(self):
        old_proposal = self._proposal(
            "old-proposal",
            CAPTURED_AT,
            self.old_primary,
            self.old_backup,
        )
        self.store.put_proposal(old_proposal)
        new_offer_id = self._put_offer(
            FRIDAY,
            [self.new_primary, self.new_backup],
            captured_at=CAPTURED_AT + timedelta(hours=2),
        )
        intent = IntentEnvelope(
            intent=IntentName.RECOMMENDATION,
            dates=(FRIDAY,),
            confidence=1.0,
            raw_text="Recommend Friday",
            read_mode=ReadMode.MEMORY,
        )

        with patch(
            "kulina_automation.workflow.recommend",
            side_effect=self._recommend,
        ):
            self.workflow._answer_question(
                "Recommend Friday",
                10,
                intent_override=intent,
            )

        answer = str(self.telegram.messages[-1]["text"])
        self.assertIn(self.new_primary.name, answer)
        self.assertIn(self.new_backup.name, answer)
        self.assertNotIn(self.old_primary.name, answer)
        recommendation = self.store.latest_memory_snapshot(
            "recommendation",
            scope=FRIDAY.isoformat(),
        )
        self.assertIsNotNone(recommendation)
        self.assertEqual(recommendation["complete"], 1)
        self.assertEqual(
            recommendation["payload"]["inventory_evidence_ids"],
            [new_offer_id],
        )
        structured = Proposal.from_dict(
            recommendation["payload"]["proposal"]
        )
        self.assertEqual(
            {item.name for item in structured.candidates},
            {self.new_primary.name, self.new_backup.name},
        )

        explanation_intent = IntentEnvelope(
            intent=IntentName.RECOMMENDATION_EXPLANATION,
            dates=(FRIDAY,),
            confidence=1.0,
            raw_text=f"Why did you select {self.new_primary.name}?",
            read_mode=ReadMode.MEMORY,
            menu_name=self.new_primary.name,
        )
        seen: list[Proposal] = []

        def explain(_config, proposal, _history, _question):
            seen.append(proposal)
            return "Because it matched the grounded recommendation inputs."

        with patch(
            "kulina_automation.workflow.answer_proposal_question",
            side_effect=explain,
        ):
            self.workflow._answer_question(
                explanation_intent.raw_text,
                11,
                intent_override=explanation_intent,
            )

        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0].run_id, structured.run_id)
        self.assertIn(
            "Because it matched",
            str(self.telegram.messages[-1]["text"]),
        )
        self.assertIn(
            str(recommendation["snapshot_id"]),
            self.store.conversation_turns()[-1]["metadata"]["evidence_ids"],
        )

    def test_explicit_live_general_never_returns_proposal_memory(self):
        proposal = self._proposal(
            "saved-proposal",
            CAPTURED_AT,
            self.old_primary,
            self.old_backup,
        )
        self.store.put_proposal(proposal)
        intent = IntentEnvelope(
            intent=IntentName.GENERAL,
            dates=(),
            confidence=0.2,
            raw_text="/live tell me more",
            read_mode=ReadMode.LIVE,
        )

        self.workflow._answer_question(
            intent.raw_text,
            20,
            intent_override=intent,
        )

        answer = str(self.telegram.messages[-1]["text"])
        self.assertIn("request identifies what to inspect", answer)
        self.assertIn("iPhone was not opened", answer)
        self.assertNotIn(self.old_primary.name, answer)
        self.assertNotIn(self.old_backup.name, answer)
        self.assertEqual(self.driver.read_sessions, 0)

    def test_multidate_live_menu_read_saves_success_and_discloses_failure(self):
        self.driver.candidates = {
            FRIDAY: [self.new_primary, self.new_backup],
            # An empty verified catalog is rejected and recorded as failed.
            MONDAY: [],
        }
        intent = IntentEnvelope(
            intent=IntentName.MENU_AVAILABILITY,
            dates=(FRIDAY, MONDAY),
            confidence=1.0,
            raw_text="/live menus for Friday and Monday",
            read_mode=ReadMode.LIVE,
        )

        self.workflow._answer_question(
            intent.raw_text,
            30,
            intent_override=intent,
        )

        answer = str(self.telegram.messages[-1]["text"])
        self.assertEqual(self.driver.read_sessions, 1)
        self.assertIn(self.new_primary.name, answer)
        self.assertIn("live catalog check failed", answer)
        self.assertIn("Successful dates above were saved independently", answer)
        friday = self.store.latest_memory_snapshot(
            "menu_offers",
            scope=FRIDAY.isoformat(),
        )
        monday = self.store.latest_memory_snapshot(
            "menu_offers",
            scope=MONDAY.isoformat(),
        )
        self.assertIsNotNone(friday)
        self.assertEqual(friday["source"], "explicit_live")
        self.assertIsNone(monday)
        failed_capture = self.store.latest_capture_session(
            "menu_offers",
            scope=MONDAY.isoformat(),
        )
        self.assertEqual(failed_capture["status"], "failed")
        self.assertEqual(failed_capture["complete"], 0)

    def test_legacy_orders_cannot_establish_absence_without_coverage_proof(self):
        self.store.put_snapshot(
            "orders",
            active_orders_payload(
                [ActiveOrder(FRIDAY, "Ayam Betutu", "Terjadwal")]
            ),
            source="legacy-v2",
            captured_at=CAPTURED_AT,
            scope="active_schedule",
            complete=True,
            locale="id-ID",
            provenance={"migrated_from": "v2_snapshots"},
        )
        intent = IntentEnvelope(
            intent=IntentName.ORDER_STATUS,
            dates=(MONDAY,),
            confidence=1.0,
            raw_text=f"Have I ordered for {MONDAY.isoformat()}?",
            read_mode=ReadMode.MEMORY,
        )

        self.workflow._answer_question(
            intent.raw_text,
            40,
            intent_override=intent,
        )

        answer = str(self.telegram.messages[-1]["text"])
        self.assertIn("don’t have a complete saved Orders observation", answer)
        self.assertIn("📱 Check Live", str(self.telegram.messages[-1]["reply_markup"]))
        self.assertNotIn("No active orders matching", answer)
        self.assertEqual(self.driver.read_sessions, 0)

    def test_new_failed_capture_is_disclosed_with_older_memory(self):
        self._put_offer(
            FRIDAY,
            [self.new_primary, self.new_backup],
            captured_at=CAPTURED_AT,
        )
        failed_at = CAPTURED_AT + timedelta(hours=2)
        capture_id = self.store.start_capture_session(
            "menu_offers",
            scope=FRIDAY.isoformat(),
            source="explicit_live",
            started_at=failed_at,
            locale="id-ID",
            provenance={"delivery_date": FRIDAY.isoformat()},
        )
        self.store.complete_capture_session(
            capture_id,
            complete=False,
            status="failed",
            error="ScreenMismatch: incomplete catalog",
            observed_at=failed_at,
        )
        intent = IntentEnvelope(
            intent=IntentName.MENU_AVAILABILITY,
            dates=(FRIDAY,),
            confidence=1.0,
            raw_text=f"What is available on {FRIDAY.isoformat()}?",
            read_mode=ReadMode.MEMORY,
        )

        self.workflow._answer_question(
            intent.raw_text,
            50,
            intent_override=intent,
        )

        answer = str(self.telegram.messages[-1]["text"])
        self.assertIn(self.new_primary.name, answer)
        self.assertIn("⚠️ COVERAGE", answer)
        self.assertIn("a newer", answer)
        self.assertIn("scan failed", answer)
        self.assertIn("last successful observation is shown", answer)
        self.assertEqual(self.driver.read_sessions, 0)

    def test_live_callback_completes_before_delivery_failure_and_never_rescans(self):
        self.driver.candidates = {
            FRIDAY: [self.new_primary, self.new_backup],
        }
        flaky = FailFinalLiveAnswerOnce()
        self.telegram = flaky
        self.workflow = self._workflow(flaky)
        memory_intent = IntentEnvelope(
            intent=IntentName.MENU_AVAILABILITY,
            dates=(FRIDAY,),
            confidence=1.0,
            raw_text=f"What is available on {FRIDAY.isoformat()}?",
            read_mode=ReadMode.MEMORY,
        )
        self.workflow._answer_question(
            memory_intent.raw_text,
            60,
            intent_override=memory_intent,
        )
        callback_data = self.telegram.messages[-1]["reply_markup"][
            "inline_keyboard"
        ][0][0]["callback_data"]
        query_row = self.store.connection.execute(
            "SELECT query_key FROM live_query_callbacks"
        ).fetchone()
        query_key = str(query_row["query_key"])
        flaky.fail_final_answer = True

        self.assertTrue(
            self.workflow._handle_update(
                callback_update(61, callback_data)
            )
        )

        completed = self.store.live_query(query_key)
        self.assertTrue(flaky.failed)
        self.assertEqual(completed["status"], "completed")
        self.assertIn(
            "📱 LIVE",
            completed["result"]["rendered_answer"],
        )
        outbox_id = int(completed["result"]["outbox_id"])
        self.assertEqual(self.store.outbox(outbox_id)["status"], "failed")
        self.assertEqual(self.driver.read_sessions, 1)

        self.store.connection.execute(
            """
            UPDATE telegram_outbox
            SET available_at='1970-01-01T00:00:00+00:00'
            WHERE outbox_id=?
            """,
            (outbox_id,),
        )
        self.store.connection.commit()
        self.store.close()
        self.store = Store(self.database)
        restarted_telegram = FakeTelegram()
        restarted = self._workflow(restarted_telegram)
        self.assertEqual(
            self.store.recover_running_live_queries(),
            {"failed": 0, "expired": 0},
        )

        self.assertTrue(
            restarted._handle_update(
                callback_update(62, callback_data)
            )
        )

        self.assertEqual(self.driver.read_sessions, 1)
        self.assertEqual(
            self.store.live_query(query_key)["status"],
            "completed",
        )
        self.assertEqual(restarted_telegram.callbacks[-1][1], "Already checked")
        self.assertTrue(
            any(
                "📱 LIVE" in str(message["text"])
                for message in restarted_telegram.messages
            )
        )


if __name__ == "__main__":
    unittest.main()
