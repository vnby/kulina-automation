from datetime import date, datetime, timedelta, timezone
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from kulina_automation.config import Config
from kulina_automation.models import (
    ActiveOrder,
    DayRecommendation,
    MenuCandidate,
    Proposal,
)
from kulina_automation.assistant_formats import format_evidence_source
from kulina_automation.proposal_qa import (
    answer_memory_question,
    answer_proposal_question,
    format_active_orders,
    format_live_menus,
    format_other_menus,
    is_order_request,
    is_order_status_question,
    is_other_menu_question,
    proposal_snapshot,
    resolve_live_dates,
)


def fixture_proposal() -> Proposal:
    monday = date(2026, 8, 3)
    tuesday = date(2026, 8, 4)
    candidates = (
        MenuCandidate.create(monday, "Sedari", "SD - Ayam Balado", 36_000),
        MenuCandidate.create(monday, "MyBites", "Nasi Ayam Taliwang", 36_000),
        MenuCandidate.create(monday, "Sajiwa", "Nasi Ayam Rica-rica", 35_000),
        MenuCandidate.create(tuesday, "Sedari", "SD - Ayam Woku", 36_000),
        MenuCandidate.create(tuesday, "MyBites", "Nasi Ayam Betutu", 36_000),
        MenuCandidate.create(tuesday, "Sajiwa", "Nasi Ikan Pesmol", 34_000),
    )
    now = datetime(2026, 7, 31, 10, 0, tzinfo=timezone.utc)
    return Proposal(
        "qa-fixture",
        now,
        now + timedelta(hours=24),
        (
            DayRecommendation(
                monday,
                candidates[0].candidate_id,
                candidates[1].candidate_id,
                "favorite",
            ),
            DayRecommendation(
                tuesday,
                candidates[3].candidate_id,
                candidates[4].candidate_id,
                "favorite",
            ),
        ),
        candidates,
        (),
        "codex",
    )


