"""Тесты 2.1: FTS5-индекс и синхронизация из Notion."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from core import search_index, search_sync, storage
from services import notion


class SearchIndexTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db_path = Path(tmp.name) / "assistant.db"

    def _index(
        self,
        page_id="p1",
        database_id="tasks",
        title="Купить молоко",
        body="Купить молоко и хлеб завтра утром",
        meta="Покупки дом",
        last_edited="2026-12-29T10:00:00.000Z",
    ):
        return search_index.index_document(
            page_id,
            database_id,
            title=title,
            body=body,
            meta_text=meta,
            url=f"https://notion.so/{page_id}",
            last_edited_time=last_edited,
            db_path=self.db_path,
        )

    def test_schema_has_search_tables(self):
        storage.init_db(self.db_path)
        with storage.connect(self.db_path) as conn:
            names = {
                row["name"]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type IN ('table', 'view')"
                )
            }
            version = conn.execute("PRAGMA user_version").fetchone()[0]
        self.assertEqual(version, storage.MIGRATIONS[-1][0])
        self.assertIn("search_documents", names)
        self.assertIn("search_fts", names)
        self.assertIn("search_sync_state", names)

    def test_index_and_get_document_roundtrip(self):
        doc = self._index()
        self.assertEqual(doc.page_id, "p1")
        stored = search_index.get_document("p1", db_path=self.db_path)
        self.assertEqual(stored.title, "Купить молоко")
        self.assertEqual(stored.body, "Купить молоко и хлеб завтра утром")
        self.assertEqual(stored.database_id, "tasks")
        self.assertEqual(stored.meta_text, "Покупки дом")
        self.assertEqual(search_index.count_documents(db_path=self.db_path), 1)
        self.assertEqual(
            search_index.count_documents(database_id="tasks", db_path=self.db_path), 1
        )

    def test_search_finds_word_in_page_body_not_only_title(self):
        self._index(title="Список дел", body="Нужно забрать посылку из пункта выдачи")
        hits = search_index.search("посылку", db_path=self.db_path)
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0].page_id, "p1")
        self.assertEqual(hits[0].title, "Список дел")
        self.assertEqual(hits[0].url, "https://notion.so/p1")
        self.assertIn("посылку", hits[0].snippet.casefold())

    def test_search_finds_by_meta_properties(self):
        self._index(title="Список дел", body="купить хлеб", meta="Покупки дом")
        hits = search_index.search("покупки", db_path=self.db_path)
        self.assertEqual([h.page_id for h in hits], ["p1"])

    def test_search_ranks_better_match_first(self):
        self._index("p1", title="Заметка", body="молоко")
        self._index(
            "p2",
            title="Купить молоко",
            body="молоко молоко молоко; еще про молоко и хлеб",
        )
        hits = search_index.search("молоко", db_path=self.db_path)
        self.assertEqual(hits[0].page_id, "p2")
        self.assertGreater(hits[0].score, hits[1].score)

    def test_reindex_replaces_old_row(self):
        self._index(body="старый текст про посылку")
        self._index(body="новый текст про отчет", last_edited="2026-12-29T11:00:00.000Z")
        self.assertEqual(search_index.search("посылку", db_path=self.db_path), [])
        hits = search_index.search("отчет", db_path=self.db_path)
        self.assertEqual(len(hits), 1)
        self.assertEqual(search_index.count_documents(db_path=self.db_path), 1)

    def test_search_empty_or_special_chars_do_not_fail(self):
        self._index(body="Отчет по проекту Альфа")
        self.assertEqual(search_index.search("   ", db_path=self.db_path), [])
        self.assertEqual(search_index.search('* ("', db_path=self.db_path), [])
        hits = search_index.search('"отчет" * (проекту)', db_path=self.db_path)
        self.assertEqual(len(hits), 1)

    def test_search_filters_by_database_and_limit(self):
        self._index("p1", "tasks", title="Отчет по задачам")
        self._index("p2", "knowledge", title="Отчет по знаниям")
        tasks = search_index.search("отчет", database_id="tasks", db_path=self.db_path)
        self.assertEqual([h.page_id for h in tasks], ["p1"])
        limited = search_index.search("отчет", limit=1, db_path=self.db_path)
        self.assertEqual(len(limited), 1)

    def test_remove_document_and_remove_missing(self):
        self._index("p1", "tasks")
        self._index("p2", "tasks")
        self._index("k1", "knowledge")
        removed = search_index.remove_missing("tasks", {"p2"}, db_path=self.db_path)
        self.assertEqual(removed, 1)
        self.assertIsNone(search_index.get_document("p1", db_path=self.db_path))
        self.assertEqual(
            search_index.search("молоко", database_id="tasks", db_path=self.db_path)[0].page_id,
            "p2",
        )
        self.assertTrue(search_index.remove_document("p2", db_path=self.db_path))
        self.assertFalse(search_index.remove_document("p2", db_path=self.db_path))
        self.assertEqual(search_index.count_documents(db_path=self.db_path), 1)


def _page(page_id, *, title="Заголовок", edited="2026-12-29T10:00:00.000Z", archived=False):
    return {
        "id": page_id,
        "url": f"https://notion.so/{page_id}",
        "last_edited_time": edited,
        "archived": archived,
        "properties": {
            "Задача": {"type": "title", "title": [{"plain_text": title}]},
            "Категория": {"type": "select", "select": {"name": "Покупки"}},
            "Теги": {"type": "multi_select", "multi_select": [{"name": "дом"}]},
        },
    }


class SearchSyncTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db_path = Path(tmp.name) / "assistant.db"

    def test_sync_indexes_pages_and_skips_unchanged_on_second_run(self):
        pages = [_page("p1", title="Купить молоко", edited="2026-12-29T10:00:00.000Z")]
        with mock.patch.object(notion, "query_database", return_value=pages), \
             mock.patch.object(
                 notion, "get_page_content", return_value="Купить молоко и хлеб"
             ) as content:
            first = search_sync.sync_database("tasks-db", db_path=self.db_path)
            second = search_sync.sync_database("tasks-db", db_path=self.db_path)

        self.assertEqual(first.indexed, 1)
        self.assertEqual(first.scanned, 1)
        self.assertEqual(first.removed, 0)
        self.assertTrue(first.ok)
        self.assertEqual(second.indexed, 0)
        self.assertEqual(second.skipped, 1)
        # Тело повторно не читали — инкрементальность по last_edited_time.
        self.assertEqual(content.call_count, 1)

        doc = search_index.get_document("p1", db_path=self.db_path)
        self.assertEqual(doc.title, "Купить молоко")
        self.assertEqual(doc.database_id, "tasks-db")
        self.assertEqual(doc.meta_text, "Покупки дом")
        hits = search_index.search("хлеб", db_path=self.db_path)
        self.assertEqual([h.page_id for h in hits], ["p1"])

    def test_sync_reindexes_changed_page_and_removes_deleted(self):
        with mock.patch.object(
            notion,
            "query_database",
            return_value=[_page("p1", title="Старая мысль"), _page("p2", title="Удаляемая")],
        ), mock.patch.object(notion, "get_page_content", return_value="старый текст"):
            search_sync.sync_database("tasks-db", db_path=self.db_path)

        with mock.patch.object(
            notion,
            "query_database",
            return_value=[_page("p1", title="Новая мысль", edited="2026-12-29T12:00:00.000Z")],
        ), mock.patch.object(
            notion, "get_page_content", return_value="новый текст про отчет"
        ) as content:
            report = search_sync.sync_database("tasks-db", db_path=self.db_path)

        self.assertEqual(report.indexed, 1)
        self.assertEqual(report.removed, 1)
        self.assertEqual(report.skipped, 0)
        self.assertEqual(content.call_count, 1)
        self.assertIsNone(search_index.get_document("p2", db_path=self.db_path))
        self.assertEqual(search_index.search("старый", db_path=self.db_path), [])
        hits = search_index.search("отчет", db_path=self.db_path)
        self.assertEqual([h.page_id for h in hits], ["p1"])
        self.assertEqual(hits[0].title, "Новая мысль")

    def test_sync_treats_archived_page_as_removed(self):
        with mock.patch.object(notion, "query_database", return_value=[_page("p1")]), \
             mock.patch.object(notion, "get_page_content", return_value="текст"):
            search_sync.sync_database("tasks-db", db_path=self.db_path)

        with mock.patch.object(
            notion, "query_database", return_value=[_page("p1", archived=True)]
        ), mock.patch.object(notion, "get_page_content") as content:
            report = search_sync.sync_database("tasks-db", db_path=self.db_path)

        self.assertEqual(report.removed, 1)
        self.assertEqual(report.indexed, 0)
        content.assert_not_called()
        self.assertIsNone(search_index.get_document("p1", db_path=self.db_path))

    def test_sync_state_is_saved(self):
        pages = [
            _page("p1", edited="2026-12-29T10:00:00.000Z"),
            _page("p2", edited="2026-12-29T11:00:00.000Z"),
        ]
        with mock.patch.object(notion, "query_database", return_value=pages), \
             mock.patch.object(notion, "get_page_content", return_value="текст"):
            search_sync.sync_database("tasks-db", db_path=self.db_path)

        state = search_index.get_sync_state("tasks-db", db_path=self.db_path)
        self.assertIsNotNone(state)
        self.assertEqual(state.watermark, "2026-12-29T11:00:00.000Z")
        self.assertEqual(state.document_count, 2)
        self.assertTrue(state.last_sync_at)

    def test_sync_all_uses_configured_databases(self):
        with mock.patch.object(search_sync.config, "NOTION_DB_ID", "tasks-db"), \
             mock.patch.object(search_sync.config, "KNOWLEDGE_DB_ID", "kb-db"), \
             mock.patch.object(
                 search_sync,
                 "sync_database",
                 side_effect=lambda db_id, **kw: search_sync.SyncResult(
                     database_id=db_id, scanned=1
                 ),
             ) as sync_db:
            results = search_sync.sync_all(db_path=self.db_path)
        self.assertEqual([r.database_id for r in results], ["tasks-db", "kb-db"])
        self.assertEqual(sync_db.call_count, 2)

    def test_sync_all_reports_error_and_continues(self):
        err = notion.NotionAPIError("POST", "/databases/x/query", 500, "boom")
        with mock.patch.object(search_sync.config, "NOTION_DB_ID", "tasks-db"), \
             mock.patch.object(search_sync.config, "KNOWLEDGE_DB_ID", "kb-db"), \
             mock.patch.object(notion, "query_database", side_effect=[err, []]):
            results = search_sync.sync_all(db_path=self.db_path)
        self.assertFalse(results[0].ok)
        self.assertIn("boom", results[0].error)
        self.assertTrue(results[1].ok)

    def test_sync_without_databases_returns_empty(self):
        with mock.patch.object(search_sync.config, "NOTION_DB_ID", None), \
             mock.patch.object(search_sync.config, "KNOWLEDGE_DB_ID", None):
            self.assertEqual(search_sync.sync_all(db_path=self.db_path), [])


if __name__ == "__main__":
    unittest.main()
