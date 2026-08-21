from datetime import date, datetime
import unittest
from unittest.mock import patch

from kulina_automation.a11y import parse_elements
from kulina_automation.portal import KulinaDriver, ScreenMismatch


class CarouselPortal:
    def __init__(self, target_label: str = "MON\n27") -> None:
        self.page = 0
        self.target_label = target_label
        self.swipes: list[tuple[float, float, float, float]] = []
        self.taps = []

    def state(self):
        label = self.target_label if self.page < 0 else "SAT\n1"
        tree = (
            "Attributes: Application, pid: 1, label: 'Kulina'\n"
            f"    StaticText, {{{{20.0, 76.0}}, {{55.0, 62.0}}}}, label: '{label}'\n"
        )
        return tree, parse_elements(tree)

    def swipe(self, x1, y1, x2, y2):
        self.swipes.append((x1, y1, x2, y2))
        self.page += 1 if x1 > x2 else -1

    def tap(self, rect):
        self.taps.append(rect)


class PagedTransactionPortal:
    def __init__(self, pages: list[str]) -> None:
        self.pages = pages
        self.page = 0
        self.swipes = 0

    def state(self):
        tree = self.pages[min(self.page, len(self.pages) - 1)]
        return tree, parse_elements(tree)

    def swipe(self, _x1, _y1, _x2, _y2):
        self.swipes += 1
        self.page = min(self.page + 1, len(self.pages) - 1)


class LaunchConfig:
    kulina_bundle_id = "id.kulina.app"
    restore_previous_app_after_reads = True


class OtherAppPortal:
    def __init__(self, bundle_id: str = "com.apple.springboard") -> None:
        self.bundle_id = bundle_id
        self.launches: list[str] = []

    def health(self):
        return {
            "status": "ready",
            "sessionId": "test-session",
            "currentBundleIdentifier": self.bundle_id,
        }

    def launch(self, bundle_identifier):
        self.launches.append(bundle_identifier)
        self.bundle_id = bundle_identifier

    def state(self):
        tree = (
            "Attributes: Application, pid: 1, label: 'Kulina'\n"
            "    StaticText, {{20.0,76.0},{55.0,62.0}}, label: 'Harian'\n"
        )
        return tree, parse_elements(tree)


class StateReportedBundlePortal(OtherAppPortal):
    """Matches current ios-portal: bundle identity is reported by /state."""

    def health(self):
        return {"status": "ready", "sessionId": "test-session"}

    def state(self):
        tree, elements = super().state()
        self.last_bundle_identifier = self.bundle_id
        return tree, elements


def menu_tree(name: str, *, loading: bool = False) -> str:
    progress = (
        "    ProgressIndicator, {{180.0, 180.0}, {20.0, 20.0}}, "
        "label: 'Memuat'\n"
        if loading
        else ""
    )
    return (
        "Attributes: Application, pid: 1, label: 'Kulina'\n"
        + progress
        + "    Other, {{0.0, 165.9}, {375.0, 342.7}}, "
        "label: 'Semua Menu\nLihat semua'\n"
        "    StaticText, {{20.0, 390.0}, {100.0, 16.0}}, label: 'Vendor'\n"
        f"    StaticText, {{{{20.0, 410.0}}, {{220.0, 30.0}}}}, label: '{name}'\n"
        "    StaticText, {{20.0, 450.0}, {100.0, 16.0}}, label: 'Rp36.000'\n"
        "    Other, {{0.0, 508.5}, {375.0, 102.5}}, "
        "label: 'Koleksi Menu Lengkap\nLihat semua'\n"
    )


ORDERS_READY_TREE = """Attributes: Application, pid: 1, label: 'Kulina'
    StaticText, {{16.0, 35.5}, {142.6, 25.0}}, label: 'Pesanan Harian'
    StaticText, {{28.0, 109.0}, {319.0, 19.0}}, label: 'Juli 2026'
    StaticText, {{28.9, 171.5}, {22.3, 14.0}}, label: 'SEN'
    StaticText, {{30.9, 185.5}, {18.3, 19.0}}, label: '27'
    StaticText, {{76.0, 164.0}, {283.0, 63.0}}, label: '1x Nasi Ayam Betutu
Lunch
• Terjadwal'
"""

