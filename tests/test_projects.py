"""Тесты 4.1: проекты — сущность, привязка задач и заметок, обзор."""
import tempfile
import types
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

import config
import main
from core import knowledge, projects, search_sync, storage, task_search, triage
from services import notion


def task_page(
    page_id,
    title,
    *,
    status="Not started",
    due=None,
    project=None,
    archived=False,
    tags=("дом",),
    category="Работа",
):
    properties = {
        "Задача": {"type": "title", "title": [{"plain_text": title}]},
        "Статус": {"type": "status", "status": {"name": status}},
        "Категория": {"type": "select", "select": {"name": category}},
        "Теги": {"type": "multi_select", "multi_select": [{"name": t} for t in tags]},
        "Дата": {"type": "date", "date": {"start": due} if due else None},
    }
    if project:
        properties["Проект"] = {"type": "select", "select": {"name": project}}
    return {
        "id": page_id,
        "url": f"https://notion.so/{page_id}",
        "last_edited_time": "2026-12-29T10:00:00.000Z",
        "archived": archived,
        "properties": properties,
    }


class ProjectsBase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db_path = Path(tmp.name) / "assistant.db"

    def _tasks(self, pages, database_id="tasks-db"):
        task_search.refresh_from_pages(pages, database_id, db_path=self.db_path)

    def _knowledge(self, page_id, title, *, project=None, status=knowledge.STATUS_ACTUAL):
        knowledge.upsert_item(
            page_id,
            "kb-db",
            title=title,
            status=status,
            project=project,
            db_path=self.db_path,
        )


