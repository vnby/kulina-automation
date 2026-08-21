from datetime import date, datetime, timedelta, timezone
import json
import unittest

from kulina_automation.assistant_formats import format_evidence_source
from kulina_automation.models import DayRecommendation, MenuCandidate, Proposal
from kulina_automation.telegram import (
    ActionName,
    TelegramClient,
    TelegramError,
    action_callback_data,
    cancel_confirmation_keyboard,
    parse_action_callback,
    proposal_message,
    replace_confirmation_keyboard,
)


class TelegramTests(unittest.TestCase):
    def setUp(self) -> None:
        self.client = TelegramClient("unused", 123, 123)

    def test_private_allowlist(self) -> None:
        message = {
            "from": {"id": 123},
            "chat": {"id": 123, "type": "private"},
        }
        self.assertTrue(self.client.authorized_message(message))
        message["from"]["id"] = 999
        self.assertFalse(self.client.authorized_message(message))

    def test_expired_callback_acknowledgement_is_nonfatal(self) -> None:
        def unavailable(method, data=None):
            raise TelegramError("expired")

        self.client.call = unavailable
        self.assertFalse(self.client.answer_callback("old-query", "Accepted"))

    def test_callback_requires_private_allowed_chat(self) -> None:
        callback = {
            "from": {"id": 123},
            "message": {"chat": {"id": 123, "type": "private"}},
        }
        self.assertTrue(self.client.authorized_callback(callback))
        callback["message"]["chat"]["type"] = "group"
        self.assertFalse(self.client.authorized_callback(callback))

    def test_send_message_can_reply_to_question(self) -> None:
        captured = {}

        def call(method, data=None, **_kwargs):
            captured["method"] = method
            captured["data"] = data
            return {"message_id": 55}

        self.client.call = call
        message_id = self.client.send_message(
            "Grounded answer",
            reply_to_message_id=42,
        )
        self.assertEqual(message_id, 55)
        self.assertEqual(captured["method"], "sendMessage")
        self.assertEqual(
            captured["data"]["reply_parameters"],
            '{"message_id":42}',
        )

    def test_get_updates_supports_long_poll_and_one_arg_compatibility(self) -> None:
        captured = []

        def call(method, data=None, **_kwargs):
            captured.append((method, data))
            return []

        self.client.call = call
        self.assertEqual(self.client.get_updates(25), [])
        self.assertEqual(captured[-1][1]["timeout"], 0)
        self.assertEqual(self.client.get_updates(26, timeout=20), [])
        self.assertEqual(captured[-1][1]["offset"], 26)
        self.assertEqual(captured[-1][1]["timeout"], 20)

    def test_long_poll_timeout_is_limited_to_telegram_range(self) -> None:
        captured = {}

        def call(_method, data=None, **_kwargs):
            captured.update(data)
            return []

        self.client.call = call
        self.client.get_updates(None, timeout=999)
        self.assertEqual(captured["timeout"], 50)

    def test_expiring_cancel_callback_is_hash_bound(self) -> None:
        expires = datetime.now(timezone.utc) + timedelta(minutes=15)
        digest = "0123456789abcdef" * 4
        data = action_callback_data(
            ActionName.CANCEL,
            "action123456",
            digest,
            expires,
        )
        self.assertLessEqual(len(data.encode()), 64)
        parsed = parse_action_callback(data)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed.action, ActionName.CANCEL)
        self.assertTrue(parsed.matches("action123456", digest))
        self.assertFalse(parsed.matches("different", digest))
        self.assertFalse(parsed.matches("action123456", "f" * 64))
        self.assertFalse(parsed.is_expired(expires - timedelta(seconds=1)))
        self.assertTrue(parsed.is_expired(expires + timedelta(seconds=1)))

    def test_expiring_callback_uses_up_to_sixteen_action_id_chars(self) -> None:
        expires = datetime.now(timezone.utc) + timedelta(minutes=15)
        data = action_callback_data(
            ActionName.REPLACE,
            "1234567890abcdef-extra",
            "b" * 64,
            expires,
        )
        parsed = parse_action_callback(data)
        self.assertEqual(parsed.action_token, "1234567890abcdef")
        self.assertTrue(parsed.matches("1234567890abcdef-extra", "b" * 64))

    def test_cancel_and_replace_keyboards_have_safe_dismissal(self) -> None:
        expires = datetime.now(timezone.utc) + timedelta(minutes=15)
        digest = "a" * 64
        cancel = cancel_confirmation_keyboard("cancel01", digest, expires)
        replace = replace_confirmation_keyboard("replace1", digest, expires)
        for keyboard, expected in (
            (cancel, ActionName.CANCEL),
            (replace, ActionName.REPLACE),
        ):
            confirm_data = keyboard["inline_keyboard"][0][0]["callback_data"]
            dismiss_data = keyboard["inline_keyboard"][1][0]["callback_data"]
            self.assertEqual(parse_action_callback(confirm_data).action, expected)
            self.assertEqual(
                parse_action_callback(dismiss_data).action,
                ActionName.DISMISS,
            )

    def test_legacy_proposal_callbacks_remain_parseable(self) -> None:
        go = parse_action_callback("go:12345678:abcdef123456")
        refresh = parse_action_callback("refresh:12345678")
        discard = parse_action_callback("discard:12345678")
        self.assertEqual(go.action, ActionName.GO)
        self.assertTrue(go.legacy)
        self.assertEqual(refresh.action, ActionName.REFRESH)
        self.assertEqual(discard.action, ActionName.DISCARD)

    def test_invalid_or_malformed_callback_is_rejected(self) -> None:
        self.assertIsNone(parse_action_callback("cancel:unbound"))
        self.assertIsNone(parse_action_callback("a1:c:x:not-a-digest:123"))
        with self.assertRaises(ValueError):
            action_callback_data(
                ActionName.CANCEL,
                "unsafe action",
                "a" * 64,
                datetime.now(timezone.utc),
            )

    def test_command_menu_includes_assistant_operations(self) -> None:
        captured = {}

        def call(method, data=None):
            captured["method"] = method
            captured["data"] = data
            return True

        self.client.call = call
        self.client.set_commands()
        commands = {
            item["command"]
            for item in json.loads(captured["data"]["commands"])
        }
        self.assertTrue(
            {"orders", "transactions", "discard", "forget"}.issubset(commands)
        )

    def test_proposal_message_renders_explicit_evidence_label_first(self) -> None:
        delivery_date = date(2026, 8, 3)
        primary = MenuCandidate.create(
            delivery_date,
            "Sedari",
            "SD - Ikan Bandeng Crispy & Tumis Kangkung + Snack",
            36_000,
        )
        backup = MenuCandidate.create(
            delivery_date,
            "MyBites",
            "Nasi Ayam Betutu",
            36_000,
        )
        created = datetime(2026, 7, 25, 10, 0, tzinfo=timezone.utc)
        proposal = Proposal(
            "proposal-evidence",
            created,
            created + timedelta(hours=24),
            (
                DayRecommendation(
                    delivery_date,
                    primary.candidate_id,
                    backup.candidate_id,
                    "Sesuai riwayat pesanan.",
                ),
            ),
            (primary, backup),
            (),
            "codex",
            "12-week pattern from 5 verified selections: ayam 4/5.",
        )
        source = format_evidence_source(
            live=True,
            captured_at=created,
            subject="proposal menu inventory",
        )

        text, keyboard = proposal_message(proposal, source_label=source)

        self.assertTrue(text.startswith(source + "\n\n"))
        self.assertEqual(text.count(source), 1)
        self.assertIn("Recent ordering pattern", text)
        self.assertIn("5 verified selections", text)
        self.assertIn(primary.name.replace("&", "&amp;"), text)
        self.assertIn("inline_keyboard", keyboard)


if __name__ == "__main__":
    unittest.main()
