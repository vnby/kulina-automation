from datetime import date, datetime, timedelta
from pathlib import Path
import tempfile
import unittest
from zoneinfo import ZoneInfo

from kulina_automation.models import DayRecommendation, MenuCandidate, Proposal
from kulina_automation.store import Store
from kulina_automation.workflow import next_workweek


class StoreAndScheduleTests(unittest.TestCase):
    def test_next_workweek(self) -> None:
        self.assertEqual(next_workweek(date(2026, 7, 31))[0], date(2026, 8, 3))
        self.assertEqual(next_workweek(date(2026, 8, 1))[0], date(2026, 8, 3))
        self.assertEqual(next_workweek(date(2026, 8, 3))[0], date(2026, 8, 10))

    def test_store_round_trip_and_status(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary) / "state.sqlite3")
            day = date(2026, 8, 3)
            first = MenuCandidate.create(day, "A", "Spicy Chicken", 36_000)
            second = MenuCandidate.create(day, "B", "Ayam Rica", 36_000)
            now = datetime(2026, 7, 31, 10, tzinfo=ZoneInfo("Asia/Jakarta"))
            proposal = Proposal(
                "abc",
                now,
                now + timedelta(hours=24),
                (
                    DayRecommendation(
                        day,
                        first.candidate_id,
                        second.candidate_id,
                        "reason",
                    ),
                ),
                (first, second),
                (),
                "codex",
            )
            store.put_proposal(proposal)
            self.assertEqual(store.current()["run_id"], "abc")
            self.assertEqual(store.proposal("abc").approval_hash, proposal.approval_hash)
            store.update_run("abc", "discarded")
            self.assertIsNone(store.current())
            store.close()


if __name__ == "__main__":
    unittest.main()

