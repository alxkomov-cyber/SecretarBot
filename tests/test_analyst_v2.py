"""Тесты 3.5: «Аналитик» v2 — все необработанные заметки, идемпотентность, журнал."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import config
from agents import analyst
from core import analyst_journal as journal
from core import knowledge, linking, storage
from services import llm, notion


class AnalystV2Tests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db_path = Path(tmp.name) / "assistant.db"
        self.vocab_path = Path(tmp.name) / "vocabulary.json"
        self.vocab_path.write_text(
            json.dumps(
                {
                    "categories": ["Работа", "Входящие"],
                    "tags": ["работа", "отчеты", "1с", "дом"],
                    "relation_types": ["связано", "развивает", "уточняет"],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        for patcher in (
            mock.patch.object(config, "DB_PATH", self.db_path),
            mock.patch.object(config, "KNOWLEDGE_DB_ID", "kb-db"),
            mock.patch.object(config, "NOTION_DB_ID", "tasks-db"),
            mock.patch.object(config, "VOCABULARY_PATH", self.vocab_path),
            mock.patch.object(
                llm, "confirm_knowledge_links", return_value={"links": []}
            ),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    NOTES = [
        {"id": "n1", "title": "Отчётность в 1С"},
        {"id": "n2", "title": "Сроки сдачи"},
    ]
    CLUSTER = {
        "clusters": [
            {
                "title": "Отчётность в 1С сдаётся до 25 числа",
                "content": "## Сроки\nДо 25 числа",
                "tags": ["работа", "отчеты", "неизвестный"],
                "source_ids": ["n1", "n2"],
                "project": "1С",
            }
        ]
    }

    def test_processes_all_unprocessed_notes_and_logs_run(self):
        with mock.patch.object(
            analyst.notion, "get_unprocessed_ideas", return_value=self.NOTES
        ) as get_notes, mock.patch.object(
            analyst.notion, "get_page_content", side_effect=lambda pid: f"Текст {pid}"
        ), mock.patch.object(
            analyst.llm, "synthesize_knowledge", return_value=self.CLUSTER
        ), mock.patch.object(
            analyst.notion,
            "create_knowledge_page",
            return_value={"id": "k-new", "url": "https://notion.so/k-new"},
        ) as create_page, mock.patch.object(
            analyst.notion, "mark_as_processed"
        ) as mark, mock.patch.object(
            analyst.notion, "set_page_relations"
        ) as set_relations:
            result = analyst.run_analyst()

        get_notes.assert_called_once_with(days_limit=None)
        create_page.assert_called_once()
        kwargs = create_page.call_args.kwargs
        self.assertEqual(kwargs["kind"], knowledge.KIND_ARTICLE)
        self.assertEqual(kwargs["tags"], ["работа", "отчеты"])
        self.assertEqual(kwargs["project"], "1С")
        self.assertEqual(kwargs["source_ids"], ["n1", "n2"])
        self.assertEqual(
            [call.args[0] for call in mark.call_args_list], ["n1", "n2"]
        )
        self.assertIn("Отчётность в 1С сдаётся до 25 числа", result)
        self.assertIn("https://notion.so/k-new", result)
        set_relations.assert_not_called()

        item = knowledge.get_item("k-new", db_path=self.db_path)
        self.assertEqual(item.title, "Отчётность в 1С сдаётся до 25 числа")
        self.assertEqual(item.project, "1С")
        self.assertEqual(item.sources, ("n1", "n2"))
        self.assertEqual(item.blocks[0].type, knowledge.BLOCK_HEADING_2)

        runs = journal.list_runs(db_path=self.db_path)
        self.assertEqual(len(runs), 1)
        run = runs[0]
        self.assertEqual(run.status, journal.STATUS_DONE)
        self.assertEqual(run.notes_seen, 2)
        self.assertEqual(run.notes_processed, 2)
        self.assertEqual(run.articles_created, 1)
        self.assertEqual(run.articles_merged, 0)
        self.assertEqual(run.details["processed_note_ids"], ["n1", "n2"])
        self.assertEqual(len(run.details["articles"]), 1)
        self.assertEqual(run.details["articles"][0]["page_id"], "k-new")

    def test_second_run_merges_instead_of_creating_duplicate(self):
        with mock.patch.object(
            analyst.notion, "get_unprocessed_ideas", return_value=self.NOTES
        ), mock.patch.object(
            analyst.notion, "get_page_content", side_effect=lambda pid: f"Текст {pid}"
        ), mock.patch.object(
            analyst.llm, "synthesize_knowledge", return_value=self.CLUSTER
        ), mock.patch.object(
            analyst.notion,
            "create_knowledge_page",
            return_value={"id": "k-new", "url": "https://notion.so/k-new"},
        ) as create_page, mock.patch.object(analyst.notion, "mark_as_processed"):
            analyst.run_analyst()

        # Повторный запуск: заметки снова необработаны (пометка не сохранилась в Notion).
        with mock.patch.object(
            analyst.notion, "get_unprocessed_ideas", return_value=self.NOTES
        ), mock.patch.object(
            analyst.notion, "get_page_content", side_effect=lambda pid: f"Текст {pid}"
        ), mock.patch.object(
            analyst.llm, "synthesize_knowledge", return_value=self.CLUSTER
        ), mock.patch.object(
            analyst.notion, "create_knowledge_page"
        ) as create_again, mock.patch.object(
            analyst.notion, "update_knowledge_record"
        ) as update_record, mock.patch.object(analyst.notion, "mark_as_processed"):
            result = analyst.run_analyst()

        create_page.assert_called_once()
        create_again.assert_not_called()
        update_record.assert_called_once()
        self.assertEqual(update_record.call_args.args[0], "k-new")
        self.assertIn("Отчётность в 1С сдаётся до 25 числа", result)
        self.assertEqual(knowledge.count_items(db_path=self.db_path), 1)

        runs = journal.list_runs(db_path=self.db_path)
        self.assertEqual(len(runs), 2)
        self.assertEqual(runs[0].articles_created, 0)
        self.assertEqual(runs[0].articles_merged, 1)

    def test_unclustered_notes_are_saved_as_notes(self):
        notes = [
            {"id": "n1", "title": "Рецепт борща"},
            {"id": "n2", "title": "Погода в Сочи"},
        ]
        contents = {"n1": "Свекла, капуста, картофель", "n2": "Солнечно, 25 градусов"}
        ids = iter(["k1", "k2"])

        def fake_create(title, content=None, **kwargs):
            page_id = next(ids)
            return {"id": page_id, "url": f"https://notion.so/{page_id}"}

        with mock.patch.object(
            analyst.notion, "get_unprocessed_ideas", return_value=notes
        ), mock.patch.object(
            analyst.notion, "get_page_content", side_effect=lambda pid: contents.get(pid, "")
        ), mock.patch.object(
            analyst.llm, "synthesize_knowledge", return_value={"clusters": []}
        ), mock.patch.object(
            analyst.notion, "create_knowledge_page", side_effect=fake_create
        ) as create_page, mock.patch.object(
            analyst.notion, "mark_as_processed"
        ) as mark:
            analyst.run_analyst()

        self.assertEqual(create_page.call_count, 2)
        first_kwargs = create_page.call_args_list[0].kwargs
        self.assertEqual(first_kwargs["kind"], knowledge.KIND_NOTE)
        self.assertEqual(first_kwargs["source_ids"], ["n1"])
        items = knowledge.list_items(db_path=self.db_path)
        self.assertEqual({item.page_id for item in items}, {"k1", "k2"})
        self.assertTrue(all(item.kind == knowledge.KIND_NOTE for item in items))
        self.assertEqual({call.args[0] for call in mark.call_args_list}, {"n1", "n2"})
        run = journal.last_run(db_path=self.db_path)
        self.assertEqual(run.articles_created, 2)
        self.assertEqual(run.notes_processed, 2)

    def test_no_notes_logs_empty_run(self):
        with mock.patch.object(
            analyst.notion, "get_unprocessed_ideas", return_value=[]
        ), mock.patch.object(analyst.llm, "synthesize_knowledge") as synthesize:
            result = analyst.run_analyst()
        synthesize.assert_not_called()
        self.assertIn("необработанных заметок нет", result)
        run = journal.last_run(db_path=self.db_path)
        self.assertEqual(run.status, journal.STATUS_EMPTY)
        self.assertEqual(run.notes_seen, 0)

    def test_missing_knowledge_db_logs_skipped(self):
        with mock.patch.object(config, "KNOWLEDGE_DB_ID", None), \
             mock.patch.object(analyst.notion, "get_unprocessed_ideas") as get_notes:
            result = analyst.run_analyst()
        get_notes.assert_not_called()
        self.assertIn("не настроена", result)
        run = journal.last_run(db_path=self.db_path)
        self.assertEqual(run.status, journal.STATUS_SKIPPED)

    def test_invalid_clusters_are_ignored(self):
        clusters = {
            "clusters": [
                "мусор",
                {"title": "Без источников", "source_ids": []},
                {"title": "Чужие источники", "source_ids": ["unknown"]},
                {"title": "Не список", "source_ids": "n1"},
                {
                    "title": "Нормальная статья",
                    "content": "Текст",
                    "source_ids": ["n1", "n2"],
                },
            ]
        }
        with mock.patch.object(
            analyst.notion, "get_unprocessed_ideas", return_value=self.NOTES
        ), mock.patch.object(
            analyst.notion, "get_page_content", return_value="Текст"
        ), mock.patch.object(
            analyst.llm, "synthesize_knowledge", return_value=clusters
        ), mock.patch.object(
            analyst.notion,
            "create_knowledge_page",
            return_value={"id": "k1", "url": "https://notion.so/k1"},
        ) as create_page, mock.patch.object(analyst.notion, "mark_as_processed"):
            analyst.run_analyst()
        create_page.assert_called_once()
        self.assertEqual(create_page.call_args.args[0], "Нормальная статья")
        self.assertEqual(journal.last_run(db_path=self.db_path).articles_created, 1)

    def test_error_is_logged_and_reraised(self):
        with mock.patch.object(
            analyst.notion, "get_unprocessed_ideas", return_value=self.NOTES
        ), mock.patch.object(
            analyst.notion, "get_page_content", return_value="Текст"
        ), mock.patch.object(
            analyst.llm, "synthesize_knowledge", side_effect=RuntimeError("llm down")
        ):
            with self.assertRaises(RuntimeError):
                analyst.run_analyst()
        run = journal.last_run(db_path=self.db_path)
        self.assertEqual(run.status, journal.STATUS_ERROR)
        self.assertIn("llm down", run.details["error"])

    def test_links_are_added_for_saved_article(self):
        fake_added = (linking.ConfirmedLink("k-new", "k-old", "связано", 0.9),)
        fake_result = linking.LinkingResult(source_page_id="k-new", added=fake_added)
        with mock.patch.object(
            analyst.notion, "get_unprocessed_ideas", return_value=self.NOTES
        ), mock.patch.object(
            analyst.notion, "get_page_content", return_value="Текст"
        ), mock.patch.object(
            analyst.llm, "synthesize_knowledge", return_value=self.CLUSTER
        ), mock.patch.object(
            analyst.notion,
            "create_knowledge_page",
            return_value={"id": "k-new", "url": "https://notion.so/k-new"},
        ), mock.patch.object(
            analyst.notion, "mark_as_processed"
        ), mock.patch.object(
            analyst.linking, "link_knowledge_item", return_value=fake_result
        ) as link_mock:
            result = analyst.run_analyst()
        link_mock.assert_called_once()
        self.assertEqual(link_mock.call_args.args[0].page_id, "k-new")
        self.assertIn("Новых связей: 1", result)
        self.assertEqual(journal.last_run(db_path=self.db_path).links_added, 1)


class UnprocessedIdeasFilterTests(unittest.TestCase):
    def test_all_notes_without_date_filter(self):
        captured = {}

        def fake_request(method, path, payload=None, params=None):
            captured["payload"] = payload
            return {
                "results": [
                    {
                        "id": "n1",
                        "properties": {
                            "Задача": {
                                "type": "title",
                                "title": [{"plain_text": "Заметка"}],
                            }
                        },
                    }
                ],
                "has_more": False,
            }

        with mock.patch.object(notion.config, "NOTION_DB_ID", "tasks-db"), \
             mock.patch.object(notion, "_request", side_effect=fake_request):
            notes = notion.get_unprocessed_ideas()
        self.assertEqual(notes, [{"id": "n1", "title": "Заметка"}])
        props = [item["property"] for item in captured["payload"]["filter"]["and"]]
        self.assertNotIn("Дата создания", props)
        self.assertIn("Обработано ИИ", props)

    def test_days_limit_adds_created_time_filter(self):
        captured = {}

        def fake_request(method, path, payload=None, params=None):
            captured["payload"] = payload
            return {"results": [], "has_more": False}

        with mock.patch.object(notion.config, "NOTION_DB_ID", "tasks-db"), \
             mock.patch.object(notion, "_request", side_effect=fake_request):
            notion.get_unprocessed_ideas(days_limit=7)
        props = [item["property"] for item in captured["payload"]["filter"]["and"]]
        self.assertIn("Дата создания", props)


class AnalystJournalTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db_path = Path(tmp.name) / "assistant.db"

    def test_record_list_last_count_roundtrip(self):
        run = journal.record_run(
            started_at="2026-12-29T10:00:00+00:00",
            finished_at="2026-12-29T10:01:00+00:00",
            status=journal.STATUS_DONE,
            notes_seen=3,
            notes_processed=2,
            articles_created=1,
            articles_merged=1,
            links_added=2,
            details={"articles": [{"title": "A"}]},
            db_path=self.db_path,
        )
        stored = journal.last_run(db_path=self.db_path)
        self.assertEqual(stored.id, run.id)
        self.assertEqual(stored.status, journal.STATUS_DONE)
        self.assertEqual(stored.notes_seen, 3)
        self.assertEqual(stored.notes_processed, 2)
        self.assertEqual(stored.articles_created, 1)
        self.assertEqual(stored.articles_merged, 1)
        self.assertEqual(stored.links_added, 2)
        self.assertEqual(stored.details["articles"][0]["title"], "A")
        self.assertEqual(journal.count_runs(db_path=self.db_path), 1)
        self.assertEqual(journal.list_runs(limit=0, db_path=self.db_path), [])
        self.assertEqual(len(journal.list_runs(limit=5, db_path=self.db_path)), 1)

    def test_migration_v8_table_exists(self):
        storage.init_db(self.db_path)
        with storage.connect(self.db_path) as conn:
            names = {
                row["name"]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
            version = conn.execute("PRAGMA user_version").fetchone()[0]
        self.assertGreaterEqual(version, 8)
        self.assertEqual(version, storage.MIGRATIONS[-1][0])
        self.assertIn("analyst_runs", names)


if __name__ == "__main__":
    unittest.main()
