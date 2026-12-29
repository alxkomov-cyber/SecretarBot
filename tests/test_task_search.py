"""Тесты 2.4: структурированный индекс задач, фильтры и ветка «планы»."""
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

import config
import main
from core import search_sync, task_search


def task_page(
    page_id,
    title,
    *,
    status="Not started",
    tags=("дом",),
    due=None,
    project=None,
    category="Работа",
    archived=False,
    url=None,
    edited="2026-12-29T10:00:00.000Z",
):
    properties = {
        "Задача": {"type": "title", "title": [{"plain_text": title}]},
        "Статус": {"type": "status", "status": {"name": status}},
        "Категория": {"type": "select", "select": {"name": category}},
        "Теги": {"type": "multi_select", "multi_select": [{"name": tag} for tag in tags]},
        "Дата": {"type": "date", "date": {"start": due} if due else None},
    }
    if project:
        properties["Проект"] = {"type": "select", "select": {"name": project}}
    return {
        "id": page_id,
        "url": url or f"https://notion.so/{page_id}",
        "last_edited_time": edited,
        "archived": archived,
        "properties": properties,
    }


class TaskSearchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db_path = Path(tmp.name) / "assistant.db"

    def _load(self, pages, database_id="tasks-db"):
        return task_search.refresh_from_pages(pages, database_id, db_path=self.db_path)

    def test_refresh_parses_fields(self):
        self._load([
            task_page(
                "t1",
                "Купить молоко",
                status="In progress",
                tags=("дом", "покупки"),
                due="2026-12-30",
                project="Дом",
            ),
        ])
        tasks = task_search.search_tasks(db_path=self.db_path)
        self.assertEqual(len(tasks), 1)
        task = tasks[0]
        self.assertEqual(task.page_id, "t1")
        self.assertEqual(task.title, "Купить молоко")
        self.assertEqual(task.status, "In progress")
        self.assertEqual(task.category, "Работа")
        self.assertEqual(task.tags, ("дом", "покупки"))
        self.assertEqual(task.project, "Дом")
        self.assertEqual(task.due_date, "2026-12-30")
        self.assertEqual(task.url, "https://notion.so/t1")
        self.assertEqual(task_search.count_tasks(db_path=self.db_path), 1)

    def test_default_excludes_done_and_archived(self):
        self._load([
            task_page("t1", "Активная", status="Not started"),
            task_page("t2", "В работе", status="In progress"),
            task_page("t3", "Сделанная", status="Done"),
            task_page("t4", "Архивная", status="Archived"),
        ])
        titles = [task.title for task in task_search.search_tasks(db_path=self.db_path)]
        self.assertEqual(sorted(titles), ["Активная", "В работе"])
        all_titles = [
            task.title
            for task in task_search.search_tasks(include_done=True, db_path=self.db_path)
        ]
        self.assertEqual(len(all_titles), 4)

    def test_status_filter(self):
        self._load([
            task_page("t1", "A", status="Not started"),
            task_page("t2", "B", status="In progress"),
        ])
        tasks = task_search.search_tasks(status="In progress", db_path=self.db_path)
        self.assertEqual([task.page_id for task in tasks], ["t2"])

    def test_tags_filter_requires_all_tags_case_insensitive(self):
        self._load([
            task_page("t1", "A", tags=("дом", "работа")),
            task_page("t2", "B", tags=("дом",)),
            task_page("t3", "C", tags=("работа",)),
        ])
        tasks = task_search.search_tasks(tags=["Дом", "Работа"], db_path=self.db_path)
        self.assertEqual([task.page_id for task in tasks], ["t1"])

    def test_project_filter_case_insensitive(self):
        self._load([
            task_page("t1", "A", project="Ремонт"),
            task_page("t2", "B", project="Отпуск"),
            task_page("t3", "C"),
        ])
        tasks = task_search.search_tasks(project="ремонт", db_path=self.db_path)
        self.assertEqual([task.page_id for task in tasks], ["t1"])

    def test_due_date_range_is_inclusive_and_excludes_undated(self):
        self._load([
            task_page("t1", "До", due="2026-12-01"),
            task_page("t2", "Граница", due="2026-12-10"),
            task_page("t3", "Внутри", due="2026-12-15"),
            task_page("t4", "После", due="2026-12-31"),
            task_page("t5", "Без даты"),
        ])
        tasks = task_search.search_tasks(
            due_after="2026-12-10", due_before="2026-12-15", db_path=self.db_path
        )
        self.assertEqual([task.page_id for task in tasks], ["t2", "t3"])

    def test_query_filter_by_title_project_and_tags(self):
        self._load([
            task_page("t1", "Купить молоко", tags=("дом",)),
            task_page("t2", "Позвонить маме", tags=("личное",)),
            task_page("t3", "Сдать отчёт", project="Квартальный отчёт", tags=("работа",)),
        ])
        self.assertEqual(
            [t.page_id for t in task_search.search_tasks(query="молоко", db_path=self.db_path)],
            ["t1"],
        )
        self.assertEqual(
            [t.page_id for t in task_search.search_tasks(query="квартальный", db_path=self.db_path)],
            ["t3"],
        )
        self.assertEqual(
            [t.page_id for t in task_search.search_tasks(query="личное", db_path=self.db_path)],
            ["t2"],
        )
        self.assertEqual(
            task_search.search_tasks(query="молоко отчёт", db_path=self.db_path), []
        )

    def test_sorted_by_due_date_nulls_last(self):
        self._load([
            task_page("t1", "Без даты"),
            task_page("t2", "Позже", due="2026-12-20"),
            task_page("t3", "Раньше", due="2026-12-10"),
        ])
        tasks = task_search.search_tasks(db_path=self.db_path)
        self.assertEqual([task.page_id for task in tasks], ["t3", "t2", "t1"])

    def test_limit(self):
        self._load([task_page(f"t{i}", f"Задача {i}") for i in range(5)])
        self.assertEqual(len(task_search.search_tasks(limit=2, db_path=self.db_path)), 2)
        self.assertEqual(task_search.search_tasks(limit=0, db_path=self.db_path), [])

    def test_refresh_removes_disappeared_and_archived(self):
        self._load([task_page("t1", "A"), task_page("t2", "B")])
        self._load([task_page("t1", "A"), task_page("t2", "B", archived=True)])
        self.assertEqual(
            [task.page_id for task in task_search.search_tasks(db_path=self.db_path)], ["t1"]
        )

    def test_sync_database_updates_task_index(self):
        pages = [task_page("t1", "Купить молоко", status="In progress")]
        with mock.patch.object(search_sync.config, "NOTION_DB_ID", "tasks-db"), \
             mock.patch.object(search_sync.notion, "query_database", return_value=pages), \
             mock.patch.object(search_sync.notion, "get_page_content", return_value="Купить молоко"):
            search_sync.sync_database("tasks-db", db_path=self.db_path)
        tasks = task_search.search_tasks(db_path=self.db_path)
        self.assertEqual([task.title for task in tasks], ["Купить молоко"])
        self.assertEqual(tasks[0].status, "In progress")


