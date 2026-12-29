"""Тесты 4.2: повторяющиеся задачи — правила, CRUD, планировщик без rollover-лавины."""
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

from core import recurrences


class RecurrenceRuleTests(unittest.TestCase):
    def test_normalize_rule_synonyms_and_every(self):
        self.assertEqual(recurrences.normalize_rule("daily"), "daily")
        self.assertEqual(recurrences.normalize_rule("каждый день"), "daily")
        self.assertEqual(recurrences.normalize_rule("еженедельно"), "weekly")
        self.assertEqual(recurrences.normalize_rule("По будням"), "weekdays")
        self.assertEqual(recurrences.normalize_rule("ежегодно"), "yearly")
        self.assertEqual(recurrences.normalize_rule("every:2:weeks"), "every:2:week")
        self.assertEqual(recurrences.normalize_rule("каждые 3 дня"), "every:3:day")
        self.assertEqual(recurrences.normalize_rule("каждые 2 месяца"), "every:2:month")
        self.assertIsNone(recurrences.normalize_rule("иногда"))
        self.assertIsNone(recurrences.normalize_rule("every:0:days"))
        self.assertIsNone(recurrences.normalize_rule("every:999:days"))
        self.assertIsNone(recurrences.normalize_rule(None))
        self.assertIsNone(recurrences.normalize_rule(""))

    def test_rule_label(self):
        self.assertEqual(recurrences.rule_label("weekly"), "каждую неделю")
        self.assertEqual(recurrences.rule_label("every:2:week"), "каждые 2 нед.")

    def test_next_occurrence_all_rules(self):
        base = date(2026, 12, 29)  # вторник
        self.assertEqual(recurrences.next_occurrence(base, "daily"), date(2026, 12, 30))
        self.assertEqual(recurrences.next_occurrence(base, "weekly"), date(2027, 1, 5))
        self.assertEqual(recurrences.next_occurrence(base, "monthly"), date(2027, 1, 29))
        self.assertEqual(recurrences.next_occurrence(base, "yearly"), date(2027, 12, 29))
        self.assertEqual(recurrences.next_occurrence(base, "weekdays"), date(2026, 12, 30))
        # Пятница -> понедельник.
        self.assertEqual(
            recurrences.next_occurrence(date(2026, 12, 25), "weekdays"), date(2026, 12, 28)
        )
        self.assertEqual(recurrences.next_occurrence(base, "every:3:day"), date(2027, 1, 1))
        self.assertEqual(recurrences.next_occurrence(base, "every:2:week"), date(2027, 1, 12))
        self.assertEqual(recurrences.next_occurrence(base, "every:2:month"), date(2027, 2, 28))

    def test_next_occurrence_month_end_and_leap_clamp(self):
        self.assertEqual(recurrences.next_occurrence(date(2026, 1, 31), "monthly"),
                         date(2026, 2, 28))
        self.assertEqual(recurrences.next_occurrence(date(2024, 2, 29), "yearly"),
                         date(2025, 2, 28))
        self.assertEqual(recurrences.next_occurrence(date(2024, 1, 31), "monthly"),
                         date(2024, 2, 29))
        with self.assertRaises(ValueError):
            recurrences.next_occurrence(date(2026, 12, 29), "нечто")


class RecurrenceStorageTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db_path = Path(tmp.name) / "assistant.db"

    def test_create_get_list_toggle_delete(self):
        rec = recurrences.create_recurrence(
            "  Платить за квартиру ",
            "monthly",
            start_date="2026-12-30",
            details="Перевести деньги",
            category="Личное",
            tags=("дом", "дом", " "),
            project="Дом",
            source_page_id="p1",
            db_path=self.db_path,
        )
        self.assertEqual(rec.title, "Платить за квартиру")
        self.assertEqual(rec.rule, "monthly")
        self.assertEqual(rec.next_date, "2027-01-30")
        self.assertEqual(rec.tags, ("дом",))
        self.assertEqual(rec.project, "Дом")
        self.assertTrue(rec.enabled)
        self.assertEqual(recurrences.get_recurrence(rec.id, db_path=self.db_path), rec)

        second = recurrences.create_recurrence(
            "Каждый день", "daily", start_date="2026-12-29", db_path=self.db_path
        )
        self.assertEqual(second.next_date, "2026-12-30")
        self.assertEqual(
            [r.id for r in recurrences.list_recurrences(db_path=self.db_path)],
            [second.id, rec.id],
        )
        self.assertTrue(recurrences.set_enabled(second.id, False, db_path=self.db_path))
        self.assertEqual(
            [r.id for r in recurrences.list_recurrences(enabled_only=True,
                                                        db_path=self.db_path)],
            [rec.id],
        )
        self.assertTrue(recurrences.delete_recurrence(second.id, db_path=self.db_path))
        self.assertIsNone(recurrences.get_recurrence(second.id, db_path=self.db_path))
        self.assertFalse(recurrences.delete_recurrence(second.id, db_path=self.db_path))

    def test_create_validation_and_default_start_date(self):
        with self.assertRaises(ValueError):
            recurrences.create_recurrence("   ", "daily", db_path=self.db_path)
        with self.assertRaises(ValueError):
            recurrences.create_recurrence("Задача", "иногда", db_path=self.db_path)
        with self.assertRaises(ValueError):
            recurrences.create_recurrence("Задача", "daily", start_date="не-дата",
                                          db_path=self.db_path)
        rec = recurrences.create_recurrence("Задача", "daily", db_path=self.db_path)
        self.assertEqual(rec.rule, "daily")


class RecurrenceSchedulerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db_path = Path(tmp.name) / "assistant.db"

    def _creator(self, calls, *, fail=False):
        def fake_create(title, **kwargs):
            calls.append((title, kwargs))
            if fail:
                raise RuntimeError("notion down")
            return {"id": f"page-{len(calls)}", "url": f"https://notion.so/page-{len(calls)}"}

        return fake_create

    def test_not_due_today_nothing_created(self):
        recurrences.create_recurrence(
            "Еженедельно", "weekly", start_date="2026-12-31", db_path=self.db_path
        )  # next_date = 2027-01-07
        calls = []
        report = recurrences.run_recurrence_job(
            self._creator(calls), today="2026-12-29", db_path=self.db_path
        )
        self.assertEqual(calls, [])
        self.assertEqual(report.checked, 1)
        self.assertEqual(report.created, 0)

    def test_due_today_creates_one_task_and_advances_date(self):
        rec = recurrences.create_recurrence(
            "Платить за квартиру",
            "monthly",
            start_date="2026-11-29",  # next_date = 2026-12-29
            details="Перевести деньги",
            category="Личное",
            tags=("дом",),
            project="Дом",
            db_path=self.db_path,
        )
        self.assertEqual(rec.next_date, "2026-12-29")
        calls = []
        report = recurrences.run_recurrence_job(
            self._creator(calls), today="2026-12-29", db_path=self.db_path
        )
        self.assertEqual(report.created, 1)
        self.assertEqual(report.errors, 0)
        self.assertEqual(report.created_pages, ("page-1",))
        self.assertEqual(len(calls), 1)
        title, kwargs = calls[0]
        self.assertEqual(title, "Платить за квартиру")
        self.assertEqual(kwargs["due_date"], "2026-12-29")
        self.assertEqual(kwargs["content_text"], "Перевести деньги")
        self.assertEqual(kwargs["category"], "Личное")
        self.assertEqual(kwargs["tags"], ["дом"])
        self.assertEqual(kwargs["project"], "Дом")

        updated = recurrences.get_recurrence(rec.id, db_path=self.db_path)
        self.assertEqual(updated.next_date, "2027-01-29")
        self.assertEqual(updated.last_page_id, "page-1")
        self.assertEqual(updated.source_page_id, "page-1")
        self.assertIsNotNone(updated.last_fired_at)

        # Повторный запуск в тот же день не создаёт дубль.
        report2 = recurrences.run_recurrence_job(
            self._creator(calls), today="2026-12-29", db_path=self.db_path
        )
        self.assertEqual(report2.created, 0)
        self.assertEqual(len(calls), 1)

    def test_missed_periods_are_not_backfilled_as_avalanche(self):
        # daily-повтор «потерял» 10 дней: создаётся ОДНА задача на сегодня, без лавины.
        rec = recurrences.create_recurrence(
            "Зарядка", "daily", start_date="2026-12-18",
            db_path=self.db_path,  # next_date = 2026-12-19
        )
        calls = []
        report = recurrences.run_recurrence_job(
            self._creator(calls), today="2026-12-29", db_path=self.db_path
        )
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][1]["due_date"], "2026-12-29")
        self.assertEqual(report.created, 1)
        self.assertGreaterEqual(report.skipped, 1)
        updated = recurrences.get_recurrence(rec.id, db_path=self.db_path)
        self.assertEqual(updated.next_date, "2026-12-30")

    def test_missed_period_with_next_future_date_only_advances(self):
        # weekly: next_date=2026-12-24 (Thu), today=2026-12-29 (Tue) ->
        # ближайший период 2026-12-31 в будущем: ничего не создаём, сдвигаем дату.
        rec = recurrences.create_recurrence(
            "Отчёт по неделе", "weekly", start_date="2026-12-17",
            db_path=self.db_path,  # next_date = 2026-12-24
        )
        calls = []
        report = recurrences.run_recurrence_job(
            self._creator(calls), today="2026-12-29", db_path=self.db_path
        )
        self.assertEqual(calls, [])
        self.assertEqual(report.created, 0)
        self.assertEqual(report.skipped, 1)
        self.assertEqual(
            recurrences.get_recurrence(rec.id, db_path=self.db_path).next_date,
            "2026-12-31",
        )

    def test_creation_error_keeps_next_date_for_retry(self):
        rec = recurrences.create_recurrence(
            "Повтор", "daily", start_date="2026-12-28", db_path=self.db_path
        )  # next_date = 2026-12-29
        calls = []
        report = recurrences.run_recurrence_job(
            self._creator(calls, fail=True), today="2026-12-29", db_path=self.db_path
        )
        self.assertEqual(report.created, 0)
        self.assertEqual(report.errors, 1)
        self.assertEqual(
            recurrences.get_recurrence(rec.id, db_path=self.db_path).next_date,
            "2026-12-29",
        )
        # Следующий запуск (в тот же день) успешно создаёт задачу.
        report2 = recurrences.run_recurrence_job(
            self._creator(calls), today="2026-12-29", db_path=self.db_path
        )
        self.assertEqual(report2.created, 1)

    def test_disabled_recurrence_is_skipped(self):
        rec = recurrences.create_recurrence(
            "Выключено", "daily", start_date="2026-12-28", db_path=self.db_path
        )
        recurrences.set_enabled(rec.id, False, db_path=self.db_path)
        calls = []
        report = recurrences.run_recurrence_job(
            self._creator(calls), today="2026-12-29", db_path=self.db_path
        )
        self.assertEqual(calls, [])
        self.assertEqual(report.checked, 0)

    def test_default_creator_uses_notion_create_task(self):
        recurrences.create_recurrence(
            "Через Notion", "daily", start_date="2026-12-28", db_path=self.db_path
        )
        with mock.patch.object(
            recurrences.notion,
            "create_task",
            return_value={"id": "notion-page", "url": "https://notion.so/notion-page"},
        ) as create_task:
            report = recurrences.run_recurrence_job(today="2026-12-29", db_path=self.db_path)
        create_task.assert_called_once()
        self.assertEqual(report.created, 1)
        self.assertEqual(report.created_pages, ("notion-page",))


if __name__ == "__main__":
    unittest.main()