class ProjectMigrationTests(ProjectsBase):
    def test_migration_v9_creates_projects_table(self):
        storage.init_db(self.db_path)
        with storage.connect(self.db_path) as conn:
            names = {
                row["name"]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
            version = conn.execute("PRAGMA user_version").fetchone()[0]
        self.assertGreaterEqual(version, 9)
        self.assertEqual(version, storage.MIGRATIONS[-1][0])
        self.assertIn("projects", names)


class ProjectEntityTests(ProjectsBase):
    def test_normalizers(self):
        self.assertEqual(projects.normalize_name("  Ремонт   квартиры "), "Ремонт квартиры")
        self.assertEqual(projects.name_key(" Ремонт "), "ремонт")
        self.assertEqual(projects.resolve_status("активен"), projects.STATUS_ACTIVE)
        self.assertEqual(projects.resolve_status("Архив"), projects.STATUS_ARCHIVED)
        self.assertIsNone(projects.resolve_status("непонятно"))
        self.assertEqual(projects.normalize_status("непонятно"), projects.STATUS_ACTIVE)

    def test_create_get_and_duplicate(self):
        project = projects.create_project(
            "  Ремонт  ", description="Квартира", db_path=self.db_path
        )
        self.assertEqual(project.name, "Ремонт")
        self.assertEqual(project.name_key, "ремонт")
        self.assertEqual(project.description, "Квартира")
        self.assertEqual(project.status, projects.STATUS_ACTIVE)

        self.assertEqual(projects.get_project("ремонт", db_path=self.db_path).id, project.id)
        self.assertEqual(projects.get_project(project.id, db_path=self.db_path).id, project.id)
        self.assertIsNone(projects.get_project("нет-такого", db_path=self.db_path))

        with self.assertRaises(ValueError):
            projects.create_project("РЕМОНТ", db_path=self.db_path)
        with self.assertRaises(ValueError):
            projects.create_project("   ", db_path=self.db_path)
        with self.assertRaises(ValueError):
            projects.create_project("Отпуск", status="непонятно", db_path=self.db_path)

    def test_ensure_project_is_idempotent(self):
        first = projects.ensure_project("1С", db_path=self.db_path)
        second = projects.ensure_project(" 1с ", db_path=self.db_path)
        self.assertEqual(first.id, second.id)
        self.assertEqual(projects.list_projects(db_path=self.db_path), [second])
        updated = projects.ensure_project("1С", description="Учёт", db_path=self.db_path)
        self.assertEqual(updated.description, "Учёт")
        with self.assertRaises(ValueError):
            projects.ensure_project("   ", db_path=self.db_path)

    def test_update_rename_status_description(self):
        project = projects.create_project("Ремонт", db_path=self.db_path)
        projects.create_project("Отпуск", db_path=self.db_path)

        updated = projects.update_project(
            project.id, name="Ремонт квартиры", description="Спальня", status="пауза",
            db_path=self.db_path,
        )
        self.assertEqual(updated.name, "Ремонт квартиры")
        self.assertEqual(updated.description, "Спальня")
        self.assertEqual(updated.status, projects.STATUS_PAUSED)

        cleared = projects.update_project(project.id, description=None, db_path=self.db_path)
        self.assertIsNone(cleared.description)

        with self.assertRaises(ValueError):
            projects.update_project(project.id, name="отпуск", db_path=self.db_path)
        with self.assertRaises(ValueError):
            projects.update_project(project.id, status="непонятно", db_path=self.db_path)
        self.assertIsNone(projects.update_project("missing", name="X", db_path=self.db_path))

        done = projects.set_status("ремонт квартиры", "завершён", db_path=self.db_path)
        self.assertEqual(done.status, projects.STATUS_DONE)

    def test_list_projects_order_and_status_filter(self):
        projects.create_project("Бета", status="archived", db_path=self.db_path)
        projects.create_project("Альфа", db_path=self.db_path)
        projects.create_project("Гамма", status="paused", db_path=self.db_path)
        projects.create_project("Дельта", status="done", db_path=self.db_path)
        names = [p.name for p in projects.list_projects(db_path=self.db_path)]
        self.assertEqual(names, ["Альфа", "Гамма", "Дельта", "Бета"])
        self.assertEqual(
            [p.name for p in projects.list_projects(status="пауза", db_path=self.db_path)],
            ["Гамма"],
        )
        self.assertEqual(
            projects.list_projects(status="непонятно", db_path=self.db_path), []
        )


class ProjectSyncTests(ProjectsBase):
    def test_sync_from_index_registers_projects_from_tasks_and_knowledge(self):
        self._tasks([
            task_page("t1", "Купить краску", project="Ремонт"),
            task_page("t2", "Забронировать отель", project=" Отпуск "),
            task_page("t3", "Без проекта"),
        ])
        self._knowledge("k1", "Смета на ремонт", project="Ремонт")
        self._knowledge("k2", "Чек-лист отпуска", project="Отпуск")
        self._knowledge("k3", "Старая статья", project="Секрет", status=knowledge.STATUS_ARCHIVED)

        created = projects.sync_from_index(db_path=self.db_path)
        self.assertEqual(sorted(p.name for p in created), ["Отпуск", "Ремонт"])
        self.assertIsNotNone(projects.get_project("Ремонт", db_path=self.db_path))
        self.assertIsNotNone(projects.get_project("Отпуск", db_path=self.db_path))
        self.assertIsNone(projects.get_project("Секрет", db_path=self.db_path))
        self.assertEqual(projects.sync_from_index(db_path=self.db_path), [])

    def test_get_project_auto_syncs_new_index_entries(self):
        self.assertEqual(projects.list_projects(db_path=self.db_path), [])
        self._tasks([task_page("t1", "Сдать отчёт", project="1С")])
        found = projects.get_project("1С", db_path=self.db_path)
        self.assertIsNotNone(found)
        self.assertEqual(found.name, "1С")

    def test_sync_database_updates_projects(self):
        pages = [task_page("t1", "Купить краску", project="Ремонт")]
        with mock.patch.object(search_sync.config, "NOTION_DB_ID", "tasks-db"), \
             mock.patch.object(search_sync.config, "KNOWLEDGE_DB_ID", None), \
             mock.patch.object(search_sync.notion, "query_database", return_value=pages), \
             mock.patch.object(search_sync.notion, "get_page_content", return_value="Купить краску"):
            search_sync.sync_database("tasks-db", db_path=self.db_path)
        self.assertIsNotNone(projects.get_project("Ремонт", db_path=self.db_path))


class ProjectOverviewTests(ProjectsBase):
    def _seed(self):
        today = date.fromisoformat(config.today_str())
        future = (today + timedelta(days=3)).isoformat()
        later = (today + timedelta(days=10)).isoformat()
        past = (today - timedelta(days=2)).isoformat()
        self._tasks([
            task_page("t1", "Поклеить обои", due=future, project="Ремонт"),
            task_page("t2", "Купить краску", due=past, project="Ремонт"),
            task_page("t3", "Заказать мебель", due=later, project="Ремонт"),
            task_page("t4", "Старая задача", status="Done", project="Ремонт"),
            task_page("t5", "Архивная задача", status="Archived", project="Ремонт"),
            task_page("t6", "Другое дело", project="Отпуск"),
        ])
        self._knowledge("k1", "Смета на ремонт", project="Ремонт")
        self._knowledge("k2", "Идеи для спальни", project="Ремонт")
        self._knowledge("k3", "Архивная статья", project="Ремонт",
                        status=knowledge.STATUS_ARCHIVED)
        return today, future, past

    def test_overview_counts_and_lists(self):
        today, future, past = self._seed()
        overview = projects.get_overview("ремонт", db_path=self.db_path)
        self.assertIsNotNone(overview)
        summary = overview.summary
        self.assertEqual(summary.active_tasks, 3)
        self.assertEqual(summary.total_tasks, 5)
        self.assertEqual(summary.done_tasks, 1)
        self.assertEqual(summary.overdue_tasks, 1)
        self.assertEqual(summary.knowledge_count, 2)
        self.assertEqual(summary.next_due, future)
        self.assertEqual(
            {task.title for task in overview.tasks},
            {"Поклеить обои", "Купить краску", "Заказать мебель"},
        )
        self.assertEqual({item.title for item in overview.knowledge},
                         {"Смета на ремонт", "Идеи для спальни"})
        self.assertIsNone(projects.get_overview("нет-такого", db_path=self.db_path))

    def test_list_summaries_excludes_archived_by_default(self):
        self._seed()
        projects.create_project("Архивный", status="archived", db_path=self.db_path)
        summaries = projects.list_summaries(db_path=self.db_path)
        self.assertEqual({s.project.name for s in summaries}, {"Ремонт", "Отпуск"})
        with_archived = projects.list_summaries(include_archived=True, db_path=self.db_path)
        self.assertEqual(
            {s.project.name for s in with_archived}, {"Ремонт", "Отпуск", "Архивный"}
        )

    def test_formatting(self):
        empty = projects.format_projects_list([])
        self.assertIn("Проектов пока нет", empty)
        self.assertIn("/projects add", empty)

        today, future, past = self._seed()
        summaries = projects.list_summaries(db_path=self.db_path)
        text = projects.format_projects_list(summaries)
        self.assertIn("Проекты (2)", text)
        self.assertIn("Ремонт [Активен]", text)
        self.assertIn("активных задач: 3", text)
        self.assertIn("просрочено: 1", text)
        self.assertIn(f"ближайший срок: {future}", text)

        overview = projects.get_overview("Ремонт", db_path=self.db_path)
        card = projects.format_project_card(overview)
        self.assertIn("📁 Ремонт [Активен]", card)
        self.assertIn("Поклеить обои", card)
        self.assertIn("Просрочено: 1", card)
        self.assertIn("Смета на ремонт", card)
        self.assertIn("Активных задач нет", projects.format_project_card(
            projects.get_overview(
                projects.create_project("Пустой", db_path=self.db_path).name,
                db_path=self.db_path,
            )
        ))


class NotionCreateTaskProjectTests(unittest.TestCase):
    def test_create_task_writes_project_select_when_set(self):
        captured = {}

        def fake_request(method, path, payload=None, params=None):
            captured["payload"] = payload
            return {"id": "new-page", "url": "https://notion.so/new-page"}

        with mock.patch.object(notion.config, "NOTION_DB_ID", "db-id"), \
             mock.patch.object(notion, "_request", side_effect=fake_request):
            notion.create_task("Сдать отчёт", category="Работа", project="1С")
        props = captured["payload"]["properties"]
        self.assertEqual(props["Проект"]["select"]["name"], "1С")

        with mock.patch.object(notion.config, "NOTION_DB_ID", "db-id"), \
             mock.patch.object(notion, "_request", side_effect=fake_request):
            notion.create_task("Без проекта")
        self.assertNotIn("Проект", captured["payload"]["properties"])


class ProjectFlowTests(unittest.IsolatedAsyncioTestCase):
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

    async def test_write_triage_item_passes_project_and_registers_it(self):
        item = triage.TriageItem(
            kind=triage.KIND_TASK,
            title="Сдать отчёт",
            details="Сдать отчёт в 1С",
            date=None,
            category="Работа",
            tags=("работа",),
            project="1С",
            links=(),
            confidence=0.9,
        )
        with mock.patch.object(
            main.notion, "create_task", return_value={"id": "p1", "url": "https://notion.so/p1"}
        ) as create_task:
            entry = await main._write_triage_item(item)
        self.assertEqual(create_task.call_args.kwargs.get("project"), "1С")
        self.assertEqual(entry["page_id"], "p1")
        self.assertIsNotNone(projects.get_project("1С", db_path=self.db_path))

    async def test_write_triage_item_without_project(self):
        item = triage.TriageItem(
            kind=triage.KIND_TASK,
            title="Купить хлеб",
            details="Купить хлеб",
            date=None,
            category="Покупки",
            tags=("дом",),
            project=None,
            links=(),
            confidence=0.9,
        )
        with mock.patch.object(
            main.notion, "create_task", return_value={"id": "p1", "url": "https://notion.so/p1"}
        ) as create_task:
            await main._write_triage_item(item)
        self.assertIsNone(create_task.call_args.kwargs.get("project"))
        self.assertEqual(projects.list_projects(db_path=self.db_path), [])

    async def test_cmd_projects_empty_and_add(self):
        await main.cmd_projects(self._update(), self.context)
        self.assertIn("Проектов пока нет", self._sent_texts()[-1])

        self.context.args = ["add", "Ремонт", "квартиры"]
        await main.cmd_projects(self._update(), self.context)
        self.assertIn("Проект создан: Ремонт квартиры", self._sent_texts()[-1])

        self.context.args = ["add", "ремонт квартиры"]
        await main.cmd_projects(self._update(), self.context)
        self.assertIn("уже существует", self._sent_texts()[-1])

        self.context.args = ["add"]
        await main.cmd_projects(self._update(), self.context)
        self.assertIn("Использование", self._sent_texts()[-1])

    async def test_cmd_projects_shows_overview(self):
        projects.create_project("Ремонт", db_path=self.db_path)
        task_search.refresh_from_pages(
            [task_page("t1", "Купить краску", project="Ремонт")],
            "tasks-db",
            db_path=self.db_path,
        )
        await main.cmd_projects(self._update(), self.context)
        text = self._sent_texts()[-1]
        self.assertIn("Ремонт", text)
        self.assertIn("активных задач: 1", text)

    async def test_cmd_projects_denied(self):
        self.context.args = ["add", "Секрет"]
        await main.cmd_projects(self._update(user_id=999), self.context)
        self.context.bot.send_message.assert_not_awaited()
        self.assertEqual(projects.list_projects(db_path=self.db_path), [])

    async def test_cmd_project_card_and_errors(self):
        projects.create_project("Ремонт", db_path=self.db_path)
        task_search.refresh_from_pages(
            [task_page("t1", "Поклеить обои", project="Ремонт")],
            "tasks-db",
            db_path=self.db_path,
        )
        self.context.args = ["Ремонт"]
        await main.cmd_project(self._update(), self.context)
        text = self._sent_texts()[-1]
        self.assertIn("📁 Ремонт", text)
        self.assertIn("Поклеить обои", text)

        self.context.args = []
        await main.cmd_project(self._update(), self.context)
        self.assertIn("Использование", self._sent_texts()[-1])

        self.context.args = ["Несуществующий"]
        await main.cmd_project(self._update(), self.context)
        self.assertIn("не найден", self._sent_texts()[-1])

    async def test_projects_keyboard_button_calls_cmd_projects(self):
        update = types.SimpleNamespace(
            message=types.SimpleNamespace(
                text="📁 Проекты", forward_origin=None, forward_date=None
            ),
            effective_user=types.SimpleNamespace(id=123),
            effective_chat=types.SimpleNamespace(id=123),
        )
        with mock.patch.object(main, "cmd_projects", new=mock.AsyncMock()) as cmd:
            await main.handle_text(update, self.context)
        cmd.assert_awaited_once_with(update, self.context)


if __name__ == "__main__":
    unittest.main()