class TaskSearchFlowTests(unittest.IsolatedAsyncioTestCase):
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
        task_search.refresh_from_pages(
            [
                task_page("t1", "Купить молоко", status="Not started", due="2026-12-30", project="Дом"),
                task_page("t2", "Сдать отчет", status="In progress", due="2026-12-31", project="Работа"),
                task_page("t3", "Старая задача", status="Done", due="2026-12-30"),
                task_page("t4", "Архивная задача", status="Archived", due="2026-12-30"),
            ],
            "tasks-db",
            db_path=self.db_path,
        )
        self.context = types.SimpleNamespace(
            bot=types.SimpleNamespace(
                send_message=mock.AsyncMock(return_value=types.SimpleNamespace(message_id=7)),
                edit_message_text=mock.AsyncMock(),
            )
        )

    def _voice_update(self):
        return types.SimpleNamespace(
            message=types.SimpleNamespace(voice=types.SimpleNamespace(file_id="f1")),
            effective_user=types.SimpleNamespace(id=123),
            effective_chat=types.SimpleNamespace(id=123),
        )

    async def test_plans_show_active_tasks_and_hide_done_archived(self):
        llm_resp = {"intent": "search_calendar", "due_after": None, "due_before": None}
        with mock.patch.object(
            main.voice, "transcribe_voice", new=mock.AsyncMock(return_value="Какие планы?")
        ), mock.patch.object(main.llm, "analyze_text", return_value=llm_resp), \
             mock.patch.object(main.notion, "search_advanced") as legacy_search:
            await main.handle_voice(self._voice_update(), self.context)

        legacy_search.assert_not_called()
        shown = self.context.bot.edit_message_text.await_args.kwargs["text"]
        self.assertIn("Купить молоко", shown)
        self.assertIn("Сдать отчет", shown)
        self.assertIn("30.12", shown)
        self.assertNotIn("Старая задача", shown)
        self.assertNotIn("Архивная задача", shown)

    async def test_plans_apply_filters_from_llm(self):
        llm_resp = {
            "intent": "search_calendar",
            "project": "Работа",
            "status": None,
            "tags": None,
            "due_after": None,
            "due_before": None,
        }
        with mock.patch.object(
            main.voice, "transcribe_voice", new=mock.AsyncMock(return_value="Что по работе?")
        ), mock.patch.object(main.llm, "analyze_text", return_value=llm_resp):
            await main.handle_voice(self._voice_update(), self.context)

        shown = self.context.bot.edit_message_text.await_args.kwargs["text"]
        self.assertIn("Сдать отчет", shown)
        self.assertNotIn("Купить молоко", shown)

    async def test_no_plans_message(self):
        llm_resp = {"intent": "search_calendar", "project": "Несуществующий"}
        with mock.patch.object(
            main.voice, "transcribe_voice", new=mock.AsyncMock(return_value="Что по проекту?")
        ), mock.patch.object(main.llm, "analyze_text", return_value=llm_resp):
            await main.handle_voice(self._voice_update(), self.context)

        shown = self.context.bot.edit_message_text.await_args.kwargs["text"]
        self.assertEqual(shown, "📅 Планов нет.")


if __name__ == "__main__":
    unittest.main()
