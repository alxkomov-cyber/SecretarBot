"""Тесты 4.5: админ-поверхность — дашборд, /recent, /find, /undo."""
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

import config
import main
from core import (
    analyst_journal,
    dashboard,
    finder,
    inbox,
    knowledge,
    operations,
    recent,
    reminders,
    search_index,
    task_search,
)


def task_page(page_id, title, *, status="Not started", due=None, project=None,
              edited="2026-12-29T09:00:00.000Z"):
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
        "archived": False,
        "properties": properties,
    }


class DashboardTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db_path = Path(tmp.name) / "assistant.db"

    def _seed(self):
        inbox.add_item("мысль для дашборда", db_path=self.db_path)
        task_search.refresh_from_pages(
            [task_page("t1", "Задача проекта", project="Работа")],
            "tasks-db",
            db_path=self.db_path,
        )
        knowledge.upsert_item(
            "k1", "kb-db", title="Отчёт по налогам", project="Работа",
            url="https://notion.so/k1", db_path=self.db_path,
        )
        reminders.add_reminder(
            "Проверить почту", "2030-01-01T09:00", db_path=self.db_path
        )
        analyst_journal.record_run(
            started_at="2026-12-29T10:00:00+00:00",
            status=analyst_journal.STATUS_DONE,
            notes_seen=2, notes_processed=2, articles_created=1, articles_merged=1,
            db_path=self.db_path,
        )

    def test_empty_dashboard(self):
        data = dashboard.collect_dashboard(db_path=self.db_path)
        for key in ("stats", "projects", "queue", "recent", "reminders", "analyst_runs"):
            self.assertIn(key, data)
        html_text = dashboard.build_dashboard_html(db_path=self.db_path)
        self.assertIn("<!DOCTYPE html>", html_text)
        self.assertIn("KomovSecretarBot — админ-дашборд", html_text)
        self.assertIn("Сводка", html_text)
        self.assertIn("Проектов нет", html_text)
        self.assertIn("Активных напоминаний нет", html_text)
        self.assertIn("Запусков ещё не было", html_text)
        text = dashboard.build_dashboard_text(db_path=self.db_path)
        self.assertIn("📊 Дашборд", text)
        self.assertIn("Веб-версия", text)

    def test_dashboard_with_data_and_html_escaping(self):
        self._seed()
        knowledge.upsert_item(
            "k2", "kb-db", title="<script>alert(1)</script>", db_path=self.db_path
        )
        data = dashboard.collect_dashboard(db_path=self.db_path)
        self.assertEqual(data["stats"]["inbox_total"], 1)
        self.assertEqual(data["stats"]["tasks_total"], 1)
        self.assertEqual(data["stats"]["knowledge_total"], 2)
        self.assertEqual(data["stats"]["reminders_pending"], 1)
        self.assertEqual(len(data["projects"]), 1)
        self.assertEqual(data["projects"][0].project.name, "Работа")
        self.assertEqual(len(data["analyst_runs"]), 1)
        self.assertEqual(len(data["recent"]), 5)

        html_text = dashboard.build_dashboard_html(db_path=self.db_path)
        self.assertIn("Работа", html_text)
        self.assertIn("Проверить почту", html_text)
        self.assertIn("Отчёт по налогам", html_text)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html_text)
        self.assertNotIn("<script>alert(1)</script>", html_text)
        self.assertIn("Очередь обзора знаний", html_text)
        self.assertIn("Журнал «Аналитика»", html_text)

        text = dashboard.build_dashboard_text(db_path=self.db_path)
        self.assertIn("Inbox: 1 новых из 1", text)
        self.assertIn("Задачи: 1", text)
        self.assertIn("Знания: 2", text)
        self.assertIn("Проекты: 1 активных из 1", text)
        self.assertIn("Напоминаний в ожидании: 1", text)


class DashboardRouteTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db_path = Path(tmp.name) / "assistant.db"
        patcher = mock.patch.object(config, "DB_PATH", self.db_path)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = main.app.test_client()

    def test_route_open_when_no_token(self):
        with mock.patch.object(config, "DASHBOARD_TOKEN", None):
            response = self.client.get("/dashboard")
        self.assertEqual(response.status_code, 200)
        self.assertIn("KomovSecretarBot", response.get_data(as_text=True))

    def test_route_requires_token_when_set(self):
        with mock.patch.object(config, "DASHBOARD_TOKEN", "secret"):
            self.assertEqual(self.client.get("/dashboard").status_code, 403)
            self.assertEqual(self.client.get("/dashboard?token=bad").status_code, 403)
            ok = self.client.get("/dashboard?token=secret")
        self.assertEqual(ok.status_code, 200)
        self.assertIn("Сводка", ok.get_data(as_text=True))


class RecentTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db_path = Path(tmp.name) / "assistant.db"

    def test_empty_recent(self):
        self.assertEqual(recent.collect_recent(db_path=self.db_path), [])
        self.assertIn("пока нет", recent.format_recent([]))

    def test_collect_recent_orders_by_time(self):
        inbox.add_item(
            "Входящее сообщение", created_at="2026-12-29T10:00:00+00:00",
            db_path=self.db_path,
        )
        knowledge.upsert_item(
            "k1", "kb-db", title="Знание тест",
            last_edited_time="2026-12-29T11:00:00+00:00", db_path=self.db_path,
        )
        task_search.refresh_from_pages(
            [task_page("t1", "Задача тест", edited="2026-12-29T09:00:00.000Z")],
            "tasks-db", db_path=self.db_path,
        )
        operations.log_operation(
            operations.KIND_CREATE_TASKS,
            {"items": [{"page_id": "p1", "title": "Операция тест"}]},
            created_at="2026-12-29T08:00:00+00:00",
            db_path=self.db_path,
        )
        reminders.add_reminder(
            "Напоминание тест", "2030-01-01T09:00",
            created_at="2026-12-29T12:00:00+00:00", db_path=self.db_path,
        )

        entries = recent.collect_recent(limit=10, db_path=self.db_path)
        self.assertEqual(
            [entry.kind for entry in entries],
            ["reminder", "knowledge", "inbox", "task", "operation"],
        )
        self.assertEqual(entries[0].title, "Напоминание тест")
        self.assertIn("на 01.01.2030 09:00", entries[0].subtitle)

        text = recent.format_recent(entries)
        self.assertIn("Последние события (5)", text)
        self.assertIn("Напоминание тест", text)
        self.assertIn("Знание тест", text)
        self.assertIn("Входящее сообщение", text)
        self.assertIn("Задача тест", text)
        self.assertIn("Операция тест", text)
        self.assertIn("29.12.2026", text)

        limited = recent.collect_recent(limit=2, db_path=self.db_path)
        self.assertEqual([entry.kind for entry in limited], ["reminder", "knowledge"])
        self.assertEqual(recent.collect_recent(limit=0, db_path=self.db_path), [])


class FinderTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db_path = Path(tmp.name) / "assistant.db"
        for patcher in (
            mock.patch.object(config, "NOTION_DB_ID", "tasks-db"),
            mock.patch.object(config, "KNOWLEDGE_DB_ID", "kb-db"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        search_index.index_document(
            "k1", "kb-db", title="Отель в Сочи",
            body="Бронировали отель Море за 12000 рублей за ночь.",
            url="https://notion.so/k1", db_path=self.db_path,
        )
        task_search.refresh_from_pages(
            [
                task_page("t1", "Забронировать отель", project="Отпуск", due="2026-12-31"),
                task_page("t2", "Купить краску", project="Ремонт"),
            ],
            "tasks-db", db_path=self.db_path,
        )
        search_index.index_document(
            "t1", "tasks-db", title="Забронировать отель",
            body="Забронировать отель на выходные", url="https://notion.so/t1",
            db_path=self.db_path,
        )

    def test_find_all_merges_knowledge_and_tasks(self):
        results = finder.find_all("отель", db_path=self.db_path)
        ids = {result.page_id for result in results}
        self.assertIn("k1", ids)
        self.assertIn("t1", ids)
        by_id = {result.page_id: result for result in results}
        self.assertEqual(by_id["k1"].kind, "knowledge")
        self.assertEqual(by_id["k1"].url, "https://notion.so/k1")
        self.assertEqual(by_id["t1"].kind, "task")
        self.assertEqual(len(ids), len(results))  # без дублей
        self.assertEqual(len(finder.find_all("отель", limit=1, db_path=self.db_path)), 1)

    def test_find_all_falls_back_to_task_index(self):
        results = finder.find_all("Ремонт", db_path=self.db_path)
        self.assertTrue(any(result.page_id == "t2" for result in results))
        task = next(result for result in results if result.page_id == "t2")
        self.assertEqual(task.kind, "task")
        self.assertIn("Ремонт", task.snippet)

    def test_find_formatting_and_empty(self):
        self.assertEqual(finder.find_all("   ", db_path=self.db_path), [])
        results = finder.find_all("отель", db_path=self.db_path)
        text = finder.format_find_results("отель", results)
        self.assertIn("Найдено по запросу «отель»", text)
        self.assertIn("Отель в Сочи", text)
        self.assertIn("https://notion.so/k1", text)
        self.assertIn("Знание:", text)
        self.assertIn("Задача:", text)
        empty = finder.format_find_results("марс", [])
        self.assertIn("ничего не найдено", empty)


class AdminFlowTests(unittest.IsolatedAsyncioTestCase):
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
            bot=types.SimpleNamespace(send_message=mock.AsyncMock()),
            args=[],
        )

    def _update(self, user_id=123):
        return types.SimpleNamespace(
            effective_user=types.SimpleNamespace(id=user_id),
            effective_chat=types.SimpleNamespace(id=user_id),
        )

    def _sent_texts(self):
        return [call.kwargs["text"] for call in self.context.bot.send_message.await_args_list]

    async def test_cmd_dashboard_and_denied(self):
        await main.cmd_dashboard(self._update(), self.context)
        self.assertIn("📊 Дашборд", self._sent_texts()[-1])

        self.context.bot.send_message.reset_mock()
        await main.cmd_dashboard(self._update(user_id=999), self.context)
        self.context.bot.send_message.assert_not_awaited()

    async def test_cmd_recent(self):
        await main.cmd_recent(self._update(), self.context)
        self.assertIn("пока нет", self._sent_texts()[-1])

        inbox.add_item("мысль", db_path=self.db_path)
        self.context.args = ["5"]
        await main.cmd_recent(self._update(), self.context)
        self.assertIn("мысль", self._sent_texts()[-1])

        self.context.args = ["abc"]
        await main.cmd_recent(self._update(), self.context)
        self.assertIn("Использование", self._sent_texts()[-1])

    async def test_cmd_find(self):
        self.context.args = []
        await main.cmd_find(self._update(), self.context)
        self.assertIn("Использование", self._sent_texts()[-1])

        results = [
            finder.FindResult("k1", "Отель в Сочи", "knowledge", "https://notion.so/k1", "текст"),
            finder.FindResult("t1", "Задача", "task", None, ""),
        ]
        self.context.args = ["отель"]
        with mock.patch.object(main.finder, "find_all", return_value=results) as find:
            await main.cmd_find(self._update(), self.context)
        find.assert_called_once_with("отель")
        text = self._sent_texts()[-1]
        self.assertIn("Найдено по запросу «отель»", text)
        self.assertIn("Отель в Сочи", text)

        with mock.patch.object(main.finder, "find_all", return_value=[]):
            await main.cmd_find(self._update(), self.context)
        self.assertIn("ничего не найдено", self._sent_texts()[-1])

    async def test_cmd_undo_list_index_and_errors(self):
        first = operations.log_operation(
            operations.KIND_CREATE_TASKS,
            {"items": [{"page_id": "p1", "title": "Первая операция"}]},
            created_at="2026-12-29T10:00:00+00:00",
            db_path=self.db_path,
        )
        second = operations.log_operation(
            operations.KIND_CREATE_TASKS,
            {"items": [{"page_id": "p2", "title": "Вторая операция"}]},
            created_at="2026-12-29T11:00:00+00:00",
            db_path=self.db_path,
        )
        self.context.args = ["list"]
        await main.cmd_undo(self._update(), self.context)
        listing = self._sent_texts()[-1]
        self.assertIn("Последние операции", listing)
        self.assertIn("Вторая операция", listing)
        self.assertIn("Первая операция", listing)

        self.context.args = ["2"]
        with mock.patch.object(main.notion, "archive_page") as archive:
            await main.cmd_undo(self._update(), self.context)
        archive.assert_called_once_with("p1")
        self.assertEqual(
            operations.get_operation(first.id, db_path=self.db_path).status,
            operations.STATUS_UNDONE,
        )
        self.assertEqual(
            operations.get_operation(second.id, db_path=self.db_path).status,
            operations.STATUS_DONE,
        )
        self.assertIn("Отменено", self._sent_texts()[-1])

        self.context.args = ["abc"]
        await main.cmd_undo(self._update(), self.context)
        self.assertIn("Использование", self._sent_texts()[-1])

        self.context.args = ["99"]
        await main.cmd_undo(self._update(), self.context)
        self.assertIn("№99 нет", self._sent_texts()[-1])

        self.context.args = ["list"]
        await main.cmd_undo(self._update(), self.context)
        self.assertIn("Вторая операция", self._sent_texts()[-1])
        self.assertNotIn("Первая операция", self._sent_texts()[-1])


if __name__ == "__main__":
    unittest.main()
