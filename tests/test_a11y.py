from datetime import date
import unittest

from kulina_automation.a11y import (
    find_visible,
    parse_active_orders,
    parse_detail_date,
    parse_elements,
    parse_menu_detail,
    parse_menu_candidates,
    parse_transactions,
)
from kulina_automation.models import MenuCandidate


MENU_TREE = """Attributes: Application, pid: 1, label: 'Kulina'
Element subtree:
    Other, {{0.0, 165.9}, {375.0, 342.7}}, label: 'All Menu
See all'
      StaticText, {{206.0, 399.9}, {98.0, 12.0}}, label: 'Sajiwa Rasa'
      StaticText, {{186.0, 417.9}, {118.0, 32.0}}, label: 'SR - Spicy Chicken + Snack'
      StaticText, {{186.0, 452.5}, {118.0, 16.0}}, label: 'Rp36.000'
      StaticText, {{0.0, 0.0}, {0.0, 0.0}}, label: 'Sedari'
      StaticText, {{0.0, 0.0}, {0.0, 0.0}}, label: 'SD - Crispy Chicken'
      StaticText, {{0.0, 0.0}, {0.0, 0.0}}, label: 'Rp35.000'
    Other, {{0.0, 508.5}, {375.0, 102.5}}, label: 'Complete Meals
See all'
"""

ORDERS_TREE = """Attributes: Application, pid: 1, label: 'Kulina'
    StaticText, {{28.0, 109.0}, {319.0, 19.0}}, label: 'July 2026'
    StaticText, {{26.3, 171.5}, {27.3, 14.0}}, label: 'MON'
    StaticText, {{30.9, 185.5}, {18.3, 19.0}}, label: '27'
    StaticText, {{76.0, 164.0}, {283.0, 63.0}}, label: '1x SD - Crispy Chicken + Snack
Lunch
• Scheduled'
    StaticText, {{29.0, 250.5}, {22.0, 14.0}}, label: 'TUE'
    StaticText, {{30.4, 264.5}, {19.2, 19.0}}, label: '28'
    StaticText, {{76.0, 243.0}, {283.0, 63.0}}, label: '1x Ayam Betutu
Lunch
• Scheduled'
"""

WEBVIEW_TREE = """Attributes: Application, pid: 1, label: 'Kulina'
    StaticText, {{20.0, 332.0}, {111.0, 24.0}}, label: 'Subtotal • 5 Item', value: Subtotal, Focused
    StaticText, {{20.0, 389.0}, {107.0, 24.0}}, label: 'Corporate Cash', value: Corporate Cash, Focused
"""

DETAIL_TREE_SHORT_MONTH = """Attributes: Application, pid: 1, label: 'Kulina'
    StaticText, {{52.0, 519.0}, {307.0, 16.0}}, label: 'Lunch • Monday, 27 Jul 2026'
"""

DETAIL_TREE_FULL_MONTH = """Attributes: Application, pid: 1, label: 'Kulina'
    StaticText, {{52.0, 519.0}, {307.0, 16.0}}, label: 'Lunch • Monday, 27 July 2026'
"""

MENU_TREE_ID = MENU_TREE.replace(
    "All Menu\nSee all", "Semua Menu\nLihat semua"
).replace(
    "Complete Meals\nSee all", "Koleksi Menu Lengkap\nLihat semua"
).replace(
    "SR - Spicy Chicken + Snack", "SR - Ayam Balado + Snack"
).replace(
    "SD - Crispy Chicken", "SD - Ayam Crispy"
)

CURRENT_MENU_TREE_ID = MENU_TREE.replace(
    "All Menu\nSee all", "Koleksi Menu Lengkap\nLihat semua"
).replace(
    "Complete Meals\nSee all", "New Menu\nLihat semua"
).replace(
    "      StaticText, {{0.0, 0.0}, {0.0, 0.0}}, label: 'Sedari'",
    "      StaticText, {{201.5, 262.4}, {6.0, 19.0}}, label: '1'\n"
    "      StaticText, {{0.0, 0.0}, {0.0, 0.0}}, label: 'Sedari'",
)