TRANSACTION_READY_TREE = """Attributes: Application, pid: 1, label: 'Kulina'
    StaticText, {{16.0, 35.5}, {85.4, 25.0}}, label: 'Transaksi'
    Image, {{0.0, 85.0}, {375.0, 224.0}}, label: 'Catering/Acara
#66F53C5329
25 Jul 2026 • 14:19
1 Item • 1 Hari
1 Nasi Ayam Betutu
Lunas
Pesanan akan diantarkan sesuai dengan jadwal pengantaran
Rp 36.000'
"""

ORDERS_EMPTY_TREE = """Attributes: Application, pid: 1, label: 'Kulina'
    StaticText, {{16.0, 35.5}, {142.6, 25.0}}, label: 'Pesanan Harian'
    StaticText, {{28.0, 109.0}, {319.0, 19.0}}, label: 'Juli 2026'
    StaticText, {{28.0, 160.0}, {319.0, 19.0}}, label: 'Belum ada pesanan'
"""

TRANSACTION_EMPTY_TREE = """Attributes: Application, pid: 1, label: 'Kulina'
    StaticText, {{16.0, 35.5}, {85.4, 25.0}}, label: 'Transaksi'
    StaticText, {{16.0, 100.0}, {300.0, 25.0}}, label: 'Belum ada transaksi'
"""


class SequencedPortal:
    def __init__(self, trees: list[str]) -> None:
        self.trees = list(trees)
        self.index = 0

    def state(self):
        tree = self.trees[min(self.index, len(self.trees) - 1)]
        self.index += 1
        return tree, parse_elements(tree)


class FreshnessDriver(KulinaDriver):
    def __init__(self, portal, config) -> None:
        super().__init__(portal, config)
        self.probed: list[str] = []

    def _probe_catalog_delivery_date(self, candidates, elements=None):
        name = candidates[0].name
        self.probed.append(name)
        if name == "Stale Menu":
            return date(2026, 7, 26)
        return date(2026, 7, 27)


class UnavailableDateDriver(FreshnessDriver):
    def __init__(self, portal, config) -> None:
        super().__init__(portal, config)
        self.reselections = 0

    def _ensure_date_visible(self, target):
        self.reselections += 1
        self._selected_catalog_date = target

    def _probe_catalog_delivery_date(self, candidates, elements=None):
        return date(2026, 7, 26)


