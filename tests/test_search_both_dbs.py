"""Тесты 2.5: поиск по обеим БД (задачи + знания) и по телу страниц."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from core import hybrid_search, qa, search_index, search_sync, task_search
from services import notion


def _page(page_id, title, *, edited="2026-12-29T10:00:00.000Z"):
    return {
        "id": page_id,
        "url": f"https://notion.so/{page_id}",
        "last_edited_time": edited,
        "archived": False,
        "properties": {"Задача": {"type": "title", "title": [{"plain_text": title}]}},
    }


class BothDatabasesSearchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db_path = Path(tmp.name) / "assistant.db"

    def _sync_both(self):
        task_pages = [_page("task1", "Купить молоко")]
        knowledge_pages = [_page("note1", "Рецепт борща")]

        def fake_query(database_id, payload=None):
            if database_id == "tasks-db":
                return task_pages
            if database_id == "kb-db":
                return knowledge_pages
            return []

        bodies = {
            "task1": "Купить молоко и хлеб в магазине у дома",
            "note1": (
                "Рецепт борща: свекла, капуста, картофель. Варить сорок минут. "
                "Подавать со сметаной и молоком."
            ),
        }
        with mock.patch.object(search_sync.config, "NOTION_DB_ID", "tasks-db"), \
             mock.patch.object(search_sync.config, "KNOWLEDGE_DB_ID", "kb-db"), \
             mock.patch.object(notion, "query_database", side_effect=fake_query), \
             mock.patch.object(
                 notion, "get_page_content", side_effect=lambda page_id: bodies.get(page_id, "")
             ):
            return search_sync.sync_all(db_path=self.db_path)

    def test_sync_all_indexes_both_databases(self):
        results = self._sync_both()
        self.assertEqual([r.database_id for r in results], ["tasks-db", "kb-db"])
        self.assertTrue(all(r.ok for r in results))
        self.assertEqual(
            search_index.count_documents(database_id="tasks-db", db_path=self.db_path), 1
        )
        self.assertEqual(
            search_index.count_documents(database_id="kb-db", db_path=self.db_path), 1
        )
        self.assertEqual(
            [t.page_id for t in task_search.search_tasks(db_path=self.db_path)], ["task1"]
        )

    def test_search_by_body_of_task_page(self):
        self._sync_both()
        # «хлеб» есть только в теле задачи, не в заголовке и не в свойствах.
        hits = hybrid_search.hybrid_search("хлеб", db_path=self.db_path)
        self.assertEqual([(h.page_id, h.database_id) for h in hits], [("task1", "tasks-db")])

    def test_search_by_body_of_knowledge_page(self):
        self._sync_both()
        # «свекла» есть только в теле заметки базы знаний.
        hits = hybrid_search.hybrid_search("свекла", db_path=self.db_path)
        self.assertEqual([(h.page_id, h.database_id) for h in hits], [("note1", "kb-db")])

    def test_search_without_filter_covers_both_databases(self):
        self._sync_both()
        # «молоко»/«молоком» встречается и в задаче, и в заметке — без фильтра видим обе БД.
        hits = hybrid_search.hybrid_search("молоко", db_path=self.db_path)
        self.assertEqual({h.database_id for h in hits}, {"tasks-db", "kb-db"})
        self.assertEqual({h.page_id for h in hits}, {"task1", "note1"})

    def test_database_filter_limits_results(self):
        self._sync_both()
        only_kb = hybrid_search.hybrid_search("молоко", database_id="kb-db", db_path=self.db_path)
        self.assertEqual([h.page_id for h in only_kb], ["note1"])
        only_tasks = hybrid_search.hybrid_search(
            "молоко", database_id="tasks-db", db_path=self.db_path
        )
        self.assertEqual([h.page_id for h in only_tasks], ["task1"])

    def test_qa_draws_from_both_databases(self):
        self._sync_both()
        seen = {}

        def fake_answer(query, context):
            seen["context"] = context
            return "Варить сорок минут [1]."

        answer = qa.answer_question("рецепт борща", db_path=self.db_path, answer_fn=fake_answer)
        self.assertTrue(answer.found)
        self.assertEqual(answer.sources[0].page_id, "note1")
        self.assertEqual(answer.sources[0].url, "https://notion.so/note1")
        self.assertIn("сорок минут", seen["context"])
        self.assertIn("[1] Рецепт борща", seen["context"])


if __name__ == "__main__":
    unittest.main()
