"""Тесты 4.3: дайджесты — утренний, недельный, /stats и фоновые задачи."""
import tempfile
import types
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import config
import main
from core import analyst_journal, digests, inbox, knowledge, reminders, task_search


def task_page(
    page_id,
    title,
    *,
    status="Not started",
    due=None,
    project=None,
    edited="2026-12-29T10:00:00.000Z",
    archived=False,
):
    properties = {
        "Задача": {"type": "title", "title": [{"plain_text": title}]},
        "Статус": {"type": "status", "status": {"name": status}},
        "Категория": {"type": "select", "select": {"name": "Работа"}},
        "Теги": {"type": "multi_select", "multi_select": []},
        "Дата": {"type": "date", "date": {"start": due} if due else None},
    }
    if project:
        properties["Проект"] = {"type": "select", "select": {"name": project}}
    return {
        "id": page_id,
        "url": f"https://notion.so/{page_id}",
        "last_edited_time": edited,
        "archived": archived,
        "properties": properties,
    }


class DigestsBase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db_path = Path(tmp.name) / "assistant.db"
        patcher = mock.patch.object(config, "DB_PATH", self.db_path)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.today = date.fromisoformat(config.today_str())

    def _tasks(self, pages):
        task_search.refresh_from_pages(pages, "tasks-db", db_path=self.db_path)

    def _knowledge(self, page_id, title, *, status=knowledge.STATUS_ACTUAL, edited=None):
        knowledge.upsert_item(
            page_id,
            "kb-db",
            title=title,
            status=status,
            last_edited_time=edited or "",
            db_path=self.db_path,
        )


class MorningDigestTests(DigestsBase):
    def test_morning_digest_lists_today_overdue_reminders_and_knowledge(self):
        today = self.today
        past = (today - timedelta(days=2)).isoformat()
        soon = (today + timedelta(days=2)).isoformat()
        self._tasks([
            task_page("t1", "Просроченная задача", status="In progress", due=past),
            task_page("t2", "Задача на сегодня", status="Not started", due=today.isoformat()),
            task_page("t3", "Скоро", status="Not started", due=soon),
            task_page("t4", "Выполненная", status="Done", due=past),
            task_page("t5", "Архивная", status="Archived", due=today.isoformat()),
        ])
        reminders.add_reminder(
            "Купить молоко", f"{today.isoformat()}T09:00", db_path=self.db_path
        )
        reminders.add_reminder(
            "Позвонить завтра",
            f"{(today + timedelta(days=1)).isoformat()}T09:00",
            db_path=self.db_path,
        )
        now_utc = datetime.now(timezone.utc).isoformat(timespec="seconds")
        self._knowledge("k1", "Отчёт по налогам", edited=now_utc)
        self._knowledge("k2", "Рецепт борща", edited="2020-01-01T10:00:00+00:00")

        text = digests.build_morning_digest(today=today, db_path=self.db_path)
        self.assertIn("Доброе утро", text)
        self.assertIn(today.strftime("%d.%m.%Y"), text)
        self.assertIn("Задач на сегодня: 1, просрочено: 1", text)
        self.assertIn("Просрочено:", text)
        self.assertIn("Просроченная задача", text)
        self.assertIn("Сегодня:", text)
        self.assertIn("Задача на сегодня", text)
        self.assertIn("Ближайшие 3 дня", text)
        self.assertIn("Скоро", text)
        self.assertNotIn("Выполненная", text)
        self.assertNotIn("Архивная", text)
        self.assertIn("Напоминания на сегодня", text)
        self.assertIn("Купить молоко", text)
        self.assertNotIn("Позвонить завтра", text)
        self.assertIn("Новых знаний за сутки: 1", text)
        self.assertIn("Очередь обзора", text)
        self.assertIn("сирот 2", text)

    def test_morning_digest_empty(self):
        text = digests.build_morning_digest(today=self.today, db_path=self.db_path)
        self.assertIn("Задач на сегодня нет", text)
        self.assertNotIn("Просрочено:", text)
        self.assertNotIn("Очередь обзора", text)


