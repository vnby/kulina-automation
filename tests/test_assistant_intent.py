from datetime import date
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from kulina_automation.assistant_intent import (
    IntentEnvelope,
    IntentName,
    ReadMode,
    ReadModeBasis,
    classify_intent,
    extract_dates,
)
from kulina_automation.config import Config


TODAY = date(2026, 7, 25)


class AssistantIntentTests(unittest.TestCase):
    def setUp(self) -> None:
        self.config = Config(codex_binary="/definitely/not/codex")

    def classify(
        self,
        text: str,
        context: tuple[object, ...] = (),
    ) -> IntentEnvelope:
        return classify_intent(self.config, text, TODAY, context)

    def test_extracts_english_indonesian_and_explicit_dates(self) -> None:
        dates, raw_date, raw_day = extract_dates(
            "Besok atau Jumat, 3 Agustus 2026", TODAY
        )
        self.assertEqual(
            dates,
            (
                date(2026, 7, 26),
                date(2026, 7, 31),
                date(2026, 8, 3),
            ),
        )
        self.assertEqual(raw_date, "3 agustus 2026")
        self.assertEqual(raw_day, "besok")

    def test_invalid_date_is_ignored_without_crashing(self) -> None:
        dates, _raw_date, _raw_day = extract_dates(
            "31/02/2026 and 2026-99-99", TODAY
        )
        self.assertEqual(dates, ())

    def test_extracts_enumerated_dates_with_shared_month_and_year(self) -> None:
        dates, raw_date, _raw_day = extract_dates(
            "3, 4, 5, 6, and 7 August 2026", TODAY
        )
        self.assertEqual(
            dates,
            tuple(date(2026, 8, day) for day in range(3, 8)),
        )
        self.assertEqual(raw_date, "3, 4, 5, 6, and 7 august 2026")

    def test_last_weekday_resolves_backward_not_upcoming(self) -> None:
        dates, _raw_date, raw_day = extract_dates(
            "What did I order last Friday?", TODAY
        )
        self.assertEqual(dates, (date(2026, 7, 24),))
        self.assertEqual(raw_day, "last friday")

    def test_indonesian_week_phrase_is_not_misread_as_sunday_or_yesterday(self) -> None:
        dates, _raw_date, _raw_day = extract_dates("Minggu kemarin", TODAY)
        self.assertEqual(dates, ())

    def test_order_status_and_create_are_distinct(self) -> None:
        status = self.classify("Why my Friday still doesn’t have order?")
        create = self.classify("Pls order menu for Friday")
        self.assertEqual(status.intent, IntentName.ORDER_STATUS)
        self.assertEqual(create.intent, IntentName.CREATE_ORDER)
        self.assertEqual(create.dates, (date(2026, 7, 31),))
        self.assertIsNone(create.menu_name)
        self.assertFalse(create.needs_clarification)

    def test_create_without_date_requires_clarification(self) -> None:
        result = self.classify("Tolong pesankan makan siang")
        self.assertEqual(result.intent, IntentName.CREATE_ORDER)
        self.assertTrue(result.needs_clarification)
        self.assertIn("delivery date", result.clarification or "")

    def test_create_order_proposal_accepts_enumerated_dates(self) -> None:
        result = self.classify(
            "Create a new order proposal for 3, 4, 5, 6, and 7 August 2026."
        )
        self.assertEqual(result.intent, IntentName.CREATE_ORDER)
        self.assertEqual(
            result.dates,
            tuple(date(2026, 8, day) for day in range(3, 8)),
        )
        self.assertFalse(result.needs_clarification)

    def test_explicit_cart_order_followup_inherits_recommended_dates(self) -> None:
        context = (
            {
                "role": "assistant",
                "metadata": {
                    "intent": "recommendation",
                    "dates": [
                        f"2026-08-0{day}"
                        for day in range(3, 8)
                    ],
                },
            },
        )
        result = self.classify(
            "pls make the order. The cart already filled in",
            context,
        )
        self.assertEqual(result.intent, IntentName.CREATE_ORDER)
        self.assertEqual(
            result.dates,
            tuple(date(2026, 8, day) for day in range(3, 8)),
        )
        self.assertFalse(result.needs_clarification)

    def test_bare_cancel_keeps_legacy_proposal_semantics(self) -> None:
        result = self.classify("/cancel")
        self.assertEqual(result.intent, IntentName.PROPOSAL_DISCARD)
        self.assertFalse(result.needs_clarification)

    def test_cancel_with_date_targets_existing_food(self) -> None:
        result = self.classify("/cancel Friday")
        self.assertEqual(result.intent, IntentName.CANCEL_ORDER)
        self.assertEqual(result.dates, (date(2026, 7, 31),))
        self.assertFalse(result.needs_clarification)

    def test_common_mutation_typos_still_use_safety_routing(self) -> None:
        cases = {
            "pls oder menu for Friday": IntentName.CREATE_ORDER,
            "canel order Friday": IntentName.CANCEL_ORDER,
            "replce Friday with Nasi Ayam Betutu": IntentName.REPLACE_ORDER,
            "tolong pesn menu Jumat": IntentName.CREATE_ORDER,
            "gnti order Jumat": IntentName.REPLACE_ORDER,
        }
        for message, expected in cases.items():
            with self.subTest(message=message):
                result = self.classify(message)
                self.assertEqual(result.intent, expected)

    def test_negated_mutation_does_not_create_pending_action_intent(self) -> None:
        for message in (
            "Don't cancel Friday",
            "Jangan order Jumat",
            "Tidak usah ganti order Jumat",
        ):
            with self.subTest(message=message):
                result = self.classify(message)
                self.assertEqual(result.intent, IntentName.GENERAL)
                self.assertFalse(result.is_mutation)

    def test_ambiguous_cancel_requires_clarification(self) -> None:
        result = self.classify("Please cancel it")
        self.assertEqual(result.intent, IntentName.CANCEL_ORDER)
        self.assertTrue(result.needs_clarification)
        self.assertIn("discard", result.clarification or "")

    def test_replace_extracts_exact_menu_and_date(self) -> None:
        result = self.classify(
            "Ganti order Jumat dengan Nasi Ayam Betutu"
        )
        self.assertEqual(result.intent, IntentName.REPLACE_ORDER)
        self.assertEqual(result.menu_name, "Nasi Ayam Betutu")
        self.assertEqual(result.dates, (date(2026, 7, 31),))

    def test_cancel_can_use_exact_menu_text_as_target(self) -> None:
        result = self.classify("Cancel unpaid Aceh")
        self.assertEqual(result.intent, IntentName.CANCEL_ORDER)
        self.assertEqual(result.menu_name, "Aceh")
        self.assertFalse(result.needs_clarification)

    def test_transaction_status_extracts_order_id(self) -> None:
        result = self.classify("Status transaksi #IN-66F53C5329 apa?")
        self.assertEqual(result.intent, IntentName.TRANSACTION_STATUS)
        self.assertEqual(result.order_id, "IN-66F53C5329")

    def test_transaction_history_without_specific_status(self) -> None:
        result = self.classify("Show my recent transaction history")
        self.assertEqual(result.intent, IntentName.TRANSACTION_HISTORY)

    def test_availability_typo_and_date(self) -> None:
        result = self.classify("What other menu avlbl Wed?")
        self.assertEqual(result.intent, IntentName.MENU_AVAILABILITY)
        self.assertEqual(result.dates, (date(2026, 7, 29),))
        self.assertIsNone(result.menu_name)

    def test_menu_question_with_date_implies_availability(self) -> None:
        result = self.classify("What menus are there Friday?")
        self.assertEqual(result.intent, IntentName.MENU_AVAILABILITY)
        self.assertEqual(result.dates, (date(2026, 7, 31),))

    def test_memory_is_the_default_read_mode(self) -> None:
        classified = IntentEnvelope(
            intent=IntentName.MENU_AVAILABILITY,
            dates=(date(2026, 7, 31),),
            confidence=0.95,
            source="codex",
            read_mode=ReadMode.MEMORY,
        )
        with patch(
            "kulina_automation.assistant_intent._codex_classify",
            return_value=classified,
        ) as codex:
            result = self.classify("What menus are available Friday?")
        self.assertEqual(result.read_mode, ReadMode.MEMORY)
        self.assertEqual(result.to_dict()["read_mode"], "memory")
        self.assertEqual(result.source, "codex")
        codex.assert_called_once()

    def test_live_and_memory_prefixes_are_deterministic(self) -> None:
        model_memory = IntentEnvelope(
            intent=IntentName.MENU_AVAILABILITY,
            dates=(date(2026, 7, 31),),
            confidence=0.95,
            source="codex",
            read_mode=ReadMode.MEMORY,
        )
        model_live = IntentEnvelope(
            intent=IntentName.MENU_AVAILABILITY,
            dates=(date(2026, 7, 31),),
            confidence=0.95,
            source="codex",
            read_mode=ReadMode.LIVE,
            read_mode_evidence="live",
        )
        with patch(
            "kulina_automation.assistant_intent._codex_classify",
            side_effect=(model_memory, model_memory, model_live),
        ) as codex:
            live = self.classify("/live what menus are available Friday?")
            addressed = self.classify(
                "/live@vinbiy_bot what menus are available Friday?"
            )
            memory = self.classify("/memory check live menus Friday")

        self.assertEqual(live.intent, IntentName.MENU_AVAILABILITY)
        self.assertEqual(live.read_mode, ReadMode.LIVE)
        self.assertEqual(addressed.read_mode, ReadMode.LIVE)
        self.assertEqual(memory.intent, IntentName.MENU_AVAILABILITY)
        self.assertEqual(memory.read_mode, ReadMode.MEMORY)
        self.assertEqual(live.raw_text, "/live what menus are available Friday?")
        self.assertEqual(live.read_mode_evidence, "/live")
        self.assertEqual(memory.read_mode_evidence, "/memory")
        self.assertEqual(codex.call_count, 3)

    def test_empty_read_mode_prefix_routes_to_help(self) -> None:
        live = self.classify("/live")
        memory = self.classify("/memory")
        self.assertEqual(live.intent, IntentName.HELP)
        self.assertEqual(live.read_mode, ReadMode.LIVE)
        self.assertEqual(memory.intent, IntentName.HELP)
        self.assertEqual(memory.read_mode, ReadMode.MEMORY)

    def test_strong_english_and_indonesian_cues_force_live(self) -> None:
        messages = (
            "Check live menus Friday",
            "Verify the current Kulina order status Friday",
            "What menus are available right now for Friday?",
            "Don't use memory; what menus are available Friday?",
            "Cek langsung di Kulina menu Jumat",
            "Lihat di aplikasi Kulina menu Jumat",
            "Cek menu Jumat sekarang",
            "Jangan pakai memori; menu apa yang tersedia Jumat?",
        )
        for message in messages:
            with self.subTest(message=message):
                classified = IntentEnvelope(
                    intent=IntentName.MENU_AVAILABILITY,
                    confidence=0.95,
                    source="codex",
                    read_mode=ReadMode.LIVE,
                    read_mode_evidence=message,
                )
                with patch(
                    "kulina_automation.assistant_intent._codex_classify",
                    return_value=classified,
                ) as codex:
                    result = self.classify(message)
                self.assertEqual(result.read_mode, ReadMode.LIVE)
                self.assertEqual(result.source, "codex")
                codex.assert_called_once()

    def test_negated_live_check_stays_in_memory_mode(self) -> None:
        messages = (
            "Don't check live menus Friday",
            "Do not verify in Kulina; use the saved Friday menu",
            "Jangan cek langsung di Kulina, pakai memory untuk menu Jumat",
            "Tidak usah buka Kulina untuk menu Jumat",
        )
        for message in messages:
            with self.subTest(message=message):
                classified = IntentEnvelope(
                    intent=IntentName.MENU_AVAILABILITY,
                    confidence=0.95,
                    source="codex",
                    read_mode=ReadMode.MEMORY,
                )
                with patch(
                    "kulina_automation.assistant_intent._codex_classify",
                    return_value=classified,
                ):
                    result = self.classify(message)
                self.assertEqual(result.read_mode, ReadMode.MEMORY)

    def test_reported_live_fetch_phrase_routes_through_codex_to_live(self) -> None:
        message = "Pls do live fetch to ensure ur memory isnt outdated"
        payload = {
            "intent": "order_status",
            "read_mode": "live",
            "read_mode_basis": "explicit_live_request",
            "read_mode_evidence": "live fetch",
            "dates": [],
            "menu_name": None,
            "order_id": None,
            "confidence": 0.94,
            "needs_clarification": False,
            "clarification": None,
        }
        with patch(
            "kulina_automation.assistant_intent.subprocess.run",
            return_value=SimpleNamespace(returncode=0, stdout=json.dumps(payload)),
        ) as codex:
            result = self.classify(message)
        self.assertEqual(result.intent, IntentName.ORDER_STATUS)
        self.assertEqual(result.read_mode, ReadMode.LIVE)
        self.assertEqual(result.read_mode_evidence, "live fetch")
        self.assertEqual(result.source, "codex")
        codex.assert_called_once()

    def test_codex_failure_is_fail_closed_to_memory(self) -> None:
        with patch(
            "kulina_automation.assistant_intent.subprocess.run",
            return_value=SimpleNamespace(returncode=1, stdout=""),
        ):
            result = self.classify(
                "Pls do live fetch for the menus on Friday"
            )
        self.assertEqual(result.intent, IntentName.MENU_AVAILABILITY)
        self.assertEqual(result.read_mode, ReadMode.MEMORY)
        self.assertEqual(result.source, "deterministic")

    def test_read_only_next_week_resolves_to_monday_through_friday(self) -> None:
        expected = tuple(date(2026, 7, day) for day in range(27, 32))
        cases = (
            ("What menus are available next week?", IntentName.MENU_AVAILABILITY),
            ("Menu apa yang tersedia minggu depan?", IntentName.MENU_AVAILABILITY),
            ("Show my orders next week", IntentName.ORDER_STATUS),
            ("Recommend menus for next week", IntentName.RECOMMENDATION),
        )
        for message, expected_intent in cases:
            with self.subTest(message=message):
                result = self.classify(message)
                self.assertEqual(result.intent, expected_intent)
                self.assertEqual(result.dates, expected)
                self.assertFalse(result.needs_clarification)

    def test_live_next_week_combines_range_with_source_mode(self) -> None:
        result = self.classify("/live what menus are available next week?")
        self.assertEqual(result.read_mode, ReadMode.LIVE)
        self.assertEqual(
            result.dates,
            tuple(date(2026, 7, day) for day in range(27, 32)),
        )

    def test_codex_cannot_expand_next_week_into_the_weekend(self) -> None:
        classified = IntentEnvelope(
            intent=IntentName.ORDER_STATUS,
            dates=tuple(date(2026, 7, day) for day in range(27, 32))
            + (date(2026, 8, 1), date(2026, 8, 2)),
            confidence=0.95,
            source="codex",
            read_mode=ReadMode.MEMORY,
        )
        with patch(
            "kulina_automation.assistant_intent._codex_classify",
            return_value=classified,
        ):
            result = self.classify("Have I ordered Kulina for next week?")
        self.assertEqual(
            result.dates,
            tuple(date(2026, 7, day) for day in range(27, 32)),
        )

    def test_next_week_is_never_expanded_for_mutations(self) -> None:
        cases = (
            ("Please order menus next week", IntentName.CREATE_ORDER),
            ("/live cancel my orders next week", IntentName.CANCEL_ORDER),
            ("Replace my orders minggu depan", IntentName.REPLACE_ORDER),
        )
        for message, expected_intent in cases:
            with self.subTest(message=message):
                result = self.classify(message)
                self.assertEqual(result.intent, expected_intent)
                self.assertEqual(result.dates, ())
                self.assertTrue(result.needs_clarification)
                self.assertIn("one exact", result.clarification or "")

    def test_menu_detail_extracts_question_subject(self) -> None:
        result = self.classify("Is Nasi Ayam Betutu spicy?")
        self.assertEqual(result.intent, IntentName.MENU_DETAIL)
        self.assertEqual(result.menu_name, "Nasi Ayam Betutu")
        self.assertFalse(result.needs_clarification)

    def test_price_and_indonesian_composition_are_menu_details(self) -> None:
        price = self.classify("How much is Nasi Ayam Betutu?")
        composition = self.classify("Bahan dari Nasi Ayam Betutu apa?")
        self.assertEqual(price.intent, IntentName.MENU_DETAIL)
        self.assertEqual(price.menu_name, "Nasi Ayam Betutu")
        self.assertEqual(composition.intent, IntentName.MENU_DETAIL)
        self.assertEqual(composition.menu_name, "Nasi Ayam Betutu")

    def test_minggu_depan_is_not_assumed_to_mean_sunday(self) -> None:
        result = self.classify("Tolong order menu minggu depan")
        self.assertEqual(result.intent, IntentName.CREATE_ORDER)
        self.assertEqual(result.dates, ())
        self.assertTrue(result.needs_clarification)

    def test_recommendation_and_explanation_are_distinct(self) -> None:
        recommendation = self.classify("Recommend menu for Tuesday")
        explanation = self.classify("Why did you select this?")
        self.assertEqual(recommendation.intent, IntentName.RECOMMENDATION)
        self.assertEqual(
            explanation.intent,
            IntentName.RECOMMENDATION_EXPLANATION,
        )

    def test_follow_up_inherits_read_intent_context(self) -> None:
        prior = self.classify("What menus are available Tuesday?")
        follow_up = self.classify("How about Friday?", (prior,))
        self.assertEqual(follow_up.intent, IntentName.MENU_AVAILABILITY)
        self.assertEqual(follow_up.dates, (date(2026, 7, 31),))

    def test_store_shaped_context_metadata_is_understood(self) -> None:
        context = (
            {
                "role": "assistant",
                "content": "Tuesday menus",
                "metadata": {
                    "intent": "menu_availability",
                    "dates": ["2026-07-28"],
                    "menu_name": "Nasi Ayam Betutu",
                },
            },
        )
        result = self.classify("How about Friday?", context)
        self.assertEqual(result.intent, IntentName.MENU_AVAILABILITY)
        self.assertEqual(result.dates, (date(2026, 7, 31),))

    def test_preference_update(self) -> None:
        result = self.classify("Aku tidak suka ikan, remember that")
        self.assertEqual(result.intent, IntentName.PREFERENCE_UPDATE)

    def test_preference_questions_are_read_only_summaries(self) -> None:
        cases = (
            "What’s my food preference?",
            "What do I usually order?",
            "Apa preferensi makanan saya?",
            "Biasanya aku pesan apa?",
        )
        for message in cases:
            with self.subTest(message=message):
                result = self.classify(message)
            self.assertEqual(result.intent, IntentName.PREFERENCE_SUMMARY)
            self.assertFalse(result.is_mutation)
            self.assertFalse(result.needs_clarification)

    def test_wrong_model_preference_update_cannot_override_summary_question(self) -> None:
        wrong_model_result = IntentEnvelope(
            intent=IntentName.PREFERENCE_UPDATE,
            confidence=0.99,
            needs_clarification=True,
            clarification="Please restate the action.",
            source="codex",
            read_mode=ReadMode.MEMORY,
            read_mode_basis=ReadModeBasis.DEFAULT_MEMORY,
        )

        with patch(
            "kulina_automation.assistant_intent._codex_classify",
            return_value=wrong_model_result,
        ):
            result = self.classify("What’s my food preference?")

        self.assertEqual(result.intent, IntentName.PREFERENCE_SUMMARY)
        self.assertFalse(result.is_mutation)
        self.assertFalse(result.needs_clarification)
        self.assertEqual(result.source, "deterministic_semantic_guard")

    def test_commands_are_deterministic(self) -> None:
        expected = {
            "/orders": IntentName.ORDER_STATUS,
            "/transactions": IntentName.TRANSACTION_HISTORY,
            "/discard": IntentName.PROPOSAL_DISCARD,
            "/forget": IntentName.PREFERENCE_UPDATE,
            "/help": IntentName.HELP,
        }
        for command, intent in expected.items():
            with self.subTest(command=command):
                self.assertEqual(self.classify(command).intent, intent)

    def test_codex_read_classification_is_schema_grounded(self) -> None:
        payload = {
            "intent": "menu_detail",
            "read_mode": "memory",
            "read_mode_basis": "default_memory",
            "read_mode_evidence": None,
            "dates": ["2026-07-31"],
            "menu_name": "Nasi Ayam Taliwang & Plecing Kangkung",
            "order_id": None,
            "confidence": 0.82,
            "needs_clarification": False,
            "clarification": None,
        }
        with patch(
            "kulina_automation.assistant_intent.subprocess.run",
            return_value=SimpleNamespace(returncode=0, stdout=json.dumps(payload)),
        ):
            result = self.classify(
                "Tell me more about that dish",
                (
                    IntentEnvelope(
                        intent=IntentName.MENU_AVAILABILITY,
                        dates=(date(2026, 7, 31),),
                        menu_name="Nasi Ayam Taliwang & Plecing Kangkung",
                    ),
                ),
            )
        self.assertEqual(result.source, "codex")
        self.assertEqual(result.intent, IntentName.MENU_DETAIL)
        self.assertEqual(result.read_mode, ReadMode.MEMORY)
        self.assertEqual(
            result.menu_name,
            "Nasi Ayam Taliwang & Plecing Kangkung",
        )

    def test_codex_only_mutation_can_never_be_executable(self) -> None:
        payload = {
            "intent": "replace_order",
            "read_mode": "memory",
            "read_mode_basis": "default_memory",
            "read_mode_evidence": None,
            "dates": ["2026-07-31"],
            "menu_name": "Nasi Ayam Betutu",
            "order_id": None,
            "confidence": 0.99,
            "needs_clarification": False,
            "clarification": None,
        }
        with patch(
            "kulina_automation.assistant_intent.subprocess.run",
            return_value=SimpleNamespace(returncode=0, stdout=json.dumps(payload)),
        ):
            result = self.classify("Do the thing we discussed")
        self.assertEqual(result.intent, IntentName.REPLACE_ORDER)
        self.assertTrue(result.needs_clarification)
        self.assertIn("restate", result.clarification or "")

    def test_deterministic_mutation_safety_overrides_model_downgrade(self) -> None:
        classified = IntentEnvelope(
            intent=IntentName.ORDER_STATUS,
            dates=(date(2026, 7, 31),),
            confidence=0.99,
            source="codex",
            read_mode=ReadMode.MEMORY,
        )
        with patch(
            "kulina_automation.assistant_intent._codex_classify",
            return_value=classified,
        ):
            result = self.classify("Cancel my Friday order")
        self.assertEqual(result.intent, IntentName.CANCEL_ORDER)
        self.assertFalse(result.needs_clarification)
        self.assertEqual(result.source, "deterministic_safety")

    def test_negated_mutation_safety_overrides_model_action(self) -> None:
        classified = IntentEnvelope(
            intent=IntentName.CANCEL_ORDER,
            dates=(date(2026, 7, 31),),
            confidence=0.99,
            needs_clarification=True,
            clarification="Please restate.",
            source="codex",
            read_mode=ReadMode.MEMORY,
        )
        with patch(
            "kulina_automation.assistant_intent._codex_classify",
            return_value=classified,
        ):
            result = self.classify("Don't cancel Friday")
        self.assertEqual(result.intent, IntentName.GENERAL)
        self.assertFalse(result.is_mutation)
        self.assertEqual(result.source, "deterministic_safety")

    def test_classifier_schema_requires_grounded_read_mode(self) -> None:
        schema = json.loads(
            (
                Path(__file__).resolve().parents[1]
                / "schemas"
                / "assistant-intent.schema.json"
            ).read_text()
        )
        self.assertIn("read_mode", schema["required"])
        self.assertIn("read_mode_basis", schema["required"])
        self.assertIn("read_mode_evidence", schema["required"])
        self.assertEqual(
            schema["properties"]["read_mode"]["enum"],
            ["memory", "live"],
        )
        self.assertEqual(
            schema["properties"]["read_mode_basis"]["enum"],
            [
                "default_memory",
                "explicit_memory_request",
                "explicit_live_request",
            ],
        )
        self.assertEqual(schema["properties"]["dates"]["maxItems"], 5)
        self.assertFalse(schema["additionalProperties"])

    def test_ungrounded_model_live_route_fails_closed(self) -> None:
        payload = {
            "intent": "menu_detail",
            "read_mode": "live",
            "read_mode_basis": "explicit_live_request",
            "read_mode_evidence": "more",
            "dates": ["2026-07-31"],
            "menu_name": "Nasi Ayam Betutu",
            "order_id": None,
            "confidence": 0.99,
            "needs_clarification": False,
            "clarification": None,
        }
        with patch(
            "kulina_automation.assistant_intent.subprocess.run",
            return_value=SimpleNamespace(returncode=0, stdout=json.dumps(payload)),
        ):
            result = self.classify("Tell me more about Nasi Ayam Betutu")
        self.assertEqual(result.read_mode, ReadMode.MEMORY)
        self.assertNotEqual(result.source, "codex")

    def test_malformed_json_type_fails_closed_without_crashing(self) -> None:
        with patch(
            "kulina_automation.assistant_intent.subprocess.run",
            return_value=SimpleNamespace(returncode=0, stdout="[]"),
        ):
            result = self.classify("What menus are available Friday?")
        self.assertEqual(result.intent, IntentName.MENU_AVAILABILITY)
        self.assertEqual(result.read_mode, ReadMode.MEMORY)

    def test_memory_prefix_blocks_external_mutation_preflight(self) -> None:
        classified = IntentEnvelope(
            intent=IntentName.CANCEL_ORDER,
            dates=(date(2026, 7, 31),),
            confidence=0.99,
            source="codex",
            read_mode=ReadMode.MEMORY,
        )
        with patch(
            "kulina_automation.assistant_intent._codex_classify",
            return_value=classified,
        ):
            result = self.classify("/memory cancel my Friday order")
        self.assertEqual(result.intent, IntentName.CANCEL_ORDER)
        self.assertEqual(result.read_mode, ReadMode.MEMORY)
        self.assertTrue(result.needs_clarification)
        self.assertIn("read-only", result.clarification or "")

    def test_memory_prefix_blocks_every_state_mutation(self) -> None:
        cases = (
            "/memory cancel proposal",
            "/memory remember that I like chicken",
        )
        for message in cases:
            with self.subTest(message=message):
                result = self.classify(message)
            self.assertTrue(result.is_mutation)
            self.assertTrue(result.needs_clarification)
            self.assertIn("read-only", result.clarification or "")

    def test_action_mentions_are_not_deterministic_mutations(self) -> None:
        model_general = IntentEnvelope(
            intent=IntentName.GENERAL,
            confidence=0.95,
            source="codex",
            read_mode=ReadMode.MEMORY,
            read_mode_basis=ReadModeBasis.DEFAULT_MEMORY,
        )
        messages = (
            "Why was my Friday order cancelled?",
            "Cancelled my Friday order?",
            "What happens if I cancel Friday?",
            "Why did you cancel the proposal?",
            "Why did you pick fish when my preference is chicken?",
        )
        for message in messages:
            with self.subTest(message=message), patch(
                "kulina_automation.assistant_intent._codex_classify",
                return_value=model_general,
            ):
                result = self.classify(message)
            self.assertEqual(result.intent, IntentName.GENERAL)
            self.assertFalse(result.is_mutation)
            self.assertEqual(result.source, "codex")

    def test_nonfinite_codex_confidence_fails_closed(self) -> None:
        payload = {
            "intent": "order_status",
            "read_mode": "live",
            "read_mode_basis": "explicit_live_request",
            "read_mode_evidence": "live",
            "dates": ["2026-07-31"],
            "menu_name": None,
            "order_id": None,
            "confidence": float("nan"),
            "needs_clarification": False,
            "clarification": None,
        }
        with patch(
            "kulina_automation.assistant_intent.subprocess.run",
            return_value=SimpleNamespace(returncode=0, stdout=json.dumps(payload)),
        ):
            result = self.classify("Check my Friday order live")
        self.assertEqual(result.read_mode, ReadMode.MEMORY)
        self.assertNotEqual(result.source, "codex")

    def test_polite_order_mentions_are_not_create_actions(self) -> None:
        cases = {
            "Please show my Friday order": IntentName.ORDER_STATUS,
            "Please explain my Friday order": IntentName.ORDER_STATUS,
            "Please recommend what I should order Friday": IntentName.RECOMMENDATION,
        }
        for message, expected in cases.items():
            classified = IntentEnvelope(
                intent=expected,
                dates=(date(2026, 7, 31),),
                confidence=0.95,
                source="codex",
                read_mode=ReadMode.MEMORY,
            )
            with self.subTest(message=message), patch(
                "kulina_automation.assistant_intent._codex_classify",
                return_value=classified,
            ):
                result = self.classify(message)
            self.assertEqual(result.intent, expected)
            self.assertFalse(result.is_mutation)

    def test_indonesian_negated_phone_open_vetoes_model_live(self) -> None:
        cases = (
            (
                "Jangan buka Kulina; menu apa yang tersedia Jumat?",
                "Jangan buka Kulina",
            ),
            (
                "Tanpa buka Kulina, menu apa yang tersedia Jumat?",
                "buka Kulina",
            ),
            (
                "Without opening the Kulina app, show Friday menus",
                "opening the Kulina app",
            ),
        )
        for message, evidence in cases:
            payload = {
                "intent": "menu_availability",
                "read_mode": "live",
                "read_mode_basis": "explicit_live_request",
                "read_mode_evidence": evidence,
                "dates": ["2026-07-31"],
                "menu_name": None,
                "order_id": None,
                "confidence": 0.99,
                "needs_clarification": False,
                "clarification": None,
            }
            with self.subTest(message=message), patch(
                "kulina_automation.assistant_intent.subprocess.run",
                return_value=SimpleNamespace(
                    returncode=0,
                    stdout=json.dumps(payload),
                ),
            ):
                result = self.classify(message)
            self.assertEqual(result.intent, IntentName.MENU_AVAILABILITY)
            self.assertEqual(result.read_mode, ReadMode.MEMORY)
            self.assertNotEqual(result.source, "codex")

    def test_bare_langsung_is_not_sufficient_live_grounding(self) -> None:
        payload = {
            "intent": "menu_availability",
            "read_mode": "live",
            "read_mode_basis": "explicit_live_request",
            "read_mode_evidence": "langsung",
            "dates": ["2026-07-31"],
            "menu_name": None,
            "order_id": None,
            "confidence": 0.99,
            "needs_clarification": False,
            "clarification": None,
        }
        with patch(
            "kulina_automation.assistant_intent.subprocess.run",
            return_value=SimpleNamespace(returncode=0, stdout=json.dumps(payload)),
        ):
            result = self.classify("Tolong langsung jawab menu Jumat")
        self.assertEqual(result.intent, IntentName.MENU_AVAILABILITY)
        self.assertEqual(result.read_mode, ReadMode.MEMORY)
        self.assertNotEqual(result.source, "codex")

    def test_explicit_message_date_overrides_hallucinated_model_date(self) -> None:
        payload = {
            "intent": "menu_availability",
            "read_mode": "live",
            "read_mode_basis": "explicit_live_request",
            "read_mode_evidence": "live",
            "dates": ["2026-08-03"],
            "menu_name": None,
            "order_id": None,
            "confidence": 0.99,
            "needs_clarification": False,
            "clarification": None,
        }
        with patch(
            "kulina_automation.assistant_intent.subprocess.run",
            return_value=SimpleNamespace(returncode=0, stdout=json.dumps(payload)),
        ):
            result = self.classify("Check live menus Friday")
        self.assertEqual(result.dates, (date(2026, 7, 31),))
        self.assertEqual(result.read_mode, ReadMode.LIVE)

    def test_live_menu_intent_without_grounded_date_clarifies(self) -> None:
        payload = {
            "intent": "menu_availability",
            "read_mode": "live",
            "read_mode_basis": "explicit_live_request",
            "read_mode_evidence": "live Kulina",
            "dates": [],
            "menu_name": None,
            "order_id": None,
            "confidence": 0.99,
            "needs_clarification": False,
            "clarification": None,
        }
        with patch(
            "kulina_automation.assistant_intent.subprocess.run",
            return_value=SimpleNamespace(returncode=0, stdout=json.dumps(payload)),
        ):
            result = self.classify("Check live Kulina menus")
        self.assertEqual(result.intent, IntentName.MENU_AVAILABILITY)
        self.assertTrue(result.needs_clarification)
        self.assertIn("exact Kulina delivery date", result.clarification or "")

    def test_serialized_envelope_uses_plain_intent_and_iso_dates(self) -> None:
        value = self.classify("Pls order menu for Friday").to_dict()
        self.assertEqual(value["intent"], "create_order")
        self.assertEqual(value["dates"], ["2026-07-31"])
        self.assertEqual(value["read_mode"], "memory")

    def test_persisted_intent_round_trip_preserves_dates_and_read_mode(self) -> None:
        original = self.classify(
            "/live what menus are available next week?"
        )
        restored = IntentEnvelope.from_dict(original.to_dict())
        self.assertEqual(restored, original)
        self.assertEqual(
            restored.dates,
            tuple(date(2026, 7, day) for day in range(27, 32)),
        )
        self.assertEqual(restored.read_mode, ReadMode.LIVE)

    def test_legacy_persisted_intent_defaults_to_memory(self) -> None:
        value = self.classify("What menus are available Friday?").to_dict()
        value.pop("read_mode")
        restored = IntentEnvelope.from_dict(value)
        self.assertEqual(restored.read_mode, ReadMode.MEMORY)
        self.assertEqual(restored.dates, (date(2026, 7, 31),))

    def test_generated_bilingual_stress_corpus_exceeds_one_hundred_messages(
        self,
    ) -> None:
        weekdays = (
            ("Monday", "Senin"),
            ("Tuesday", "Selasa"),
            ("Wednesday", "Rabu"),
            ("Thursday", "Kamis"),
            ("Friday", "Jumat"),
            ("Saturday", "Sabtu"),
            ("Sunday", "Hari Minggu"),
        )
        templates = (
            (IntentName.CREATE_ORDER, "Please order menu for {en}"),
            (IntentName.CREATE_ORDER, "Tolong pesankan menu {id}"),
            (IntentName.CREATE_ORDER, "pls oder lunch {en}"),
            (IntentName.CANCEL_ORDER, "Cancel my {en} order"),
            (IntentName.CANCEL_ORDER, "Tolong batalkan pesanan {id}"),
            (IntentName.CANCEL_ORDER, "canel order {en}"),
            (IntentName.REPLACE_ORDER, "Replace the {en} order"),
            (IntentName.REPLACE_ORDER, "Ganti pesanan {id}"),
            (IntentName.REPLACE_ORDER, "replce order {en}"),
            (IntentName.ORDER_STATUS, "Is {en} already ordered?"),
            (IntentName.ORDER_STATUS, "Apakah {id} sudah dipesan?"),
            (IntentName.MENU_AVAILABILITY, "What menus are available {en}?"),
            (IntentName.MENU_AVAILABILITY, "Menu apa yang tersedia {id}?"),
            (IntentName.RECOMMENDATION, "Recommend a menu for {en}"),
            (IntentName.RECOMMENDATION, "Kasih rekomendasi menu {id}"),
        )
        corpus = [
            (expected, template.format(en=english, id=indonesian))
            for english, indonesian in weekdays
            for expected, template in templates
        ]
        self.assertGreaterEqual(len(corpus), 100)
        for expected, message in corpus:
            with self.subTest(message=message):
                self.assertEqual(self.classify(message).intent, expected)


if __name__ == "__main__":
    unittest.main()