ORDERS_TREE_ID = """Attributes: Application, pid: 1, label: 'Kulina'
    StaticText, {{28.0, 109.0}, {319.0, 19.0}}, label: 'Juli 2026'
    StaticText, {{28.9, 171.5}, {22.3, 14.0}}, label: 'SEN'
    StaticText, {{30.9, 185.5}, {18.3, 19.0}}, label: '27'
    StaticText, {{76.0, 164.0}, {283.0, 63.0}}, label: '1x SD - Ayam Crispy + Snack
Lunch
• Terjadwal'
"""

DETAIL_TREE_ID = """Attributes: Application, pid: 1, label: 'Kulina'
    StaticText, {{52.0, 519.0}, {307.0, 16.0}}, label: 'Lunch • Senin, 27 Jul 2026'
"""

TRANSACTIONS_TREE = """Attributes: Application, pid: 1, label: 'Kulina'
    Image, {{0.0, 85.0}, {375.0, 224.0}}, label: 'Catering/Acara
#66F53C5329
25 Jul 2026 • 14:19
4 Item • 4 Hari
1 SD - Ayam Crispy & Tumis Buncis Putren + Snack, 1 SB - Ayam Goreng Cabai Hijau & Tahu Goreng, 1 Nasi Ayam Betutu, 1 SD - Ikan Bandeng Crispy & Tumis Kangkung + Snack
Lunas
Pesanan akan diantarkan sesuai dengan jadwal pengantaran
Rp 144.000'
    Image, {{0.0, 309.0}, {375.0, 224.0}}, label: 'Catering/Event
#IN-A6A43A2A22
July 25, 2026 • 2:19 PM
2 Items • 2 Days
1 Chicken, Sambal & Rice, 1 Beef Bowl
Paid
Orders will be delivered according to the delivery schedule
Rp 72.000'
"""

MENU_DETAIL_TREE_ID = """Attributes: Application, pid: 1, label: 'Kulina'
    StaticText, {{0.0, 0.0}, {375.0, 120.0}}, label: 'Scrim'
    Other, {{0.0, 120.0}, {375.0, 547.0}}, label: 'Pesan'
    StaticText, {{52.0, 519.0}, {307.0, 16.0}}, label: 'Lunch • Senin, 27 Jul 2026'
    StaticText, {{52.0, 539.0}, {307.0, 16.0}}, label: 'Estimasi pengantaran pukul 09:00 - 12:30'
    StaticText, {{16.0, 587.0}, {343.0, 8.0}}, label: 'SR - Ayam Balado & Sayur Asem + Snack'
    StaticText, {{0.0, 0.0}, {0.0, 0.0}}, label: 'Rp36.000'
    Other, {{0.0, 0.0}, {0.0, 0.0}}, label: 'Sajiwa Rasa
Preferred Brand
Menu lain'
    StaticText, {{0.0, 0.0}, {0.0, 0.0}}, label: 'Deskripsi
Ayam balado dengan sayur asem'
    StaticText, {{0.0, 0.0}, {0.0, 0.0}}, label: 'Komposisi'
    StaticText, {{0.0, 0.0}, {0.0, 0.0}}, label: 'Nasi, ayam, sayur asem, sambal'
    StaticText, {{0.0, 0.0}, {0.0, 0.0}}, label: '• Terjadwal'
"""


