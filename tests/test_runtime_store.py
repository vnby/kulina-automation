from contextlib import redirect_stderr
from datetime import datetime, timedelta, timezone
import io
from pathlib import Path
import sqlite3
import tempfile
import unittest

from kulina_automation.cli import parser
from kulina_automation.models import Transaction
from kulina_automation.store import (
    MIGRATIONS,
    SCHEMA_VERSION,
    Store,
    pending_action_identity,
)


NOW = datetime(2026, 7, 25, 10, tzinfo=timezone.utc)


class RuntimeStoreTests(unittest.TestCase):
    def make_store(self, directory: str) -> Store:
        return Store(Path(directory) / "state.sqlite3")

    def test_migrates_legacy_database_without_losing_meta(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "state.sqlite3"
            connection = sqlite3.connect(path)
            connection.executescript(
                """
                CREATE TABLE runs (
                    run_id TEXT PRIMARY KEY,status TEXT NOT NULL,created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,approval_hash TEXT NOT NULL,
                    expires_at TEXT NOT NULL,proposal_json TEXT NOT NULL,
                    telegram_message_id INTEGER,error TEXT
                );
                CREATE TABLE meta (key TEXT PRIMARY KEY,value TEXT NOT NULL);
                CREATE TABLE history (
                    delivery_date TEXT NOT NULL,menu_name TEXT NOT NULL,
                    vendor TEXT NOT NULL,price INTEGER NOT NULL,
                    source_run_id TEXT NOT NULL,
                    PRIMARY KEY (delivery_date,menu_name)
                );
                INSERT INTO meta(key,value) VALUES('telegram_update_offset','42');
                """
            )
            connection.commit()
            connection.close()

            store = Store(path)
            self.assertEqual(store.meta_get("telegram_update_offset"), "42")
            version = store.connection.execute("PRAGMA user_version").fetchone()[0]
            self.assertEqual(version, SCHEMA_VERSION)
            tables = {
                row[0]
                for row in store.connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            self.assertIn("telegram_inbox", tables)
            self.assertIn("pending_actions", tables)
            store.close()

    def test_v2_snapshot_migrates_with_complete_legacy_capture(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "state.sqlite3"
            connection = sqlite3.connect(path)
            connection.executescript(MIGRATIONS[0])
            connection.executescript(MIGRATIONS[1])
            connection.execute("PRAGMA user_version = 2")
            connection.execute(
                """
                INSERT INTO snapshots(
                    snapshot_id,kind,payload_json,source,captured_at,expires_at
                ) VALUES(?,?,?,?,?,?)
                """,
                (
                    "v2-orders",
                    "orders",
                    '{"items":["legacy"]}',
                    None,
                    NOW.isoformat(),
                    (NOW + timedelta(minutes=2)).isoformat(),
                ),
            )
            connection.execute(
                """
                INSERT INTO runs(
                    run_id,status,created_at,updated_at,approval_hash,
                    expires_at,proposal_json
                ) VALUES(?,?,?,?,?,?,?)
                """,
                (
                    "completed-v2-proposal",
                    "completed",
                    NOW.isoformat(),
                    NOW.isoformat(),
                    "legacy-hash",
                    (NOW + timedelta(hours=24)).isoformat(),
                    '{"legacy":true}',
                ),
            )
            connection.commit()
            connection.close()

            store = Store(path)
            self.assertEqual(
                store.connection.execute("PRAGMA user_version").fetchone()[0],
                SCHEMA_VERSION,
            )
            migrated = store.latest_memory_snapshot("orders", scope="global")
            self.assertEqual(migrated["snapshot_id"], "v2-orders")
            self.assertEqual(migrated["payload"], {"items": ["legacy"]})
            self.assertEqual(migrated["complete"], 1)
            self.assertEqual(migrated["payload_schema_version"], 1)
            self.assertEqual(migrated["source"], "legacy-v2")
            self.assertEqual(
                migrated["provenance"], {"migrated_from": "v2_snapshots"}
            )
            capture = store.capture_session("legacy_v2-orders")
            self.assertEqual(capture["status"], "completed")
            self.assertEqual(capture["scope"], "global")
            self.assertEqual(capture["source"], "legacy-v2")
            self.assertEqual(
                store.get("completed-v2-proposal")["proposal_json"],
                '{"legacy":true}',
            )
            store.close()

    def test_inbox_is_ingested_once_claimed_and_recovered(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = self.make_store(temporary)
            update = {"update_id": 100, "message": {"text": "status"}}
            self.assertTrue(store.enqueue_telegram_update(update, NOW))
            self.assertFalse(store.enqueue_telegram_update(update, NOW))
            claimed = store.claim_telegram_update(NOW)
            self.assertEqual(claimed["update"], update)
            self.assertEqual(claimed["status"], "processing")
            self.assertEqual(store.recover_processing_updates(), 1)
            claimed = store.claim_telegram_update(NOW)
            self.assertEqual(claimed["attempts"], 2)
            store.complete_telegram_update(100, NOW)
            self.assertIsNone(store.claim_telegram_update(NOW))
            self.assertEqual(store.telegram_inbox_stats(), {"completed": 1})
            store.close()

    def test_inbox_burst_is_ordered_and_exactly_once_across_reopen(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            for update_id in reversed(range(100, 200)):
                store = self.make_store(temporary)
                self.assertTrue(
                    store.enqueue_telegram_update(
                        {"update_id": update_id, "message": {"text": str(update_id)}},
                        NOW,
                    )
                )
                store.close()

            store = self.make_store(temporary)
            processed: list[int] = []
            while claimed := store.claim_telegram_update(NOW):
                processed.append(claimed["update_id"])
                store.complete_telegram_update(claimed["update_id"], NOW)
            self.assertEqual(processed, list(range(100, 200)))
            self.assertEqual(store.telegram_inbox_stats(), {"completed": 100})
            self.assertFalse(
                store.enqueue_telegram_update(
                    {"update_id": 150, "message": {"text": "150"}}, NOW
                )
            )
            store.close()

    def test_failed_inbox_and_outbox_retry_durably(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = self.make_store(temporary)
            store.enqueue_telegram_update({"update_id": 5}, NOW)
            store.claim_telegram_update(NOW)
            retry_at = NOW + timedelta(seconds=10)
            store.fail_telegram_update(5, "temporary", retry_at)
            self.assertIsNone(store.claim_telegram_update(NOW))
            self.assertEqual(
                store.claim_telegram_update(retry_at)["update"]["update_id"], 5
            )

            first = store.enqueue_outbox(
                "reply:5", "sendMessage", {"text": "hello"}, NOW
            )
            second = store.enqueue_outbox(
                "reply:5", "sendMessage", {"text": "hello"}, NOW
            )
            self.assertEqual(first, second)
            replay = store.enqueue_outbox(
                "reply:5", "sendMessage", {"text": "recomputed text"}, NOW
            )
            self.assertEqual(replay, first)
            self.assertEqual(store.outbox(first)["payload"], {"text": "hello"})
            outgoing = store.claim_outbox(NOW)
            self.assertEqual(outgoing["payload"], {"text": "hello"})
            store.fail_outbox(first, "offline", retry_at)
            self.assertIsNone(store.claim_outbox(NOW))
            self.assertEqual(store.claim_outbox(retry_at)["attempts"], 2)
            store.complete_outbox(first, 99, retry_at)
            self.assertIsNone(store.claim_outbox(retry_at))
            health = store.runtime_health()
            self.assertEqual(health["inbox"]["processing"], 1)
            self.assertEqual(health["outbox"], {"sent": 1})
            store.close()

    def test_outbox_replay_after_restart_keeps_first_persisted_payload(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = self.make_store(temporary)
            outbox_id = store.enqueue_outbox(
                "telegram:update:42:reply:0",
                "send_message",
                {"text": "Original deterministic reply"},
                NOW,
            )
            store.close()

            reopened = self.make_store(temporary)
            replay_id = reopened.enqueue_outbox(
                "telegram:update:42:reply:0",
                "send_message",
                {"text": "Different text after live state changed"},
                NOW,
            )
            self.assertEqual(replay_id, outbox_id)
            claimed = reopened.claim_outbox(NOW)
            self.assertEqual(
                claimed["payload"]["text"], "Original deterministic reply"
            )
            reopened.close()

    def test_conversation_window_preferences_and_forget(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = self.make_store(temporary)
            store.add_conversation_turn(
                "user", "old", created_at=NOW - timedelta(days=31)
            )
            for index in range(25):
                store.add_conversation_turn(
                    "user" if index % 2 == 0 else "assistant",
                    f"turn {index}",
                    created_at=NOW + timedelta(seconds=index),
                    metadata={"index": index},
                )
            recent = store.conversation_turns(now=NOW + timedelta(minutes=1))
            self.assertEqual(len(recent), 20)
            self.assertEqual(recent[0]["content"], "turn 5")
            self.assertEqual(recent[-1]["metadata"], {"index": 24})
            store.set_preference("avoid_spicy", True, updated_at=NOW)
            self.assertTrue(store.get_preference("avoid_spicy"))
            self.assertEqual(store.preferences(), {"avoid_spicy": True})
            forgotten = store.forget_conversation()
            self.assertEqual(forgotten, {"turns": 26, "preferences": 1})
            self.assertEqual(store.conversation_turns(now=NOW), [])
            self.assertEqual(store.preferences(), {})
            store.close()

    def test_snapshot_freshness_and_expiry(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = self.make_store(temporary)
            store.put_snapshot(
                "orders",
                {"items": ["A"]},
                snapshot_id="old",
                captured_at=NOW - timedelta(hours=1),
            )
            store.put_snapshot(
                "orders",
                {"items": ["B"]},
                snapshot_id="fresh",
                captured_at=NOW,
                expires_at=NOW + timedelta(minutes=5),
            )
            self.assertEqual(
                store.latest_snapshot("orders", now=NOW)["payload"]["items"], ["B"]
            )
            self.assertIsNone(
                store.latest_snapshot(
                    "orders",
                    max_age_seconds=60,
                    now=NOW + timedelta(minutes=6),
                )
            )
            store.close()

    def test_expired_complete_observations_remain_indefinite_memory(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = self.make_store(temporary)
            for index, scope in enumerate(("date:2026-07-31", "date:2026-08-03")):
                store.put_snapshot(
                    "menu_offers",
                    {"items": [f"menu-{index}"]},
                    scope=scope,
                    captured_at=NOW + timedelta(minutes=index),
                    expires_at=NOW + timedelta(minutes=index + 1),
                    locale="id-ID",
                    provenance={"screen": "Semua Menu", "complete": True},
                    payload_schema_version=2,
                )
            store.close()

            reopened = self.make_store(temporary)
            self.assertIsNone(
                reopened.latest_snapshot(
                    "menu_offers",
                    scope="date:2026-07-31",
                    now=NOW + timedelta(days=1),
                )
            )
            remembered = reopened.latest_memory_snapshot(
                "menu_offers",
                scope="date:2026-07-31",
            )
            self.assertEqual(remembered["payload"]["items"], ["menu-0"])
            self.assertEqual(remembered["locale"], "id-ID")
            self.assertEqual(remembered["payload_schema_version"], 2)
            observations = reopened.snapshot_observations(
                "menu_offers",
                include_expired=True,
            )
            self.assertEqual(len(observations), 2)
            self.assertEqual(
                {row["scope"] for row in observations},
                {"date:2026-07-31", "date:2026-08-03"},
            )
            reopened.close()

    def test_partial_snapshot_never_becomes_authoritative_memory(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = self.make_store(temporary)
            capture_id = store.start_capture_session(
                "orders",
                scope="upcoming",
                started_at=NOW,
                locale="id-ID",
                provenance={"selected_tab": "Pesanan"},
            )
            store.put_snapshot(
                "orders",
                {"items": []},
                scope="upcoming",
                capture_id=capture_id,
                complete=False,
                captured_at=NOW,
                expires_at=NOW + timedelta(minutes=2),
            )
            self.assertIsNone(
                store.latest_memory_snapshot("orders", scope="upcoming")
            )
            all_observations = store.snapshot_observations(
                "orders",
                scope="upcoming",
                complete_only=False,
            )
            self.assertEqual(len(all_observations), 1)
            self.assertEqual(all_observations[0]["complete"], 0)
            self.assertEqual(store.capture_session(capture_id)["status"], "partial")
            store.close()

    def test_snapshot_id_replay_requires_identical_observation(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = self.make_store(temporary)
            first_id = store.put_snapshot(
                "orders",
                {"items": ["Nasi Ayam Betutu"]},
                snapshot_id="stable-observation",
                scope="active_schedule",
                source="explicit_live",
                captured_at=NOW,
                expires_at=NOW + timedelta(minutes=5),
                locale="id-ID",
            )
            replay_id = store.put_snapshot(
                "orders",
                {"items": ["Nasi Ayam Betutu"]},
                snapshot_id="stable-observation",
                scope="active_schedule",
                source="explicit_live",
                captured_at=NOW,
                expires_at=NOW + timedelta(minutes=5),
                locale="id-ID",
            )
            self.assertEqual(first_id, replay_id)

            with self.assertRaisesRegex(ValueError, "Snapshot ID was reused"):
                store.put_snapshot(
                    "orders",
                    {"items": ["Different menu"]},
                    snapshot_id="stable-observation",
                    scope="active_schedule",
                    source="explicit_live",
                    captured_at=NOW,
                    expires_at=NOW + timedelta(minutes=5),
                    locale="id-ID",
                )
            remembered = store.latest_memory_snapshot(
                "orders", scope="active_schedule"
            )
            self.assertEqual(
                remembered["payload"], {"items": ["Nasi Ayam Betutu"]}
            )
            store.close()

    def test_clear_scanned_memory_preserves_audit_and_other_scope(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = self.make_store(temporary)
            target_snapshot = store.put_snapshot(
                "orders",
                {"items": ["Friday"]},
                scope="week:2026-07-27",
                captured_at=NOW,
                provenance={"page": "Pesanan"},
            )
            target_capture = store.latest_memory_snapshot(
                "orders", scope="week:2026-07-27"
            )["capture_id"]
            store.put_snapshot(
                "orders",
                {"items": ["Next week"]},
                scope="week:2026-08-03",
                captured_at=NOW + timedelta(minutes=1),
            )
            store.add_history(
                "2026-07-31",
                "Nasi Ayam Taliwang",
                "MyBites",
                36_000,
                "audit-run",
            )
            store.add_conversation_turn("user", "show my orders", created_at=NOW)
            store.put_live_query(
                "telegram:update:50:live",
                "orders",
                "week:2026-07-27",
                {"dates": ["2026-07-31"]},
                created_at=NOW,
            )
            store.complete_live_query(
                "telegram:update:50:live",
                snapshot_id=target_snapshot,
                capture_id=target_capture,
                result={"items": ["Friday"]},
                completed_at=NOW,
            )

            cleared = store.clear_scanned_memory(
                kind="orders",
                scope="week:2026-07-27",
                cleared_at=NOW + timedelta(hours=1),
            )
            self.assertEqual(cleared["snapshots_deleted"], 1)
            self.assertEqual(cleared["capture_sessions_retained"], 1)
            self.assertEqual(cleared["live_query_results_cleared"], 1)
            self.assertIsNone(
                store.latest_memory_snapshot(
                    "orders", scope="week:2026-07-27"
                )
            )
            self.assertIsNotNone(
                store.latest_memory_snapshot(
                    "orders", scope="week:2026-08-03"
                )
            )
            capture = store.capture_session(target_capture)
            self.assertIsNotNone(capture["memory_cleared_at"])
            query = store.live_query("telegram:update:50:live")
            self.assertEqual(query["status"], "completed")
            self.assertNotIn("result", query)
            self.assertIsNone(query["snapshot_id"])
            self.assertEqual(store.history(), [])
            self.assertEqual(
                store.connection.execute(
                    "SELECT COUNT(*) FROM history"
                ).fetchone()[0],
                1,
            )
            self.assertEqual(len(store.conversation_turns(now=NOW)), 1)
            with self.assertRaisesRegex(ValueError, "cleared capture session"):
                store.put_snapshot(
                    "orders",
                    {"items": ["Friday"]},
                    snapshot_id=target_snapshot,
                    scope="week:2026-07-27",
                    captured_at=NOW,
                    provenance={"page": "Pesanan"},
                )
            self.assertIsNone(
                store.latest_memory_snapshot(
                    "orders", scope="week:2026-07-27"
                )
            )
            store.close()

    def test_verified_history_is_idempotent_filtered_and_rolling(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = self.make_store(temporary)
            recent = Transaction(
                "IN-RECENT",
                NOW - timedelta(weeks=2),
                ("Ayam Balado + Snack", "Ikan Bakar"),
                2,
                2,
                "Lunas",
                "Scheduled",
                72_000,
            )
            old = Transaction(
                "IN-OLD",
                NOW - timedelta(weeks=13),
                ("Old Menu",),
                1,
                1,
                "Paid",
                "Delivered",
                36_000,
            )
            failed = Transaction(
                "IN-FAILED",
                NOW - timedelta(days=1),
                ("Failed Menu",),
                1,
                1,
                "Gagal",
                "Failed",
                36_000,
            )
            store.upsert_transaction_history(
                [recent, old, failed],
                source="test",
                capture_id="capture-test",
            )
            store.upsert_transaction_history(
                [recent],
                source="test-replay",
                capture_id="capture-replay",
            )

            history = store.verified_history(now=NOW, weeks=12)
            self.assertEqual(
                [item["menu_name"] for item in history],
                ["Ayam Balado + Snack", "Ikan Bakar"],
            )
            self.assertTrue(
                all(item["transaction_id"] == "IN-RECENT" for item in history)
            )
            store.close()

    def test_recommendation_preferences_excludes_interrogative_record(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = self.make_store(temporary)
            store.set_preference(
                "bad",
                {
                    "statement": (
                        "Do you know my preference of Kulina order, given my "
                        "previously made orders from the past period?"
                    )
                },
            )
            store.set_preference(
                "good",
                {"statement": "I prefer spicy chicken"},
            )

            self.assertEqual(
                set(store.recommendation_preferences()),
                {"good"},
            )
            self.assertEqual(set(store.preferences()), {"bad", "good"})
            store.close()

    def test_default_memory_clear_keeps_receipts_and_idempotency_audit(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = self.make_store(temporary)
            for kind in (
                "orders",
                "transactions",
                "menu_offers",
                "menu_detail",
            ):
                store.put_snapshot(
                    kind,
                    {"kind": kind},
                    scope="test-scope",
                    captured_at=NOW,
                )
            store.put_snapshot(
                "receipt",
                {"order_id": "IN-AUDIT"},
                scope="test-scope",
                captured_at=NOW,
            )
            self.assertTrue(
                store.claim_idempotency(
                    "checkout:audit",
                    "checkout",
                    payload={"order_id": "IN-AUDIT"},
                    now=NOW,
                )
            )
            store.complete_idempotency(
                "checkout:audit",
                {"order_id": "IN-AUDIT"},
                now=NOW,
            )

            cleared = store.clear_scanned_memory(
                cleared_at=NOW + timedelta(minutes=1)
            )
            self.assertEqual(cleared["snapshots_deleted"], 4)
            for kind in (
                "orders",
                "transactions",
                "menu_offers",
                "menu_detail",
            ):
                self.assertIsNone(
                    store.latest_memory_snapshot(kind, scope="test-scope")
                )
            receipt = store.latest_memory_snapshot(
                "receipt", scope="test-scope"
            )
            self.assertEqual(receipt["payload"], {"order_id": "IN-AUDIT"})
            self.assertEqual(
                store.idempotency_record("checkout:audit")["result"],
                {"order_id": "IN-AUDIT"},
            )
            store.close()

    def test_live_query_is_idempotent_for_24_hours(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = self.make_store(temporary)
            first = store.put_live_query(
                "telegram:update:88:live",
                "menu_offers",
                "date:2026-07-31",
                {"question": "what is available?"},
                created_at=NOW,
            )
            replay = store.put_live_query(
                "telegram:update:88:live",
                "menu_offers",
                "date:2026-07-31",
                {"question": "recomputed wording"},
                created_at=NOW + timedelta(hours=1),
            )
            self.assertEqual(first["created_at"], replay["created_at"])
            self.assertEqual(
                replay["request"], {"question": "what is available?"}
            )
            self.assertEqual(
                datetime.fromisoformat(first["expires_at"])
                - datetime.fromisoformat(first["created_at"]),
                timedelta(hours=24),
            )
            claimed = store.claim_live_query(
                "telegram:update:88:live",
                now=NOW,
            )
            self.assertEqual(claimed["status"], "running")
            store.complete_live_query(
                "telegram:update:88:live",
                result={"menus": ["A"]},
                completed_at=NOW + timedelta(seconds=2),
            )
            completed_replay = store.put_live_query(
                "telegram:update:88:live",
                "menu_offers",
                "date:2026-07-31",
                {"question": "changed again"},
                created_at=NOW + timedelta(hours=2),
            )
            self.assertEqual(completed_replay["status"], "completed")
            self.assertEqual(completed_replay["result"], {"menus": ["A"]})
            self.assertIsNone(
                store.claim_live_query(
                    "telegram:update:88:live",
                    now=NOW + timedelta(hours=2),
                )
            )
            store.close()

    def test_failed_live_query_cannot_be_relabelled_completed(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = self.make_store(temporary)
            store.put_live_query(
                "failed-live",
                "orders",
                "upcoming",
                {"question": "check live"},
                created_at=NOW,
            )
            store.claim_live_query("failed-live", now=NOW)
            store.fail_live_query(
                "failed-live",
                "phone unavailable",
                failed_at=NOW + timedelta(seconds=1),
            )

            with self.assertRaises(KeyError):
                store.complete_live_query(
                    "failed-live",
                    result={"live_succeeded": False},
                    completed_at=NOW + timedelta(seconds=2),
                )

            failed = store.live_query("failed-live")
            self.assertEqual(failed["status"], "failed")
            self.assertEqual(failed["error"], "phone unavailable")
            store.close()

    def test_running_live_queries_recover_or_expire_after_restart(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = self.make_store(temporary)
            store.put_live_query(
                "fresh",
                "orders",
                "upcoming",
                {"fresh": True},
                created_at=NOW,
            )
            store.claim_live_query("fresh", now=NOW)
            old_created = NOW - timedelta(hours=25)
            store.put_live_query(
                "expired",
                "orders",
                "upcoming",
                {"fresh": False},
                created_at=old_created,
            )
            store.claim_live_query(
                "expired",
                now=old_created + timedelta(minutes=1),
            )
            store.close()

            reopened = self.make_store(temporary)
            recovered = reopened.recover_running_live_queries(
                NOW + timedelta(minutes=1)
            )
            self.assertEqual(recovered, {"failed": 1, "expired": 1})
            self.assertEqual(reopened.live_query("fresh")["status"], "failed")
            self.assertEqual(reopened.live_query("expired")["status"], "expired")
            self.assertIsNone(
                reopened.claim_live_query(
                    "fresh",
                    now=NOW + timedelta(minutes=1),
                )
            )
            reopened.close()

    def test_pending_action_hash_expiry_and_exactly_once_claim(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = self.make_store(temporary)
            payload = {"date": "2026-07-31", "menu": "Nasi Ayam Taliwang"}
            expiry = NOW + timedelta(minutes=15)
            action_id, approval_hash = pending_action_identity(
                "cancel_order", payload, expiry, "telegram:20:cancel"
            )
            action = store.put_pending_action(
                action_id,
                "cancel_order",
                approval_hash,
                payload,
                expiry,
                "telegram:20:cancel",
                created_at=NOW,
            )
            duplicate = store.put_pending_action(
                action_id,
                "cancel_order",
                approval_hash,
                payload,
                expiry,
                "telegram:20:cancel",
                created_at=NOW,
            )
            self.assertEqual(action["action_id"], duplicate["action_id"])
            self.assertIsNone(
                store.approve_pending_action(action_id, "wrong", now=NOW)
            )
            approved = store.approve_pending_action(
                action_id, approval_hash, now=NOW
            )
            self.assertEqual(approved["status"], "approved")
            claimed = store.claim_pending_action(action_id, now=NOW)
            self.assertEqual(claimed["status"], "executing")
            self.assertIsNone(store.claim_pending_action(action_id, now=NOW))
            store.update_pending_action(
                action_id, "completed", result={"cancelled": True}, updated_at=NOW
            )
            self.assertEqual(
                store.pending_action(action_id)["result"], {"cancelled": True}
            )

            expiring_payload = {"date": "2026-08-03"}
            expired_id, expired_hash = pending_action_identity(
                "cancel_order",
                expiring_payload,
                NOW,
                "telegram:21:cancel",
            )
            store.put_pending_action(
                expired_id,
                "cancel_order",
                expired_hash,
                expiring_payload,
                NOW,
                "telegram:21:cancel",
                created_at=NOW - timedelta(minutes=1),
            )
            expired = store.approve_pending_action(
                expired_id, expired_hash, now=NOW
            )
            self.assertEqual(expired["status"], "expired")
            store.close()

    def test_restart_never_replays_approved_or_executing_disabled_actions(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = self.make_store(temporary)
            expiry = NOW + timedelta(minutes=15)
            approved_payload = {"date": "2026-07-31"}
            approved_id, approved_hash = pending_action_identity(
                "cancel_order",
                approved_payload,
                expiry,
                "telegram:approved",
            )
            store.put_pending_action(
                approved_id,
                "cancel_order",
                approved_hash,
                approved_payload,
                expiry,
                "telegram:approved",
                created_at=NOW,
            )
            store.approve_pending_action(approved_id, approved_hash, now=NOW)

            executing_payload = {"date": "2026-08-03"}
            executing_id, executing_hash = pending_action_identity(
                "replace_order",
                executing_payload,
                expiry,
                "telegram:executing",
            )
            store.put_pending_action(
                executing_id,
                "replace_order",
                executing_hash,
                executing_payload,
                expiry,
                "telegram:executing",
                created_at=NOW,
            )
            store.approve_pending_action(executing_id, executing_hash, now=NOW)
            store.claim_pending_action(executing_id, now=NOW)
            store.close()

            reopened = self.make_store(temporary)
            recovered = reopened.recover_pending_actions_after_restart(
                set(),
                recovered_at=NOW + timedelta(seconds=1),
            )
            self.assertEqual(
                recovered,
                {
                    "blocked": 1,
                    "recovery_required": 1,
                    "retained_approved": 0,
                },
            )
            approved = reopened.pending_action(approved_id)
            executing = reopened.pending_action(executing_id)
            self.assertEqual(approved["status"], "blocked")
            self.assertEqual(approved["result"]["changed"], False)
            self.assertEqual(executing["status"], "recovery_required")
            self.assertIsNone(executing["result"]["changed"])
            self.assertIsNone(reopened.claim_pending_action(approved_id, now=NOW))
            self.assertIsNone(reopened.claim_pending_action(executing_id, now=NOW))
            self.assertEqual(
                reopened.recover_pending_actions_after_restart(
                    set(),
                    recovered_at=NOW + timedelta(seconds=2),
                ),
                {
                    "blocked": 0,
                    "recovery_required": 0,
                    "retained_approved": 0,
                },
            )
            reopened.close()

    def test_corrupt_executing_order_is_quarantined_on_restart(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = self.make_store(temporary)
            store.connection.execute(
                """
                INSERT INTO runs(
                    run_id,status,created_at,updated_at,approval_hash,
                    expires_at,proposal_json
                ) VALUES(?,?,?,?,?,?,?)
                """,
                (
                    "corrupt-executing",
                    "executing",
                    NOW.isoformat(),
                    NOW.isoformat(),
                    "hash",
                    (NOW + timedelta(hours=1)).isoformat(),
                    "{not-json",
                ),
            )
            store.connection.commit()

            recovered_at = NOW + timedelta(seconds=1)
            recovered = store.recover_order_runs_after_restart(
                recovered_at=recovered_at
            )

            self.assertEqual(
                recovered, {"blocked": 0, "recovery_required": 1}
            )
            run = store.get("corrupt-executing")
            self.assertEqual(run["status"], "recovery_required")
            self.assertIn("unreadable saved details", run["error"])
            self.assertEqual(
                store.meta_get(
                    "memory_invalidated:orders:active_schedule"
                ),
                recovered_at.isoformat(),
            )
            self.assertEqual(
                store.recover_order_runs_after_restart(
                    recovered_at=recovered_at + timedelta(seconds=1)
                ),
                {"blocked": 0, "recovery_required": 0},
            )
            store.close()

    def test_processing_update_at_attempt_limit_dead_letters_on_restart(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = self.make_store(temporary)
            store.enqueue_telegram_update({"update_id": 9}, NOW)
            for attempt in range(3):
                claimed = store.claim_telegram_update(NOW)
                self.assertEqual(claimed["attempts"], attempt + 1)
                if attempt < 2:
                    store.fail_telegram_update(9, "poison", NOW, max_attempts=3)
            store.close()

            reopened = self.make_store(temporary)
            self.assertEqual(
                reopened.recover_processing_updates(max_attempts=3),
                1,
            )
            self.assertEqual(
                reopened.telegram_inbox_stats(), {"dead_lettered": 1}
            )
            self.assertIsNone(reopened.claim_telegram_update(NOW))
            reopened.close()

    def test_generic_idempotency_rejects_replay(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = self.make_store(temporary)
            self.assertTrue(
                store.claim_idempotency(
                    "checkout:abc", "checkout", payload={"run": "abc"}, now=NOW
                )
            )
            self.assertFalse(
                store.claim_idempotency(
                    "checkout:abc", "checkout", payload={"run": "abc"}, now=NOW
                )
            )
            store.complete_idempotency(
                "checkout:abc", {"order_id": "123"}, now=NOW
            )
            self.assertEqual(
                store.idempotency_record("checkout:abc")["result"],
                {"order_id": "123"},
            )
            store.close()

    def test_cli_worker_modes_are_explicit(self) -> None:
        self.assertTrue(parser().parse_args(["worker", "--once"]).once)
        self.assertTrue(parser().parse_args(["worker", "--daemon"]).daemon)
        with redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                parser().parse_args(["worker"])

    def test_launch_agent_uses_persistent_daemon(self) -> None:
        template = (
            Path(__file__).parents[1]
            / "support"
            / "com.alvin.kulina-automation.plist.template"
        ).read_text()
        self.assertIn("<string>--daemon</string>", template)
        self.assertIn("<key>KeepAlive</key>", template)
        self.assertNotIn("<key>StartInterval</key>", template)
        self.assertNotIn("__WORKER_INTERVAL__", template)


if __name__ == "__main__":
    unittest.main()
