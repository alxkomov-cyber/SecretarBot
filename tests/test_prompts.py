"""Тесты prompts: сегодняшняя дата, русские дни недели, календарь на 31 день."""
import unittest

import config
import prompts
from core import vocabulary


class PromptTests(unittest.TestCase):
    def test_system_prompt_has_today_and_russian_weekday(self):
        text = prompts.get_system_prompt()
        today = config.now()
        self.assertIn(today.strftime("%Y-%m-%d"), text)
        self.assertIn(f"({prompts.WEEKDAYS_RU[today.weekday()]})", text)

    def test_calendar_has_31_dates(self):
        text = prompts.get_system_prompt()
        calendar_part = text.split("КАЛЕНДАРЬ НА 30 ДНЕЙ:")[1]
        date_lines = [
            line.strip()
            for line in calendar_part.splitlines()
            if line.strip().startswith("20") and "(" in line
        ]
        self.assertEqual(len(date_lines), 31)

    def test_prompt_contains_triage_contract_and_vocabulary(self):
        text = prompts.get_system_prompt()
        for kind in ("task", "note", "idea", "link", "event"):
            self.assertIn(kind, text)
        for field in ("confidence", "project", "links"):
            self.assertIn(field, text)
        vocab = vocabulary.load_vocabulary()
        for category in vocab.categories:
            self.assertIn(category, text)
        for tag in vocab.tags[:3]:
            self.assertIn(tag, text)


if __name__ == "__main__":
    unittest.main()