class A11yTests(unittest.TestCase):
    def test_parse_multiline_and_visibility(self) -> None:
        elements = parse_elements(MENU_TREE)
        all_menu = find_visible(elements, "All Menu\nSee all")
        self.assertIsNotNone(all_menu)
        self.assertEqual(all_menu.rect.width, 375)

    def test_parse_menu_triplets_including_offscreen(self) -> None:
        candidates = parse_menu_candidates(MENU_TREE, date(2026, 8, 3))
        self.assertEqual(len(candidates), 2)
        self.assertEqual(candidates[0].vendor, "Sajiwa Rasa")
        self.assertEqual(candidates[0].price, 36_000)
        self.assertEqual(candidates[1].name, "SD - Crispy Chicken")

    def test_parse_indonesian_menu_triplets(self) -> None:
        candidates = parse_menu_candidates(MENU_TREE_ID, date(2026, 8, 3))
        self.assertEqual(
            [candidate.name for candidate in candidates],
            ["SR - Ayam Balado + Snack", "SD - Ayam Crispy"],
        )

    def test_parse_current_complete_menu_collection(self) -> None:
        candidates = parse_menu_candidates(
            CURRENT_MENU_TREE_ID, date(2026, 8, 7)
        )
        self.assertEqual(len(candidates), 2)
        self.assertEqual(candidates[0].vendor, "Sajiwa Rasa")
        self.assertEqual(candidates[1].name, "SD - Crispy Chicken")

    def test_menu_catalog_rejects_a_partially_parsed_card(self) -> None:
        partial = MENU_TREE.replace(
            "      StaticText, {{0.0, 0.0}, {0.0, 0.0}}, label: 'Rp35.000'\n",
            "",
        )

        with self.assertRaisesRegex(ValueError, "incomplete"):
            parse_menu_candidates(partial, date(2026, 8, 3))

    def test_menu_catalog_rejects_an_orphan_price_row(self) -> None:
        malformed = MENU_TREE.replace(
            "      StaticText, {{0.0, 0.0}, {0.0, 0.0}}, label: 'SD - Crispy Chicken'\n",
            "",
        )

        with self.assertRaisesRegex(ValueError, "incomplete|malformed"):
            parse_menu_candidates(malformed, date(2026, 8, 3))

    def test_menu_catalog_requires_a_semantic_section_boundary(self) -> None:
        unbounded = MENU_TREE.replace(
            "    Other, {{0.0, 508.5}, {375.0, 102.5}}, label: 'Complete Meals\n"
            "See all'\n",
            "",
        )

        with self.assertRaisesRegex(ValueError, "boundary"):
            parse_menu_candidates(unbounded, date(2026, 8, 3))

    def test_parse_active_orders(self) -> None:
        orders = parse_active_orders(ORDERS_TREE)
        self.assertEqual([item.delivery_date.day for item in orders], [27, 28])
        self.assertEqual(orders[0].menu_name, "SD - Crispy Chicken + Snack")
        self.assertEqual(orders[1].status, "Scheduled")

    def test_parse_indonesian_active_orders(self) -> None:
        orders = parse_active_orders(ORDERS_TREE_ID)
        self.assertEqual(len(orders), 1)
        self.assertEqual(orders[0].delivery_date, date(2026, 7, 27))
        self.assertEqual(orders[0].menu_name, "SD - Ayam Crispy + Snack")
        self.assertEqual(orders[0].status, "Terjadwal")

    def test_active_orders_accepts_only_an_explicit_empty_state(self) -> None:
        explicit_empty = """Attributes: Application, pid: 1, label: 'Kulina'
    StaticText, {{16.0, 35.5}, {142.6, 25.0}}, label: 'Pesanan Harian'
    StaticText, {{28.0, 109.0}, {319.0, 19.0}}, label: 'Juli 2026'
    StaticText, {{28.0, 160.0}, {319.0, 19.0}}, label: 'Belum ada pesanan'
"""
        self.assertEqual(parse_active_orders(explicit_empty), [])

        header_only = explicit_empty.replace(
            "    StaticText, {{28.0, 160.0}, {319.0, 19.0}}, "
            "label: 'Belum ada pesanan'\n",
            "",
        )
        with self.assertRaisesRegex(ValueError, "explicit empty state"):
            parse_active_orders(header_only)

    def test_empty_state_never_overrides_a_screen_failure(self) -> None:
        failed = """Attributes: Application, pid: 1, label: 'Kulina'
    StaticText, {{16.0, 35.5}, {142.6, 25.0}}, label: 'Pesanan Harian'
    StaticText, {{28.0, 160.0}, {319.0, 19.0}}, label: 'Belum ada pesanan'
    StaticText, {{28.0, 190.0}, {319.0, 19.0}}, label: 'Gagal memuat. Coba lagi.'
"""

        with self.assertRaisesRegex(ValueError, "failure state"):
            parse_active_orders(failed)

    def test_active_orders_rejects_a_partially_parsed_card(self) -> None:
        partial = ORDERS_TREE + """    StaticText, {{29.0, 330.5}, {22.0, 14.0}}, label: 'WED'
    StaticText, {{30.4, 344.5}, {19.2, 19.0}}, label: '29'
    StaticText, {{76.0, 323.0}, {283.0, 63.0}}, label: '1x Menu Rusak
Lunch'
"""

        with self.assertRaisesRegex(ValueError, "malformed"):
            parse_active_orders(partial)

    def test_active_orders_rejects_a_date_without_a_card(self) -> None:
        partial = ORDERS_TREE + (
            "    StaticText, {{30.4, 344.5}, {19.2, 19.0}}, label: '29'\n"
        )

        with self.assertRaisesRegex(ValueError, "incomplete"):
            parse_active_orders(partial)

    def test_webview_attributes_do_not_merge_elements(self) -> None:
        elements = parse_elements(WEBVIEW_TREE)
        self.assertEqual(
            [element.label for element in elements],
            ["Subtotal • 5 Item", "Corporate Cash"],
        )

    def test_parse_detail_date_accepts_short_and_full_months(self) -> None:
        expected = date(2026, 7, 27)
        self.assertEqual(parse_detail_date(DETAIL_TREE_SHORT_MONTH), expected)
        self.assertEqual(parse_detail_date(DETAIL_TREE_FULL_MONTH), expected)
        self.assertEqual(parse_detail_date(DETAIL_TREE_ID), expected)

    def test_parse_indonesian_and_english_transaction_cards(self) -> None:
        transactions = parse_transactions(TRANSACTIONS_TREE)

        self.assertEqual(
            [item.transaction_id for item in transactions],
            ["IN-66F53C5329", "IN-A6A43A2A22"],
        )
        self.assertEqual(transactions[0].created_at.hour, 14)
        self.assertEqual(
            transactions[0].created_at.tzinfo.key,
            "Asia/Jakarta",
        )
        self.assertEqual(transactions[0].item_count, 4)
        self.assertEqual(transactions[0].day_count, 4)
        self.assertEqual(transactions[0].status, "Lunas")
        self.assertEqual(transactions[0].total, 144_000)
        self.assertEqual(transactions[1].created_at.hour, 14)
        self.assertEqual(
            transactions[1].item_names,
            ("Chicken, Sambal & Rice", "Beef Bowl"),
        )
        self.assertEqual(transactions[1].status, "Paid")

    def test_transactions_accepts_only_an_explicit_empty_state(self) -> None:
        explicit_empty = """Attributes: Application, pid: 1, label: 'Kulina'
    StaticText, {{16.0, 35.5}, {85.4, 25.0}}, label: 'Transaksi'
    StaticText, {{16.0, 100.0}, {300.0, 25.0}}, label: 'Belum ada transaksi'
"""
        self.assertEqual(parse_transactions(explicit_empty), [])

        header_only = explicit_empty.replace(
            "    StaticText, {{16.0, 100.0}, {300.0, 25.0}}, "
            "label: 'Belum ada transaksi'\n",
            "",
        )
        with self.assertRaisesRegex(ValueError, "explicit empty state"):
            parse_transactions(header_only)

    def test_transactions_rejects_item_count_mismatch(self) -> None:
        partial = TRANSACTIONS_TREE.replace(
            "4 Item • 4 Hari",
            "5 Item • 4 Hari",
            1,
        )

        with self.assertRaisesRegex(ValueError, "item count"):
            parse_transactions(partial)

    def test_transactions_rejects_a_malformed_card_among_valid_cards(self) -> None:
        partial = TRANSACTIONS_TREE + """    Image, {{0.0, 533.0}, {375.0, 224.0}}, label: 'Catering/Acara
#BROKEN
25 Jul 2026 • 15:19
1 Item • 1 Hari
1 Ayam Panggang
Lunas
Pesanan akan diantarkan sesuai dengan jadwal pengantaran'
"""

        with self.assertRaisesRegex(ValueError, "missing or ambiguous total"):
            parse_transactions(partial)

    def test_parse_menu_detail_in_indonesian(self) -> None:
        candidate = MenuCandidate.create(
            date(2026, 7, 27),
            "Sajiwa Rasa",
            "SR - Ayam Balado & Sayur Asem + Snack",
            36_000,
        )

        detail = parse_menu_detail(MENU_DETAIL_TREE_ID, candidate)

        self.assertEqual(detail.delivery_date, date(2026, 7, 27))
        self.assertEqual(detail.name, candidate.name)
        self.assertEqual(detail.vendor, "Sajiwa Rasa")
        self.assertEqual(detail.price, 36_000)
        self.assertEqual(
            detail.description, "Ayam balado dengan sayur asem"
        )
        self.assertEqual(
            detail.composition, "Nasi, ayam, sayur asem, sambal"
        )
        self.assertEqual(detail.status, "Terjadwal")
        self.assertEqual(detail.delivery_window, "09:00 - 12:30")


if __name__ == "__main__":
    unittest.main()