class PortalNavigationTests(unittest.TestCase):
    def test_date_carousel_searches_backward_before_forward(self) -> None:
        portal = CarouselPortal()
        driver = KulinaDriver(portal, object())

        driver._ensure_date_visible(date(2026, 7, 27))

        self.assertEqual(portal.swipes, [(55, 105, 330, 105)])
        self.assertEqual(len(portal.taps), 1)
        self.assertEqual(driver._selected_catalog_date, date(2026, 7, 27))

    def test_date_carousel_accepts_indonesian_weekday(self) -> None:
        portal = CarouselPortal("SEN\n27")
        driver = KulinaDriver(portal, object())

        driver._ensure_date_visible(date(2026, 7, 27))

        self.assertEqual(portal.swipes, [(55, 105, 330, 105)])
        self.assertEqual(len(portal.taps), 1)

    def test_candidate_read_waits_through_loading_and_rejects_stale_date(self) -> None:
        target = date(2026, 7, 27)
        portal = SequencedPortal(
            [
                menu_tree("Stale Menu", loading=True),
                menu_tree("Stale Menu"),
                menu_tree("Fresh Menu"),
                menu_tree("Fresh Menu"),
            ]
        )
        driver = FreshnessDriver(portal, object())
        driver._selected_catalog_date = target

        with patch("kulina_automation.portal.time.sleep"):
            candidates = driver._wait_for_candidates(target)

        self.assertEqual([candidate.name for candidate in candidates], ["Fresh Menu"])
        self.assertEqual(driver.probed, ["Fresh Menu"])

    def test_candidate_read_requires_an_explicit_date_selection(self) -> None:
        driver = FreshnessDriver(
            SequencedPortal([menu_tree("Fresh Menu")]),
            object(),
        )

        with self.assertRaisesRegex(ScreenMismatch, "was not selected"):
            driver._wait_for_candidates(date(2026, 7, 27))

    def test_candidate_read_skips_a_persistently_disabled_date(self) -> None:
        target = date(2026, 7, 27)
        driver = UnavailableDateDriver(
            SequencedPortal([menu_tree("Stale Menu")]),
            object(),
        )
        driver._selected_catalog_date = target

        with patch("kulina_automation.portal.time.sleep"):
            candidates = driver._wait_for_candidates(target)

        self.assertEqual(candidates, [])
        self.assertEqual(driver.reselections, 4)

    def test_active_orders_waits_for_correct_stable_screen(self) -> None:
        loading = ORDERS_READY_TREE.replace(
            "Attributes: Application, pid: 1, label: 'Kulina'\n",
            "Attributes: Application, pid: 1, label: 'Kulina'\n"
            "    ProgressIndicator, {{180.0, 180.0}, {20.0, 20.0}}, "
            "label: 'Loading'\n",
        )
        portal = SequencedPortal(
            [
                TRANSACTION_READY_TREE,
                loading,
                ORDERS_READY_TREE,
                ORDERS_READY_TREE,
            ]
        )
        driver = KulinaDriver(portal, object())
        driver.open_tab = lambda _name: None

        with patch("kulina_automation.portal.time.sleep"):
            orders = driver.active_orders()

        self.assertEqual(len(orders), 1)
        self.assertEqual(orders[0].menu_name, "Nasi Ayam Betutu")

    def test_active_orders_accepts_a_stable_explicit_empty_state(self) -> None:
        driver = KulinaDriver(
            SequencedPortal([ORDERS_EMPTY_TREE, ORDERS_EMPTY_TREE]),
            object(),
        )
        driver.open_tab = lambda _name: None

        with patch("kulina_automation.portal.time.sleep"):
            orders = driver.active_orders()

        self.assertEqual(orders, [])

    def test_active_orders_never_stabilizes_on_a_header_only_screen(self) -> None:
        header_only = ORDERS_EMPTY_TREE.replace(
            "    StaticText, {{28.0, 160.0}, {319.0, 19.0}}, "
            "label: 'Belum ada pesanan'\n",
            "",
        )
        driver = KulinaDriver(SequencedPortal([header_only]), object())
        driver.open_tab = lambda _name: None

        with patch("kulina_automation.portal.time.sleep"):
            with self.assertRaisesRegex(
                ScreenMismatch, "explicit empty state"
            ):
                driver.active_orders()

    def test_active_orders_never_stabilizes_on_a_partial_card(self) -> None:
        partial = ORDERS_READY_TREE + """    StaticText, {{29.0, 250.5}, {22.0, 14.0}}, label: 'SEL'
    StaticText, {{30.4, 264.5}, {19.2, 19.0}}, label: '28'
    StaticText, {{76.0, 243.0}, {283.0, 63.0}}, label: '1x Menu Rusak
Lunch'
"""
        driver = KulinaDriver(SequencedPortal([partial]), object())
        driver.open_tab = lambda _name: None

        with patch("kulina_automation.portal.time.sleep"):
            with self.assertRaisesRegex(ScreenMismatch, "malformed"):
                driver.active_orders()

    def test_transactions_waits_for_correct_stable_screen(self) -> None:
        loading = TRANSACTION_READY_TREE.replace(
            "Attributes: Application, pid: 1, label: 'Kulina'\n",
            "Attributes: Application, pid: 1, label: 'Kulina'\n"
            "    ProgressIndicator, {{180.0, 180.0}, {20.0, 20.0}}, "
            "label: 'Memuat'\n",
        )
        portal = SequencedPortal(
            [
                ORDERS_READY_TREE,
                loading,
                TRANSACTION_READY_TREE,
                TRANSACTION_READY_TREE,
            ]
        )
        config = type("Config", (), {"timezone": "Asia/Jakarta"})()
        driver = KulinaDriver(portal, config)
        driver.open_tab = lambda _name: None

        with patch("kulina_automation.portal.time.sleep"):
            transactions = driver.transactions()

        self.assertEqual(len(transactions), 1)
        self.assertEqual(transactions[0].transaction_id, "IN-66F53C5329")

    def test_transactions_accepts_a_stable_explicit_empty_state(self) -> None:
        config = type("Config", (), {"timezone": "Asia/Jakarta"})()
        driver = KulinaDriver(
            SequencedPortal([TRANSACTION_EMPTY_TREE, TRANSACTION_EMPTY_TREE]),
            config,
        )
        driver.open_tab = lambda _name: None

        with patch("kulina_automation.portal.time.sleep"):
            transactions = driver.transactions()

        self.assertEqual(transactions, [])

    def test_transactions_never_stabilizes_on_a_partial_card(self) -> None:
        partial = TRANSACTION_READY_TREE.replace(
            "Rp 36.000",
            "Total unavailable",
        )
        config = type("Config", (), {"timezone": "Asia/Jakarta"})()
        driver = KulinaDriver(SequencedPortal([partial]), config)
        driver.open_tab = lambda _name: None

        with patch("kulina_automation.portal.time.sleep"):
            with self.assertRaisesRegex(
                ScreenMismatch, "missing or ambiguous total"
            ):
                driver.transactions()

    def test_transaction_history_scrolls_deduplicates_and_stops_at_cutoff(self) -> None:
        first = TRANSACTION_READY_TREE
        older = (
            TRANSACTION_READY_TREE.replace("#66F53C5329", "#OLDER123")
            .replace("25 Jul 2026", "01 Apr 2026")
            .replace("Nasi Ayam Betutu", "Ikan Bakar")
        )
        portal = PagedTransactionPortal([first, older])
        config = type("Config", (), {"timezone": "Asia/Jakarta"})()
        driver = KulinaDriver(portal, config)
        driver.open_tab = lambda _name: None
        cutoff = datetime.fromisoformat("2026-05-03T00:00:00+07:00")

        with patch("kulina_automation.portal.time.sleep"):
            transactions, complete = driver.transaction_history(cutoff)

        self.assertTrue(complete)
        self.assertEqual(
            [item.transaction_id for item in transactions],
            ["IN-66F53C5329"],
        )
        self.assertEqual(portal.swipes, 1)

    def test_candidate_snapshot_rejects_a_partial_catalog_card(self) -> None:
        partial = menu_tree("Menu Rusak").replace(
            "    StaticText, {{20.0, 450.0}, {100.0, 16.0}}, "
            "label: 'Rp36.000'\n",
            "",
        )
        target = date(2026, 7, 27)
        driver = FreshnessDriver(SequencedPortal([partial]), object())
        driver._selected_catalog_date = target

        with patch("kulina_automation.portal.time.sleep"):
            with self.assertRaisesRegex(
                ScreenMismatch, "incomplete vendor/name/price"
            ):
                driver._read_candidate_snapshot(target)

    def test_launch_brings_kulina_forward_from_home_screen(self) -> None:
        portal = OtherAppPortal()
        driver = KulinaDriver(portal, LaunchConfig())

        driver.launch()

        self.assertEqual(portal.launches, ["id.kulina.app"])
        self.assertEqual(
            portal.health()["currentBundleIdentifier"],
            "id.kulina.app",
        )

    def test_launch_uses_bundle_reported_by_state_when_health_omits_it(self) -> None:
        portal = StateReportedBundlePortal()
        driver = KulinaDriver(portal, LaunchConfig())

        driver.launch()

        self.assertEqual(portal.launches, ["id.kulina.app"])

    def test_read_session_restores_the_previous_foreground_app(self) -> None:
        portal = OtherAppPortal("com.apple.Preferences")
        driver = KulinaDriver(portal, LaunchConfig())

        with driver.read_session():
            self.assertEqual(portal.bundle_id, "id.kulina.app")

        self.assertEqual(
            portal.launches,
            ["id.kulina.app", "com.apple.Preferences"],
        )
        self.assertEqual(portal.bundle_id, "com.apple.Preferences")

    def test_read_session_does_not_override_a_new_user_app_switch(self) -> None:
        portal = OtherAppPortal("com.apple.Preferences")
        driver = KulinaDriver(portal, LaunchConfig())

        with driver.read_session():
            portal.bundle_id = "com.apple.mobilesafari"

        self.assertEqual(portal.launches, ["id.kulina.app"])
        self.assertEqual(portal.bundle_id, "com.apple.mobilesafari")

    def test_read_session_restores_after_a_read_failure(self) -> None:
        portal = OtherAppPortal("com.apple.Preferences")
        driver = KulinaDriver(portal, LaunchConfig())

        with self.assertRaisesRegex(RuntimeError, "read failed"):
            with driver.read_session():
                raise RuntimeError("read failed")

        self.assertEqual(portal.bundle_id, "com.apple.Preferences")

    def test_mutation_session_leaves_kulina_visible(self) -> None:
        portal = OtherAppPortal("com.apple.Preferences")
        driver = KulinaDriver(portal, LaunchConfig())

        with driver.mutation_session():
            self.assertEqual(portal.bundle_id, "id.kulina.app")

        self.assertEqual(portal.launches, ["id.kulina.app"])
        self.assertEqual(portal.bundle_id, "id.kulina.app")


if __name__ == "__main__":
    unittest.main()
