from datetime import date, datetime, timezone
import unittest

from kulina_automation.assistant_formats import (
    active_orders_from_payload,
    active_orders_payload,
    format_evidence_source,
    format_menu_detail,
    format_transactions,
    menu_candidates_from_payload,
    menu_candidates_payload,
    menu_detail_from_payload,
    menu_detail_payload,
    transaction_payload,
    transactions_from_payload,
)
from kulina_automation.models import (
    ActiveOrder,
    MenuCandidate,
    MenuDetail,
    Transaction,
)


class AssistantFormatTests(unittest.TestCase):
    def test_evidence_source_is_deterministic_for_live_and_memory(self) -> None:
        captured = datetime(2026, 7, 25, 10, 42, tzinfo=timezone.utc)

        live = format_evidence_source(
            live=True,
            captured_at=captured,
            subject="Kulina Orders",
        )
        memory = format_evidence_source(
            live=False,
            captured_at=captured.isoformat(),
            subject="Kulina Orders",
        )

        self.assertEqual(
            live,
            "📱 LIVE — checked Kulina 25 Jul 2026, 17:42 WIB. "
            "Data: Kulina Orders.",
        )
        self.assertEqual(
            memory,
            "🧠 MEMORY — captured 25 Jul 2026, 17:42 WIB; "
            "Kulina may have changed. Data: Kulina Orders.",
        )

    def test_active_order_payload_round_trip_preserves_indonesian_name(self) -> None:
        expected = ActiveOrder(
            date(2026, 7, 31),
            "Nasi Ayam Taliwang & Plecing Kangkung",
            "Terjadwal",
        )

        restored = active_orders_from_payload(active_orders_payload([expected]))

        self.assertEqual(restored, [expected])

    def test_transaction_payload_round_trip_and_rolling_history_wording(self) -> None:
        transaction = Transaction(
            "IN-66F53C5329",
            datetime(2026, 7, 25, 14, 19, tzinfo=timezone.utc),
            ("Nasi Ayam Betutu",),
            1,
            1,
            "Lunas",
            "Pesanan akan diantarkan sesuai dengan jadwal pengantaran",
            36_000,
        )
        payload = {"items": [transaction_payload(transaction)]}
        restored = transactions_from_payload(payload)

        answer = format_transactions(
            restored,
            dates=(date(2026, 7, 25),),
            source_label=format_evidence_source(
                live=False,
                captured_at="2026-07-25T14:20:00+07:00",
                subject="Kulina rolling 12-week transactions",
            ),
        )

        self.assertEqual(restored, [transaction])
        self.assertIn("Captured Kulina transaction history", answer)
        self.assertIn("configured 12-week history window", answer)
        self.assertIn("purchase dates, not food delivery dates", answer)
        self.assertNotIn("Recent live Kulina transactions", answer)
        self.assertIn("Nasi Ayam Betutu", answer)

    def test_long_transaction_answer_keeps_full_evidence_label(self) -> None:
        source = format_evidence_source(
            live=False,
            captured_at="2026-07-25T17:42:00+07:00",
            subject="Kulina recent-visible transactions",
        )
        transactions = [
            Transaction(
                f"IN-{index:010d}",
                datetime(2026, 7, 25, 14, 19, tzinfo=timezone.utc),
                (f"Menu Indonesia {index} " + ("x" * 900),),
                1,
                1,
                "Lunas",
                "",
                36_000,
            )
            for index in range(8)
        ]

        answer = format_transactions(transactions, source_label=source)

        self.assertTrue(answer.startswith(source + "\n\n"))
        self.assertEqual(answer.count(source), 1)
        self.assertLessEqual(len(answer), 3_500)

    def test_candidate_payload_round_trip_groups_exact_dates_and_names(self) -> None:
        monday = MenuCandidate.create(
            date(2026, 8, 3),
            "Sajiwa Rasa",
            "SR - Ayam Balado & Sayur Asem + Snack",
            36_000,
        )
        tuesday = MenuCandidate.create(
            date(2026, 8, 4),
            "Sedari",
            "SD - Ikan Bandeng Crispy & Tumis Kangkung + Snack",
            36_000,
        )

        restored = menu_candidates_from_payload(
            menu_candidates_payload([monday, tuesday])
        )

        self.assertEqual(restored[monday.delivery_date], [monday])
        self.assertEqual(restored[tuesday.delivery_date], [tuesday])

    def test_menu_detail_payload_round_trip_uses_memory_safe_source(self) -> None:
        detail = MenuDetail(
            date(2026, 8, 3),
            "SR - Ayam Balado & Sayur Asem + Snack",
            "Sajiwa Rasa",
            36_000,
            "Ayam balado dengan sayur asem",
            "Nasi, ayam, sayur asem, sambal",
            "Tersedia",
            "09:00 - 12:30",
        )
        restored = menu_detail_from_payload(menu_detail_payload(detail))

        answer = format_menu_detail(
            restored,
            source_label=format_evidence_source(
                live=False,
                captured_at="2026-07-25T17:42:00+07:00",
                subject="Kulina menu detail",
            ),
        )

        self.assertEqual(restored, detail)
        self.assertIn(detail.name, answer)
        self.assertIn("🧠 MEMORY — captured", answer)
        self.assertIn("Data: Kulina menu detail", answer)
        self.assertNotIn("live Kulina description", answer)

    def test_long_menu_detail_keeps_evidence_and_exact_indonesian_name(self) -> None:
        name = "SD - Ikan Bandeng Crispy & Tumis Kangkung + Snack"
        source = format_evidence_source(
            live=True,
            captured_at="2026-07-25T20:30:00+07:00",
            subject="Kulina menu detail",
        )
        detail = MenuDetail(
            date(2026, 8, 3),
            name,
            "Sedari",
            36_000,
            "Deskripsi " + ("panjang " * 1_000),
            "Nasi, ikan bandeng, tumis kangkung",
            "Tersedia",
            "09:00 - 12:30",
        )

        answer = format_menu_detail(detail, source_label=source)

        self.assertTrue(answer.startswith(source + "\n\n"))
        self.assertEqual(answer.count(source), 1)
        self.assertIn(name, answer)
        self.assertLessEqual(len(answer), 3_500)


if __name__ == "__main__":
    unittest.main()