class WeeklyDigestTests(DigestsBase):
    def test_weekly_digest_counts_period(self):
        today = self.today
        end = today - timedelta(days=1)
        start = end - timedelta(days=6)
        done_recent_iso = f"{(today - timedelta(days=2)).isoformat()}T10:00:00.000Z"
        past = (today - timedelta(days=2)).isoformat()
        next_week = (today + timedelta(days=3)).isoformat()
        self._tasks([
            task_page("t1", "Сделано на неделе", status="Done", edited=done_recent_iso),
            task_page("t2", "Сделано давно", status="Done", edited="2020-01-01T10:00:00.000Z"),
            task_page("t3", "Просрочка", status="Not started", due=past),
            task_page(
                "t4", "На следующей неделе", status="Not started",
                due=next_week, project="Работа",
            ),
        ])
        self._knowledge(
            "k1", "Свежая статья",
            edited=f"{(today - timedelta(days=2)).isoformat()}T10:00:00+00:00",
        )
        self._knowledge("k2", "Древняя статья", edited="2020-01-01T10:00:00+00:00")
        analyst_journal.record_run(
            started_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
            status=analyst_journal.STATUS_DONE,
            articles_created=2,
            articles_merged=1,
            db_path=self.db_path,
        )

        text = digests.build_weekly_digest(today=today, db_path=self.db_path)
        self.assertIn("Недельный обзор", text)
        self.assertIn(start.strftime("%d.%m.%Y"), text)
        self.assertIn(end.strftime("%d.%m.%Y"), text)
        self.assertIn("Выполнено задач: 1", text)
        self.assertIn("Сделано на неделе", text)
        self.assertNotIn("Сделано давно", text)
        self.assertIn("Активных задач: 2, просрочено: 1", text)
        self.assertIn("На следующую неделю: 1", text)
        self.assertIn("На следующей неделе", text)
        self.assertIn("Знания: всего 2, новых за неделю 1", text)
        self.assertIn("Проекты (1)", text)
        self.assertIn("Работа", text)
        self.assertIn("Напоминаний в ожидании: 0", text)
        self.assertIn("Обзор: дублей", text)
        self.assertIn("Аналитик:", text)
        self.assertIn("создано 2, слито 1", text)

    def test_weekly_digest_empty(self):
        text = digests.build_weekly_digest(today=self.today, db_path=self.db_path)
        self.assertIn("Выполнено задач: 0", text)
        self.assertIn("Проектов нет", text)
        self.assertIn("Аналитик: запусков ещё не было", text)


class StatsTests(DigestsBase):
    def test_collect_and_format_stats(self):
        inbox.add_item("мысль во входящие", db_path=self.db_path)
        self._tasks([
            task_page("t1", "Активная задача", status="Not started", project="Дом"),
            task_page("t2", "Готовая задача", status="Done"),
        ])
        self._knowledge("k1", "Отчёт по налогам")
        self._knowledge("k2", "Рецепт борща")
        self._knowledge("k3", "Старое правило", status=knowledge.STATUS_OUTDATED)
        self._knowledge("k4", "Правила парковки")
        knowledge.add_relation("k1", "k2", "связано", db_path=self.db_path)
        reminders.add_reminder("Напоминалка", "2030-01-01T09:00", db_path=self.db_path)
        analyst_journal.record_run(
            started_at="2026-12-29T10:00:00+00:00",
            status=analyst_journal.STATUS_DONE,
            articles_created=1,
            db_path=self.db_path,
        )

        stats = digests.collect_stats(db_path=self.db_path)
        self.assertEqual(stats["inbox_total"], 1)
        self.assertEqual(stats["inbox_new"], 1)
        self.assertEqual(stats["tasks_total"], 2)
        self.assertEqual(stats["task_statuses"], {"Not started": 1, "Done": 1})
        self.assertEqual(stats["knowledge_total"], 4)
        self.assertEqual(stats["knowledge_statuses"].get(knowledge.STATUS_ACTUAL), 3)
        self.assertEqual(stats["knowledge_statuses"].get(knowledge.STATUS_OUTDATED), 1)
        self.assertEqual(stats["relations_total"], 1)
        self.assertEqual(stats["orphans"], 1)  # k4 — сирота; k1/k2 связаны, k3 устаревшая
        self.assertEqual(stats["duplicates"], 0)
        self.assertEqual(stats["outdated"], 1)
        self.assertEqual(stats["projects_total"], 1)
        self.assertEqual(stats["projects_active"], 1)
        self.assertEqual(stats["reminders_pending"], 1)
        self.assertIsNotNone(stats["last_analyst_run"])

        text = digests.format_stats(stats)
        self.assertIn("📊 Статистика", text)
        self.assertIn("Inbox: всего 1 (новых 1)", text)
        self.assertIn("Задачи (всего 2)", text)
        self.assertIn("Not started: 1", text)
        self.assertIn("Done: 1", text)
        self.assertIn("Знания (всего 4)", text)
        self.assertIn("Связей: 1", text)
        self.assertIn("Сирот: 1", text)
        self.assertIn("Дублей: 0", text)
        self.assertIn("Устаревшего: 1", text)
        self.assertIn("Проекты: всего 1 (активных 1)", text)
        self.assertIn("Напоминания: ожидает 1", text)
        self.assertIn("Аналитик:", text)
        self.assertEqual(
            digests.build_stats(db_path=self.db_path),
            digests.format_stats(digests.collect_stats(db_path=self.db_path)),
        )

    def test_stats_empty_base(self):
        text = digests.build_stats(db_path=self.db_path)
        self.assertIn("Задачи (всего 0)", text)
        self.assertIn("нет задач", text)
        self.assertIn("нет знаний", text)
        self.assertIn("Аналитик: запусков ещё не было", text)


class DigestFlowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db_path = Path(tmp.name) / "assistant.db"
        for patcher in (
            mock.patch.object(config, "DB_PATH", self.db_path),
            mock.patch.object(config, "ALLOWED_USER_ID", "123"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.context = types.SimpleNamespace(
            bot=types.SimpleNamespace(send_message=mock.AsyncMock())
        )

    def _update(self, user_id=123):
        return types.SimpleNamespace(
            effective_user=types.SimpleNamespace(id=user_id),
            effective_chat=types.SimpleNamespace(id=user_id),
        )

    def _sent_texts(self):
        return [call.kwargs["text"] for call in self.context.bot.send_message.await_args_list]

    async def test_commands_send_digests_and_stats(self):
        with mock.patch.object(main.digests, "build_morning_digest", return_value="☀️ утро"):
            await main.cmd_digest(self._update(), self.context)
        with mock.patch.object(main.digests, "build_weekly_digest", return_value="📊 неделя"):
            await main.cmd_week(self._update(), self.context)
        with mock.patch.object(main.digests, "build_stats", return_value="📊 статы"):
            await main.cmd_stats(self._update(), self.context)
        self.assertEqual(self._sent_texts(), ["☀️ утро", "📊 неделя", "📊 статы"])

    async def test_commands_denied(self):
        with mock.patch.object(main.digests, "build_morning_digest") as builder:
            await main.cmd_digest(self._update(user_id=999), self.context)
        builder.assert_not_called()
        self.context.bot.send_message.assert_not_awaited()

    async def test_commands_report_errors(self):
        for handler, builder_name in (
            (main.cmd_digest, "build_morning_digest"),
            (main.cmd_week, "build_weekly_digest"),
            (main.cmd_stats, "build_stats"),
        ):
            self.context.bot.send_message.await_args_list.clear()
            with mock.patch.object(
                main.digests, builder_name, side_effect=RuntimeError("boom")
            ):
                await handler(self._update(), self.context)
            self.assertIn("⚠️", self._sent_texts()[-1])

    def test_scheduled_jobs_send_digests(self):
        with mock.patch.object(
            main.digests, "build_morning_digest", return_value="MORNING"
        ), mock.patch.object(main, "send_silent_notification") as sender:
            main.scheduled_morning_digest_job()
        sender.assert_called_once_with("MORNING")

        with mock.patch.object(
            main.digests, "build_weekly_digest", return_value="WEEKLY"
        ), mock.patch.object(main, "send_silent_notification") as sender:
            main.scheduled_weekly_digest_job()
        sender.assert_called_once_with("WEEKLY")

        with mock.patch.object(
            main.digests, "build_morning_digest", side_effect=RuntimeError("boom")
        ), mock.patch.object(main, "send_silent_notification") as sender:
            main.scheduled_morning_digest_job()
        sender.assert_not_called()


if __name__ == "__main__":
    unittest.main()
