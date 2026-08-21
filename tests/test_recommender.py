from datetime import date
import unittest

from kulina_automation.models import MenuCandidate
from kulina_automation.recommender import (
    RecommendationError,
    _validate_codex_output,
    derive_preference_profile,
    format_history_summary,
    format_preference_summary,
    local_recommend,
)


class RecommenderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.day = date(2026, 8, 3)
        self.chicken = MenuCandidate.create(
            self.day, "Sedari", "Spicy Chicken + Snack", 36_000
        )
        self.fish = MenuCandidate.create(
            self.day, "Sedari", "Grilled Fish", 36_000
        )

    def test_local_prefers_matching_features(self) -> None:
        result = local_recommend({self.day: [self.fish, self.chicken]}, [])
        self.assertEqual(result[0].primary_candidate_id, self.chicken.candidate_id)
        self.assertEqual(result[0].backup_candidate_id, self.fish.candidate_id)

    def test_codex_validation_rejects_cross_date(self) -> None:
        other_day = date(2026, 8, 4)
        other = MenuCandidate.create(other_day, "Vendor", "Ayam", 36_000)
        output = {
            "days": [
                {
                    "date": self.day.isoformat(),
                    "primary_candidate_id": self.chicken.candidate_id,
                    "backup_candidate_id": other.candidate_id,
                    "reason": "bad",
                },
                {
                    "date": other_day.isoformat(),
                    "primary_candidate_id": other.candidate_id,
                    "backup_candidate_id": self.fish.candidate_id,
                    "reason": "bad",
                },
            ]
        }
        with self.assertRaises(RecommendationError):
            _validate_codex_output(
                output,
                {self.day: [self.chicken, self.fish], other_day: [other]},
            )

    def test_profile_derives_bilingual_traits_without_seed_data(self) -> None:
        history = [
            {"menu_name": "Ayam Balado + Snack", "vendor": "Sedari"},
            {"menu_name": "Spicy Chicken + Snack", "vendor": "Sedari"},
            {"menu_name": "Ikan Bakar", "vendor": ""},
        ]

        profile = derive_preference_profile(history)

        self.assertEqual(profile["sample_size"], 3)
        self.assertEqual(profile["features"]["ayam"], 2)
        self.assertEqual(profile["features"]["pedas"], 2)
        self.assertEqual(profile["vendors"]["sedari"], 2)
        self.assertIn("3 verified selections", format_history_summary(history))
        answer = format_preference_summary(history)
        self.assertIn("Ayam/chicken: 2/3", answer)
        self.assertIn("Spicy-flavored: 2/3", answer)
        self.assertIn("what you selected", answer)


if __name__ == "__main__":
    unittest.main()