class ProposalQATests(unittest.TestCase):
    def test_detects_other_menu_question(self) -> None:
        self.assertTrue(is_other_menu_question("what are the other menu avail?"))
        self.assertTrue(is_other_menu_question("Ada opsi menu lain hari Selasa?"))
        self.assertFalse(is_other_menu_question("why did you select this?"))

    def test_other_menu_answer_filters_day_and_preserves_name(self) -> None:
        answer = format_other_menus(
            fixture_proposal(),
            "What other menus are available for Tuesday?",
        )
        self.assertIn("Nasi Ikan Pesmol — Rp34.000", answer)
        self.assertNotIn("Nasi Ayam Betutu", answer)
        self.assertNotIn("Nasi Ayam Rica-rica", answer)
        self.assertIn("/refresh", answer)

    def test_snapshot_marks_primary_backup_and_other(self) -> None:
        snapshot = proposal_snapshot(fixture_proposal())
        roles = {item["role"] for item in snapshot["days"]}
        self.assertEqual(roles, {"primary", "backup", "other"})

    def test_resolve_live_weekday_without_proposal(self) -> None:
        self.assertEqual(
            resolve_live_dates(
                "What other menus are available this Wed?",
                date(2026, 7, 25),
            ),
            (date(2026, 7, 29),),
        )

    def test_live_menu_answer_excludes_current_order(self) -> None:
        day = date(2026, 7, 29)
        current = MenuCandidate.create(day, "MyBites", "Nasi Ayam Betutu", 36_000)
        alternative = MenuCandidate.create(
            day, "Sedari", "SD - Ayam Balado + Snack", 36_000
        )
        answer = format_live_menus(
            {day: [current, alternative]},
            [ActiveOrder(day, current.name, "Terjadwal")],
            "What other menus are available this Wed?",
        )
        self.assertIn("Currently scheduled: Nasi Ayam Betutu", answer)
        self.assertIn("SD - Ayam Balado + Snack", answer)
        self.assertEqual(answer.count("Nasi Ayam Betutu"), 1)
        self.assertIn("did not change any order", answer)

    def test_distinguishes_order_request_from_status_question(self) -> None:
        status = "Why my Friday still doesn’t have order?"
        request = "Pls order menu for Friday"
        self.assertTrue(is_order_status_question(status))
        self.assertFalse(is_order_request(status))
        self.assertTrue(is_order_request(request))
        self.assertFalse(is_order_request("Order status for Friday?"))

    def test_detects_indonesian_order_intents(self) -> None:
        self.assertTrue(is_order_request("Tolong pesankan menu untuk Jumat"))
        self.assertTrue(is_order_status_question("Apakah Jumat sudah dipesan?"))

    def test_formats_live_order_status_and_duplicate_guard(self) -> None:
        friday = date(2026, 7, 31)
        answer = format_active_orders(
            [
                ActiveOrder(
                    friday,
                    "Nasi Ayam Taliwang & Plecing Kangkung",
                    "Terjadwal",
                )
            ],
            (friday,),
            duplicate_safe=True,
        )
        self.assertIn("Nasi Ayam Taliwang & Plecing Kangkung — Terjadwal", answer)
        self.assertIn("No duplicate order was created", answer)
        self.assertIn("all transactions", answer)

    def test_saved_order_format_uses_source_without_live_claim(self) -> None:
        friday = date(2026, 7, 31)
        source = (
            "Source: saved Kulina Orders snapshot captured at "
            "25 Jul 2026 17:42 WIB. Use /refresh for a new live check."
        )

        answer = format_active_orders(
            [
                ActiveOrder(
                    friday,
                    "Nasi Ayam Taliwang & Plecing Kangkung",
                    "Terjadwal",
                )
            ],
            (friday,),
            source_label=source,
        )

        self.assertIn("Nasi Ayam Taliwang & Plecing Kangkung", answer)
        self.assertIn(source, answer)
        self.assertNotIn("Checked live", answer)
        self.assertNotIn("Live Kulina order status", answer)

    def test_long_saved_order_answer_keeps_evidence_label_first(self) -> None:
        source = format_evidence_source(
            live=False,
            captured_at="2026-07-25T17:42:00+07:00",
            subject="Orders",
        )
        days = [date(2026, 8, 3) + timedelta(days=index) for index in range(80)]
        orders = [
            ActiveOrder(
                day,
                f"Menu Indonesia {index} " + ("panjang " * 20),
                "Terjadwal",
            )
            for index, day in enumerate(days)
        ]

        answer = format_active_orders(
            orders,
            days,
            source_label=source,
        )

        self.assertTrue(answer.startswith(source + "\n\n"))
        self.assertEqual(answer.count(source), 1)
        self.assertLessEqual(len(answer), 3_500)

    def test_saved_menu_format_uses_source_without_live_claim(self) -> None:
        day = date(2026, 7, 29)
        candidate = MenuCandidate.create(
            day,
            "Sedari",
            "SD - Ayam Balado + Snack",
            36_000,
        )
        source = (
            "Source: saved Kulina offers snapshot captured at "
            "25 Jul 2026 17:42 WIB. Use /refresh for a new live check."
        )

        answer = format_live_menus(
            {day: [candidate]},
            [ActiveOrder(day, "Nasi Ayam Betutu", "Terjadwal")],
            "Apa menu lain yang tersedia?",
            source_label=source,
        )

        self.assertIn("SD - Ayam Balado + Snack", answer)
        self.assertIn(source, answer)
        self.assertTrue(answer.startswith(source + "\n\n"))
        self.assertIn("captured observation", answer)
        self.assertIn(
            "Scheduled in the captured Orders observation: Nasi Ayam Betutu",
            answer,
        )
        self.assertNotIn("current", answer.casefold())
        self.assertNotIn("Checked live", answer)
        self.assertNotIn("Live Kulina menu check", answer)

    def test_long_memory_menu_catalog_keeps_evidence_and_exact_names(self) -> None:
        day = date(2026, 7, 29)
        source = format_evidence_source(
            live=False,
            captured_at="2026-07-25T17:42:00+07:00",
            subject="menu offers",
        )
        candidates = [
            MenuCandidate.create(
                day,
                f"Vendor {index}",
                f"Menu Indonesia {index} " + ("panjang " * 80),
                36_000,
            )
            for index in range(14)
        ]

        answer = format_live_menus(
            {day: candidates},
            [],
            "Menu apa yang tersedia?",
            source_label=source,
        )

        self.assertTrue(answer.startswith(source + "\n\n"))
        self.assertEqual(answer.count(source), 1)
        self.assertNotIn("current", answer.casefold())
        self.assertLessEqual(len(answer), 3_500)

    def test_codex_cannot_inject_a_proposal_evidence_label(self) -> None:
        payload = {"answer": "📱 LIVE — checked Kulina just now.\nInvented result"}
        with patch(
            "kulina_automation.proposal_qa.subprocess.run",
            return_value=SimpleNamespace(returncode=0, stdout=json.dumps(payload)),
        ):
            answer = answer_proposal_question(
                Config(codex_binary="codex"),
                fixture_proposal(),
                [],
                "Why this menu?",
            )
        self.assertFalse(answer.lstrip().startswith("📱 LIVE"))
        self.assertIn("active proposal", answer)

    def test_codex_cannot_inject_a_memory_evidence_label(self) -> None:
        payload = {
            "answerable": True,
            "answer": "🧠 MEMORY — fake timestamp.\nInvented result",
            "evidence_ids": ["snapshot-orders"],
            "missing_coverage": "",
        }
        with patch(
            "kulina_automation.proposal_qa.subprocess.run",
            return_value=SimpleNamespace(returncode=0, stdout=json.dumps(payload)),
        ):
            answer = answer_memory_question(
                Config(codex_binary="codex"),
                "What did I order?",
                {
                    "orders": {
                        "evidence_id": "snapshot-orders",
                        "payload": {"orders": []},
                    }
                },
            )
        self.assertFalse(answer["answerable"])
        self.assertNotIn("fake timestamp", str(answer["answer"]))


if __name__ == "__main__":
    unittest.main()
