from datetime import date, datetime, timedelta
import unittest
from zoneinfo import ZoneInfo

from kulina_automation.guardrails import (
    CheckoutSnapshot,
    GuardrailViolation,
    approved_candidate_ids,
    validate_checkout,
)
from kulina_automation.models import (
    DayRecommendation,
    MenuCandidate,
    Proposal,
)


class ModelAndGuardrailTests(unittest.TestCase):
    def setUp(self) -> None:
        self.day = date(2026, 8, 3)
        self.primary = MenuCandidate.create(
            self.day, "Sedari", "Spicy Chicken + Snack", 36_000
        )
        self.backup = MenuCandidate.create(
            self.day, "Sajiwa", "Ayam Rica + Snack", 35_000
        )

    def test_proposal_hash_changes_with_menu(self) -> None:
        now = datetime(2026, 7, 31, 10, tzinfo=ZoneInfo("Asia/Jakarta"))
        proposal = Proposal(
            "run1",
            now,
            now + timedelta(hours=24),
            (
                DayRecommendation(
                    self.day,
                    self.primary.candidate_id,
                    self.backup.candidate_id,
                    "Matches history",
                ),
            ),
            (self.primary, self.backup),
            (),
            "local",
        )
        restored = Proposal.from_dict(proposal.to_dict())
        self.assertEqual(proposal.approval_hash, restored.approval_hash)
        changed = Proposal(
            proposal.run_id,
            proposal.created_at,
            proposal.expires_at + timedelta(seconds=1),
            proposal.recommendations,
            proposal.candidates,
            proposal.skipped_dates,
            proposal.recommender,
        )
        self.assertNotEqual(proposal.approval_hash, changed.approval_hash)

    def test_checkout_passes_exact_approved_primary(self) -> None:
        approved = approved_candidate_ids([(self.primary, self.backup)])
        snapshot = CheckoutSnapshot(
            (self.primary,), "Corporate Cash", 0, 36_000
        )
        validate_checkout(snapshot, approved, 36_000)

    def test_checkout_rejects_personal_payment(self) -> None:
        approved = approved_candidate_ids([(self.primary, self.backup)])
        snapshot = CheckoutSnapshot((self.primary,), "GoPay", 36_000, 36_000)
        with self.assertRaises(GuardrailViolation):
            validate_checkout(snapshot, approved, 36_000)

    def test_checkout_rejects_unapproved_menu(self) -> None:
        other = MenuCandidate.create(self.day, "Other", "Beef Bento", 36_000)
        approved = approved_candidate_ids([(self.primary, self.backup)])
        snapshot = CheckoutSnapshot((other,), "Corporate Cash", 0, 36_000)
        with self.assertRaises(GuardrailViolation):
            validate_checkout(snapshot, approved, 36_000)


if __name__ == "__main__":
    unittest.main()

