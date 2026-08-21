from dataclasses import replace
import unittest

from kulina_automation.config import Config


class ConfigHardeningTests(unittest.TestCase):
    def test_hardened_defaults_keep_new_mutations_disabled(self) -> None:
        config = Config(codex_binary="codex")
        self.assertFalse(config.live_cancellation_enabled)
        self.assertFalse(config.live_replacement_enabled)
        self.assertFalse(config.restore_previous_app_after_reads)
        self.assertEqual(config.action_confirmation_ttl_minutes, 15)
        self.assertEqual(config.assistant_context_turns, 20)
        self.assertEqual(config.assistant_context_days, 30)

    def test_hardened_config_remains_immutable(self) -> None:
        config = Config(codex_binary="codex")
        changed = replace(config, live_cancellation_enabled=True)
        self.assertFalse(config.live_cancellation_enabled)
        self.assertTrue(changed.live_cancellation_enabled)


if __name__ == "__main__":
    unittest.main()
