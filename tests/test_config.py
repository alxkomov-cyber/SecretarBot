"""Тесты config: таймзона, today_str, validate_config."""
import unittest
from datetime import datetime
from unittest import mock

import config


class ConfigTests(unittest.TestCase):
    def test_now_is_aware_and_uses_configured_timezone(self):
        current = config.now()
        self.assertIsInstance(current, datetime)
        self.assertIsNotNone(current.tzinfo)
        self.assertEqual(str(current.tzinfo), config.TIMEZONE_NAME)

    def test_today_str_format(self):
        self.assertRegex(config.today_str(), r"^\d{4}-\d{2}-\d{2}$")

    def test_validate_config_reports_all_missing_keys(self):
        with mock.patch.multiple(
            config,
            TELEGRAM_TOKEN=None,
            GROQ_API_KEY=None,
            NOTION_TOKEN=None,
            NOTION_DB_ID=None,
            ALLOWED_USER_ID=None,
        ):
            problems = config.validate_config()
        text = "\n".join(problems)
        self.assertEqual(len(problems), 5)
        for key in (
            "TELEGRAM_TOKEN",
            "GROQ_API_KEY",
            "NOTION_TOKEN",
            "NOTION_DATABASE_ID",
            "ALLOWED_USER_ID",
        ):
            self.assertIn(key, text)

    def test_validate_config_ok_when_all_set(self):
        with mock.patch.multiple(
            config,
            TELEGRAM_TOKEN="t",
            GROQ_API_KEY="g",
            NOTION_TOKEN="n",
            NOTION_DB_ID="db",
            ALLOWED_USER_ID="12345",
        ):
            self.assertEqual(config.validate_config(), [])

    def test_validate_config_rejects_non_numeric_allowed_user(self):
        with mock.patch.multiple(
            config,
            TELEGRAM_TOKEN="t",
            GROQ_API_KEY="g",
            NOTION_TOKEN="n",
            NOTION_DB_ID="db",
            ALLOWED_USER_ID="not-a-number",
        ):
            problems = config.validate_config()
        self.assertTrue(any("ALLOWED_USER_ID" in p for p in problems))

    def test_deprecated_llm_models_are_replaced(self):
        self.assertEqual(
            config.resolve_llm_model("llama-3.3-70b-versatile"),
            ("openai/gpt-oss-120b", "llama-3.3-70b-versatile"),
        )
        self.assertEqual(
            config.resolve_llm_model("llama-3.1-8b-instant"),
            ("openai/gpt-oss-20b", "llama-3.1-8b-instant"),
        )

    def test_empty_or_current_llm_model_is_not_replaced(self):
        self.assertEqual(
            config.resolve_llm_model(None), (config.DEFAULT_LLM_MODEL, None)
        )
        self.assertEqual(
            config.resolve_llm_model("openai/gpt-oss-120b"),
            ("openai/gpt-oss-120b", None),
        )
        self.assertEqual(
            config.resolve_llm_model("custom/model"), ("custom/model", None)
        )


if __name__ == "__main__":
    unittest.main()
