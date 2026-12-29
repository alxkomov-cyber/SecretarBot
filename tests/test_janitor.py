"""Тесты Дворника: перенос просрочки, тег, архивация, защита от бесконечного rollover."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import config
from agents import janitor
from core import rollover


class JanitorTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db_path = Path(tmp.name) / "assistant.db"
        patcher = mock.patch.object(config, "DB_PATH", self.db_path)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _fake_notion(self, overdue=None, archive=None):
        fake_notion = mock.MagicMock()
        fake_notion.get_overdue_tasks.return_value = overdue or []
        fake_notion.update_task_overdue.return_value = True
        fake_notion.get_tasks_to_archive.return_value = archive or []
        fake_notion.update_status.return_value = True
        return fake_notion

    def test_run_janitor_moves_overdue_and_archives(self):
        fake_notion = self._fake_notion(
            overdue=[{"id": "t1", "tags": ["работа"]}], archive=[{"id": "t2"}]
        )
        with mock.patch.object(janitor, "notion", fake_notion):
            result = janitor.run_janitor()

        fake_notion.update_task_overdue.assert_called_once()
        args = fake_notion.update_task_overdue.call_args
        self.assertEqual(args.args[0], "t1")
        self.assertIn("🔥 Просрочено", args.args[2])
        fake_notion.update_status.assert_called_once_with("t2", "Archived", exact_status=True)
        self.assertIn("Перенесено на сегодня: 1", result)
        self.assertIn("Отправлено в архив: 1", result)
        self.assertEqual(rollover.get_state("t1", db_path=self.db_path).rollover_count, 1)

    def test_run_janitor_does_not_duplicate_overdue_tag(self):
        fake_notion = self._fake_notion(overdue=[{"id": "t1", "tags": ["🔥 Просрочено"]}])
        with mock.patch.object(janitor, "notion", fake_notion):
            janitor.run_janitor()

        tags = fake_notion.update_task_overdue.call_args.args[2]
        self.assertEqual(tags.count("🔥 Просрочено"), 1)

    def test_second_rollover_same_day_is_skipped(self):
        fake_notion = self._fake_notion(overdue=[{"id": "t1", "tags": ["работа"]}])
        with mock.patch.object(janitor, "notion", fake_notion):
            first = janitor.run_janitor()
            second = janitor.run_janitor()
        self.assertEqual(fake_notion.update_task_overdue.call_count, 1)
        self.assertIn("Перенесено на сегодня: 1", first)
        self.assertIn("Пропущено", second)
        self.assertEqual(rollover.get_state("t1", db_path=self.db_path).rollover_count, 1)

    def test_rollover_limit_stops_infinite_moves(self):
        # Исчерпали лимит переносов за прошлые дни.
        for day in ("2026-12-20", "2026-12-21", "2026-12-22"):
            rollover.record_rollover("t1", day, db_path=self.db_path)
        fake_notion = self._fake_notion(overdue=[{"id": "t1", "tags": []}])
        with mock.patch.object(janitor, "notion", fake_notion):
            result = janitor.run_janitor()
        fake_notion.update_task_overdue.assert_not_called()
        self.assertIn("Перенесено на сегодня: 0", result)
        self.assertIn("Пропущено", result)
        state = rollover.get_state("t1", db_path=self.db_path)
        self.assertEqual(state.rollover_count, rollover.MAX_ROLLOVERS)

    def test_failed_notion_update_does_not_count_rollover(self):
        fake_notion = self._fake_notion(overdue=[{"id": "t1", "tags": []}])
        fake_notion.update_task_overdue.return_value = False
        with mock.patch.object(janitor, "notion", fake_notion):
            janitor.run_janitor()
        self.assertIsNone(rollover.get_state("t1", db_path=self.db_path))


class RolloverTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db_path = Path(tmp.name) / "assistant.db"

    def test_can_rollover_progression(self):
        self.assertEqual(rollover.can_rollover("t1", "2026-12-29", db_path=self.db_path),
                         (True, "первый перенос"))
        rollover.record_rollover("t1", "2026-12-27", db_path=self.db_path)
        allowed, reason = rollover.can_rollover("t1", "2026-12-27", db_path=self.db_path)
        self.assertFalse(allowed)
        self.assertIn("сегодня", reason)
        allowed, _ = rollover.can_rollover("t1", "2026-12-28", db_path=self.db_path)
        self.assertTrue(allowed)
        rollover.record_rollover("t1", "2026-12-28", db_path=self.db_path)
        rollover.record_rollover("t1", "2026-12-29", db_path=self.db_path)
        state = rollover.get_state("t1", db_path=self.db_path)
        self.assertEqual(state.rollover_count, 3)
        self.assertEqual(state.first_rolled_on, "2026-12-27")
        self.assertEqual(state.last_rolled_on, "2026-12-29")
        allowed, reason = rollover.can_rollover("t1", "2026-12-30", db_path=self.db_path)
        self.assertFalse(allowed)
        self.assertIn("лимит", reason)

    def test_reset_rollover(self):
        rollover.record_rollover("t1", "2026-12-29", db_path=self.db_path)
        self.assertTrue(rollover.reset_rollover("t1", db_path=self.db_path))
        self.assertIsNone(rollover.get_state("t1", db_path=self.db_path))
        self.assertFalse(rollover.reset_rollover("t1", db_path=self.db_path))


if __name__ == "__main__":
    unittest.main()
