from datetime import date
import unittest

from kulina_automation.checkout import parse_cart, parse_payment, parse_payment_success
from kulina_automation.guardrails import GuardrailViolation
from kulina_automation.models import MenuCandidate


CART_TREE = """Attributes: Application, pid: 1, label: 'Kulina'
    Other, {{56.0, 37.5}, {109.1, 21.0}}, label: 'Catering Cart'
    Image, {{0.0, 76.0}, {375.0, 343.0}}, label: 'Delivery Schedule
Monday, 03 Aug 2026
Remaining Daily Budget
Rp36.000'
    Other, {{36.0, 138.0}, {303.0, 111.0}}, label: 'Spicy Chicken + Snack
Rp36.000
Includes delivery
1'
    StaticText, {{20.0, 549.0}, {167.5, 19.0}}, label: 'Total payment'
    StaticText, {{187.5, 549.0}, {167.5, 19.0}}, label: 'Rp36.000'
    StaticText, {{16.0, 608.0}, {343.0, 43.0}}, label: 'Select payment'
"""

PAYMENT_TREE = """Attributes: Application, pid: 1, label: 'Kulina'
    StaticText, {{20.0, 332.0}, {111.0, 24.0}}, label: 'Subtotal • 1 Item'
    StaticText, {{281.0, 332.0}, {74.0, 24.0}}, label: 'Rp36.000'
    StaticText, {{20.0, 389.0}, {107.0, 24.0}}, label: 'Corporate Cash'
    StaticText, {{277.0, 389.0}, {78.0, 24.0}}, label: '-Rp36.000'
    StaticText, {{20.0, 462.0}, {39.0, 24.0}}, label: 'Total'
    StaticText, {{323.0, 462.0}, {32.0, 24.0}}, label: 'Rp0'
    StaticText, {{44.0, 1112.0}, {142.0, 21.0}}, label: 'Batas anggaran harian'
    StaticText, {{185.0, 1112.0}, {62.0, 21.0}}, label: 'Rp36.000'
    Button, {{16.0, 603.0}, {343.0, 48.0}}, label: 'Bayar', Focused
"""

CART_TREE_ID = """Attributes: Application, pid: 1, label: 'Kulina'
    Other, {{56.0, 37.5}, {154.0, 21.0}}, label: 'Keranjang Katering'
    Image, {{0.0, 76.0}, {375.0, 343.0}}, label: 'Jadwal Pengiriman
Senin, 03 Agu 2026
Sisa Anggaran Harian
Rp36.000'
    Other, {{36.0, 138.0}, {303.0, 111.0}}, label: 'Ayam Balado + Snack
Rp36.000
Termasuk ongkos kirim
1'
    StaticText, {{20.0, 549.0}, {167.5, 19.0}}, label: 'Total pembayaran'
    StaticText, {{187.5, 549.0}, {167.5, 19.0}}, label: 'Rp36.000'
    StaticText, {{16.0, 608.0}, {343.0, 43.0}}, label: 'Pilih pembayaran'
"""

CURRENT_CART_TREE_ID = """Attributes: Application, pid: 1, label: 'Kulina'
    Other, {{56.0, 37.5}, {157.2, 21.0}}, label: 'Keranjang Catering'
    Image, {{0.0, 0.0}, {0.0, 0.0}}, label: 'Jadwal Pengantaran
Senin, 03 Agu 2026
Sisa anggaran harian
Rp36.000'
    Other, {{0.0, 0.0}, {0.0, 0.0}}, label: 'Ayam Serundeng + Snack
Rp36.000
Termasuk Ongkir
1'
    StaticText, {{20.0, 549.0}, {167.5, 19.0}}, label: 'Total pembayaran'
    StaticText, {{187.5, 549.0}, {167.5, 19.0}}, label: 'Rp36.000'
    StaticText, {{16.0, 608.0}, {343.0, 43.0}}, label: 'Pilih Pembayaran'
"""


class CheckoutParserTests(unittest.TestCase):
    def setUp(self) -> None:
        self.candidate = MenuCandidate.create(
            date(2026, 8, 3), "Sedari", "Spicy Chicken + Snack", 36_000
        )

    def test_cart_and_payment_fixture(self) -> None:
        lines, total = parse_cart(CART_TREE, (self.candidate,))
        self.assertEqual(lines, (self.candidate,))
        self.assertEqual(total, 36_000)
        snapshot = parse_payment(PAYMENT_TREE, lines, total, 36_000)
        self.assertEqual(snapshot.personal_amount_due, 0)
        self.assertEqual(snapshot.payment_method, "Corporate Cash")

    def test_disabled_pay_fails(self) -> None:
        lines, total = parse_cart(CART_TREE, (self.candidate,))
        with self.assertRaises(GuardrailViolation):
            parse_payment(PAYMENT_TREE.replace("Focused\n", "Focused, Disabled\n"), lines, total, 36_000)

    def test_indonesian_cart_fixture(self) -> None:
        candidate = MenuCandidate.create(
            date(2026, 8, 3), "Sedari", "Ayam Balado + Snack", 36_000
        )
        lines, total = parse_cart(CART_TREE_ID, (candidate,))
        self.assertEqual(lines, (candidate,))
        self.assertEqual(total, 36_000)

    def test_current_indonesian_cart_labels(self) -> None:
        candidate = MenuCandidate.create(
            date(2026, 8, 3), "Sedari", "Ayam Serundeng + Snack", 36_000
        )
        lines, total = parse_cart(CURRENT_CART_TREE_ID, (candidate,))
        self.assertEqual(lines, (candidate,))
        self.assertEqual(total, 36_000)

    def test_payment_success_order_id(self) -> None:
        tree = (
            "StaticText, {{0,0},{1,1}}, label: 'Payment Successful'\n"
            "StaticText, {{0,0},{1,1}}, label: 'Payment for order #IN-ABC123 received.'"
        )
        self.assertEqual(parse_payment_success(tree), "ABC123")

    def test_indonesian_payment_success_order_id(self) -> None:
        tree = (
            "StaticText, {{0,0},{1,1}}, label: 'Pembayaran Berhasil'\n"
            "StaticText, {{0,0},{1,1}}, label: 'Pembayaran untuk pesanan #IN-ID123 diterima.'"
        )
        self.assertEqual(parse_payment_success(tree), "ID123")


if __name__ == "__main__":
    unittest.main()
