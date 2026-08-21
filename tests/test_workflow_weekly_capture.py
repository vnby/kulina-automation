from contextlib import contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

from kulina_automation.config import Config
from kulina_automation.models import (
    ActiveOrder,
    DayRecommendation,
    MenuCandidate,
    Proposal,
)
from kulina_automation.recommender import RecommendationError
from kulina_automation.store import Store
from kulina_automation.workflow import Workflow


MONDAY = date(2026, 7, 27)
WEEKDAYS = [MONDAY + timedelta(days=offset) for offset in range(5)]


class FakeTelegram:
    def __init__(self) -> None:
        self.messages: list[dict[str, object]] = []

    def send_message(self, text, **kwargs):
        message_id = len(self.messages) + 1
        self.messages.append(
            {"message_id": message_id, "text": text, **kwargs}
        )
        return message_id


class WeeklyDriver:
    def __init__(
        self,
        active: list[ActiveOrder],
        *,
        failures: set[date] | None = None,
    ) -> None:
        self.active = active
        self.failures = failures or set()
        self.requested_dates: list[tuple[date, ...]] = []
        self.in_session = False
        self.history_reads = 0

    @contextmanager
    def read_session(self):
        self.in_session = True
        try:
            yield self
        finally:
            self.in_session = False

    def active_orders(self):
        return list(self.active)

    def transaction_history(self, _cutoff):
        self.history_reads += 1
        return [], True

    def collect_candidates(self, dates):
        requested = tuple(dates)
        self.requested_dates.append(requested)
        delivery_date = requested[0]
        if delivery_date in self.failures:
            raise RuntimeError("catalog unavailable")
        return {
            delivery_date: [
                MenuCandidate.create(
                    delivery_date,
                    "Dapur A",
                    f"Ayam Rica {delivery_date.day}",
                    36_000,
                ),
                MenuCandidate.create(
                    delivery_date,
                    "Dapur B",
                    f"Ikan Bakar {delivery_date.day}",
                    35_000,
                ),
            ]
        }


def active_orders(days: list[date]) -> list[ActiveOrder]:
    return [
        ActiveOrder(day, f"Menu Indonesia {day.day}", "Terjadwal")
        for day in days
    ]


def recommendation_for(
    candidates: dict[date, list[MenuCandidate]],
) -> tuple[list[DayRecommendation], str]:
    return (
        [
            DayRecommendation(
                delivery_date,
                choices[0].candidate_id,
                choices[1].candidate_id,
                "Test recommendation.",
            )
            for delivery_date, choices in candidates.items()
        ],
        "test",
    )


class WeeklyCaptureTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name) / "state.sqlite3")
        self.config = Config(
            codex_binary="/nonexistent/codex",
            live_ordering_enabled=False,
            live_cancellation_enabled=False,
            live_replacement_enabled=False,
        )
        self.telegram = FakeTelegram()

    def tearDown(self) -> None:
        self.store.close()
        self.temp.cleanup()

    def workflow(self, driver: WeeklyDriver) -> Workflow:
        workflow = Workflow.__new__(Workflow)
        workflow.config = self.config
        workflow.store = self.store
        workflow.telegram = self.telegram
        workflow.driver = driver
        workflow.zone = ZoneInfo("Asia/Jakarta")
        workflow._active_update_id = None
        workflow._active_reply_sequence = 0
        return workflow

    def test_all_ordered_still_captures_all_five_catalogs_and_labels_live(self):
        driver = WeeklyDriver(active_orders(WEEKDAYS))
        workflow = self.workflow(driver)

        with patch(
            "kulina_automation.workflow.next_workweek",
            return_value=WEEKDAYS,
        ):
            proposal = workflow.collect(send=True)

        self.assertIsNone(proposal)
        self.assertEqual(driver.history_reads, 1)
        self.assertEqual(
            driver.requested_dates,
            [(delivery_date,) for delivery_date in WEEKDAYS],
        )
        orders = self.store.latest_memory_snapshot(
            "orders",
            scope="active_schedule",
        )
        self.assertIsNotNone(orders)
        self.assertEqual(orders["source"], "weekly_scan")
        self.assertEqual(
            orders["provenance"]["requested_dates"],
            [delivery_date.isoformat() for delivery_date in WEEKDAYS],
        )
        for delivery_date in WEEKDAYS:
            snapshot = self.store.latest_memory_snapshot(
                "menu_offers",
                scope=delivery_date.isoformat(),
            )
            self.assertIsNotNone(snapshot)
            self.assertEqual(snapshot["source"], "weekly_scan")
        self.assertEqual(len(self.telegram.messages), 1)
        self.assertIn(
            "📱 LIVE — checked Kulina",
            str(self.telegram.messages[0]["text"]),
        )
        self.assertIn(
            "Data: Kulina Orders",
            str(self.telegram.messages[0]["text"]),
        )

    def test_proposal_only_uses_missing_dates_after_all_five_are_captured(self):
        driver = WeeklyDriver(active_orders(WEEKDAYS[:4]))
        workflow = self.workflow(driver)

        with (
            patch(
                "kulina_automation.workflow.next_workweek",
                return_value=WEEKDAYS,
            ),
            patch(
                "kulina_automation.workflow.recommend",
                side_effect=lambda _config, candidates, _history, _preferences: (
                    recommendation_for(candidates)
                ),
            ),
        ):
            proposal = workflow.collect(send=False)

        self.assertIsNotNone(proposal)
        self.assertEqual(
            {candidate.delivery_date for candidate in proposal.candidates},
            {WEEKDAYS[4]},
        )
        self.assertEqual(
            driver.requested_dates,
            [(delivery_date,) for delivery_date in WEEKDAYS],
        )
        for delivery_date in WEEKDAYS:
            self.assertIsNotNone(
                self.store.latest_memory_snapshot(
                    "menu_offers",
                    scope=delivery_date.isoformat(),
                )
            )

    def test_ordered_date_failure_keeps_older_memory_and_does_not_block(self):
        failed_date = WEEKDAYS[2]
        old_snapshot_id = self.store.put_snapshot(
            "menu_offers",
            {
                "items": [
                    MenuCandidate.create(
                        failed_date,
                        "Dapur Lama",
                        "Ayam Betutu",
                        35_000,
                    ).to_dict()
                ]
            },
            source="legacy_test",
            captured_at=datetime(2026, 7, 20, tzinfo=ZoneInfo("Asia/Jakarta")),
            scope=failed_date.isoformat(),
            complete=True,
            locale="id-ID",
        )
        driver = WeeklyDriver(
            active_orders(WEEKDAYS),
            failures={failed_date},
        )
        workflow = self.workflow(driver)

        with (
            patch(
                "kulina_automation.workflow.next_workweek",
                return_value=WEEKDAYS,
            ),
            self.assertLogs("kulina", level="WARNING"),
        ):
            proposal = workflow.collect(send=True)

        self.assertIsNone(proposal)
        remembered = self.store.latest_memory_snapshot(
            "menu_offers",
            scope=failed_date.isoformat(),
        )
        self.assertEqual(remembered["snapshot_id"], old_snapshot_id)
        self.assertIn(
            "older remembered catalogs were preserved",
            str(self.telegram.messages[0]["text"]),
        )

    def test_missing_date_failure_blocks_proposal_and_preserves_current(self):
        previous = self._proposal("previous_run", WEEKDAYS[0])
        self.store.put_proposal(previous)
        driver = WeeklyDriver(
            active_orders(WEEKDAYS[:4]),
            failures={WEEKDAYS[4]},
        )
        workflow = self.workflow(driver)

        with (
            patch(
                "kulina_automation.workflow.next_workweek",
                return_value=WEEKDAYS,
            ),
            self.assertLogs("kulina", level="WARNING"),
            self.assertRaises(RecommendationError),
        ):
            workflow.collect(send=True)

        current = self.store.current()
        self.assertIsNotNone(current)
        self.assertEqual(current["run_id"], previous.run_id)
        self.assertEqual(current["status"], "awaiting_approval")
        self.assertIsNone(
            self.store.latest_memory_snapshot(
                "menu_offers",
                scope=WEEKDAYS[4].isoformat(),
            )
        )
        for delivery_date in WEEKDAYS[:4]:
            self.assertIsNotNone(
                self.store.latest_memory_snapshot(
                    "menu_offers",
                    scope=delivery_date.isoformat(),
                )
            )

    def test_failed_new_proposal_persistence_does_not_supersede_current(self):
        previous = self._proposal("previous_run", WEEKDAYS[0])
        self.store.put_proposal(previous)
        workflow = self.workflow(WeeklyDriver([]))
        primary = MenuCandidate.create(
            WEEKDAYS[4], "Dapur A", "Ayam Rica", 36_000
        )
        backup = MenuCandidate.create(
            WEEKDAYS[4], "Dapur B", "Ikan Bakar", 35_000
        )

        with (
            patch(
                "kulina_automation.workflow.recommend",
                return_value=(
                    [
                        DayRecommendation(
                            WEEKDAYS[4],
                            primary.candidate_id,
                            backup.candidate_id,
                            "Test.",
                        )
                    ],
                    "test",
                ),
            ),
            patch.object(
                self.store,
                "put_proposal",
                side_effect=RuntimeError("database write failed"),
            ),
            self.assertRaises(RuntimeError),
        ):
            workflow._collect_for_dates(
                [WEEKDAYS[4]],
                [],
                candidates={WEEKDAYS[4]: [primary, backup]},
                send=True,
            )

        current = self.store.current()
        self.assertEqual(current["run_id"], previous.run_id)
        self.assertEqual(current["status"], "awaiting_approval")

    @staticmethod
    def _proposal(run_id: str, delivery_date: date) -> Proposal:
        primary = MenuCandidate.create(
            delivery_date,
            "Dapur Lama A",
            "Ayam Lama",
            36_000,
        )
        backup = MenuCandidate.create(
            delivery_date,
            "Dapur Lama B",
            "Ikan Lama",
            35_000,
        )
        created_at = datetime(
            2026,
            7,
            25,
            10,
            tzinfo=ZoneInfo("Asia/Jakarta"),
        )
        return Proposal(
            run_id=run_id,
            created_at=created_at,
            expires_at=created_at + timedelta(hours=24),
            recommendations=(
                DayRecommendation(
                    delivery_date,
                    primary.candidate_id,
                    backup.candidate_id,
                    "Previous.",
                ),
            ),
            candidates=(primary, backup),
            skipped_dates=(),
            recommender="test",
        )


if __name__ == "__main__":
    unittest.main()
