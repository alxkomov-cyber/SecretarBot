"""Тесты 4.4: сущности (люди, компании), упоминания и граф связей."""
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

import config
import main
from core import entities, knowledge, search_sync, storage, task_search


def task_page(page_id, title, *, edited="2026-12-29T10:00:00.000Z"):
    return {
        "id": page_id,
        "url": f"https://notion.so/{page_id}",
        "last_edited_time": edited,
        "archived": False,
        "properties": {
            "Задача": {"type": "title", "title": [{"plain_text": title}]},
            "Статус": {"type": "status", "status": {"name": "Not started"}},
        },
    }


class EntitiesBase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db_path = Path(tmp.name) / "assistant.db"

    def _tasks(self, pages):
        task_search.refresh_from_pages(pages, "tasks-db", db_path=self.db_path)

    def _knowledge(self, page_id, title, *, body="", status=knowledge.STATUS_ACTUAL, sources=()):
        knowledge.upsert_item(
            page_id,
            "kb-db",
            title=title,
            status=status,
            sources=sources,
            blocks=[{"type": "paragraph", "text": body}] if body else [],
            body=body,
            url=f"https://notion.so/{page_id}",
            db_path=self.db_path,
        )

    def _seed(self):
        self._tasks([task_page("t1", "Позвонить Андрею по проекту")])
        self._knowledge(
            "k1",
            "Отчёт по сделке",
            body="Договор подписал Андрей, компания Ромашка помогает.",
        )
        self._knowledge(
            "k2",
            "Рецепт борща",
            body="Свекла, капуста, картофель.",
        )


class EntityMigrationTests(EntitiesBase):
    def test_migration_v11_tables_exist(self):
        storage.init_db(self.db_path)
        with storage.connect(self.db_path) as conn:
            names = {
                row["name"]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
            version = conn.execute("PRAGMA user_version").fetchone()[0]
        self.assertGreaterEqual(version, 11)
        self.assertEqual(version, storage.MIGRATIONS[-1][0])
        for table in ("entities", "entity_links"):
            self.assertIn(table, names)


class EntityExtractionTests(unittest.TestCase):
    def test_extracts_person_and_company_by_context(self):
        result = entities.extract_entities(
            "Договор подписал Андрей, компания Ромашка помогает."
        )
        self.assertIn(("Андрей", entities.KIND_PERSON), result)
        self.assertIn(("Ромашка", entities.KIND_COMPANY), result)

    def test_company_markers_and_bank_suffix(self):
        self.assertEqual(
            entities.extract_entities("Сделка с ООО «Ромашка»"),
            [("Ромашка", entities.KIND_COMPANY)],
        )
        self.assertEqual(
            entities.extract_entities("Позвонить в Сбербанк"),
            [("Сбербанк", entities.KIND_COMPANY)],
        )

    def test_sentence_start_and_stop_words_are_ignored(self):
        result = entities.extract_entities("Отчеты сдаются. Это важно для Андрея.")
        names = [name for name, _ in result]
        self.assertEqual(names, ["Андрея"])

    def test_duplicates_are_removed(self):
        result = entities.extract_entities("Андрей и снова Андрей")
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0][0], "Андрей")


class EntityCrudTests(EntitiesBase):
    def test_ensure_get_list_and_delete(self):
        andrey = entities.ensure_entity("Андрей", db_path=self.db_path)
        self.assertEqual(andrey.kind, entities.KIND_PERSON)
        again = entities.ensure_entity("андрею", db_path=self.db_path)
        self.assertEqual(again.id, andrey.id)

        company = entities.ensure_entity("Ромашка", "компания", db_path=self.db_path)
        self.assertEqual(company.kind, entities.KIND_COMPANY)
        by_name = entities.get_entity("ромашка", db_path=self.db_path)
        self.assertEqual(by_name.id, company.id)
        by_id = entities.get_entity(company.id, db_path=self.db_path)
        self.assertEqual(by_id.id, company.id)
        self.assertIsNone(entities.get_entity("нет-такого", db_path=self.db_path))

        listed = entities.list_entities(db_path=self.db_path)
        self.assertEqual([e.name for e in listed], ["Андрей", "Ромашка"])
        self.assertEqual(
            [e.name for e in entities.list_entities(kind="company", db_path=self.db_path)],
            ["Ромашка"],
        )
        with self.assertRaises(ValueError):
            entities.ensure_entity("   ", db_path=self.db_path)

        # Разные типы с одинаковым именем допустимы.
        person_romashka = entities.ensure_entity("Ромашка", "person", db_path=self.db_path)
        self.assertNotEqual(person_romashka.id, company.id)
        self.assertEqual(
            entities.get_entity("Ромашка", kind="company", db_path=self.db_path).id,
            company.id,
        )

        self.assertTrue(entities.delete_entity(company.id, db_path=self.db_path))
        self.assertFalse(entities.delete_entity(company.id, db_path=self.db_path))
        self.assertIsNone(entities.get_entity(company.id, db_path=self.db_path))


class EntitySyncTests(EntitiesBase):
    def test_sync_builds_entities_mentions_and_counts(self):
        self._seed()
        self._knowledge(
            "k_arch",
            "Архивная заметка",
            body="Архивный Андрей и компания Ромашка.",
            status=knowledge.STATUS_ARCHIVED,
        )
        links = entities.sync_from_index(db_path=self.db_path)
        self.assertEqual(links, 3)  # Андрей: t1 + k1, Ромашка: k1

        listed = {entity.name: entity for entity in entities.list_entities(db_path=self.db_path)}
        self.assertEqual(set(listed), {"Андрей", "Ромашка"})
        self.assertEqual(listed["Андрей"].kind, entities.KIND_PERSON)
        self.assertEqual(listed["Ромашка"].kind, entities.KIND_COMPANY)

        counts = entities.mention_counts(db_path=self.db_path)
        self.assertEqual(counts[listed["Андрей"].id], 2)
        self.assertEqual(counts[listed["Ромашка"].id], 1)

        mentions = entities.mentions_for_entity("Андрей", db_path=self.db_path)
        self.assertEqual(
            {(m.target_type, m.target_id) for m in mentions},
            {("task", "t1"), ("knowledge", "k1")},
        )
        self.assertIn("Позвонить Андрею по проекту", [m.title for m in mentions])
        self.assertIn("https://notion.so/k1", [m.url for m in mentions])

        self.assertEqual(
            [e.name for e in entities.entities_for_target("task", "t1", db_path=self.db_path)],
            ["Андрей"],
        )
        # Повторная синхронизация идемпотентна.
        self.assertEqual(entities.sync_from_index(db_path=self.db_path), 3)
        self.assertEqual(len(entities.list_entities(db_path=self.db_path)), 2)

    def test_removed_target_drops_mentions_but_keeps_entities(self):
        self._seed()
        entities.sync_from_index(db_path=self.db_path)
        self._tasks([])  # задача исчезла из индекса
        links = entities.sync_from_index(db_path=self.db_path)
        self.assertEqual(links, 2)  # только k1: Андрей + Ромашка
        andrey = entities.get_entity("Андрей", db_path=self.db_path)
        self.assertEqual(
            [m.target_type for m in entities.mentions_for_entity(andrey.id, db_path=self.db_path)],
            ["knowledge"],
        )
        self.assertEqual(len(entities.list_entities(db_path=self.db_path)), 2)

    def test_co_mentioned(self):
        self._seed()
        entities.sync_from_index(db_path=self.db_path)
        andrey = entities.get_entity("Андрей", db_path=self.db_path)
        romashka = entities.get_entity("Ромашка", db_path=self.db_path)
        co = entities.co_mentioned(andrey.id, db_path=self.db_path)
        self.assertEqual(len(co), 1)
        self.assertEqual(co[0][0].id, romashka.id)
        self.assertEqual(co[0][1], 1)
        self.assertEqual(
            entities.co_mentioned(romashka.id, db_path=self.db_path)[0][0].id,
            andrey.id,
        )


class EntityGraphTests(EntitiesBase):
    def test_build_graph_and_format(self):
        self._seed()
        # Знание k1 ссылается на задачу-источник t1 и связано с k2.
        knowledge.upsert_item(
            "k1",
            "kb-db",
            title="Отчёт по сделке",
            body="Договор подписал Андрей, компания Ромашка помогает.",
            sources=("t1",),
            url="https://notion.so/k1",
            db_path=self.db_path,
        )
        knowledge.add_relation("k1", "k2", "развивает", db_path=self.db_path)
        entities.sync_from_index(db_path=self.db_path)

        graph = entities.build_graph(db_path=self.db_path)
        node_ids = {node.id for node in graph.nodes}
        kinds = {node.kind for node in graph.nodes}
        self.assertIn("task:t1", node_ids)
        self.assertIn("knowledge:k1", node_ids)
        self.assertIn("knowledge:k2", node_ids)
        self.assertIn("person", kinds)
        self.assertIn("company", kinds)
        edge_triples = {(edge.source, edge.target, edge.relation) for edge in graph.edges}
        andrey = entities.get_entity("Андрей", db_path=self.db_path)
        romashka = entities.get_entity("Ромашка", db_path=self.db_path)
        self.assertIn((f"entity:{andrey.id}", "task:t1", "mentions"), edge_triples)
        self.assertIn((f"entity:{andrey.id}", "knowledge:k1", "mentions"), edge_triples)
        self.assertIn((f"entity:{romashka.id}", "knowledge:k1", "mentions"), edge_triples)
        co_edge = (
            f"entity:{andrey.id}",
            f"entity:{romashka.id}",
            "co_mentioned",
        )
        co_edge_reverse = (
            f"entity:{romashka.id}",
            f"entity:{andrey.id}",
            "co_mentioned",
        )
        self.assertTrue(co_edge in edge_triples or co_edge_reverse in edge_triples)
        self.assertIn(("knowledge:k1", "knowledge:k2", "развивает"), edge_triples)
        self.assertIn(("knowledge:k1", "task:t1", "source"), edge_triples)

        summary = entities.format_graph_summary(graph)
        self.assertIn("Граф связей", summary)
        self.assertIn("узлов", summary)
        self.assertIn("рёбер", summary)
        self.assertIn("Люди:", summary)
        self.assertIn("Компании:", summary)
        self.assertIn("Топ сущностей", summary)
        self.assertIn("Андрей", summary)

    def test_empty_graph_and_formatting(self):
        graph = entities.build_graph(db_path=self.db_path)
        self.assertEqual(graph.nodes, ())
        self.assertIn("пуст", entities.format_graph_summary(graph))
        self.assertIn("Сущностей пока нет", entities.format_entities_list([]))

    def test_entities_list_and_card_formatting(self):
        self._seed()
        entities.sync_from_index(db_path=self.db_path)
        listed = entities.list_entities(db_path=self.db_path)
        counts = entities.mention_counts(db_path=self.db_path)
        text = entities.format_entities_list(listed, counts)
        self.assertIn("Сущности (2)", text)
        self.assertIn("Люди: Андрей (2)", text)
        self.assertIn("Компании: Ромашка (1)", text)

        andrey = entities.get_entity("Андрей", db_path=self.db_path)
        mentions = entities.mentions_for_entity(andrey.id, db_path=self.db_path)
        co = entities.co_mentioned(andrey.id, db_path=self.db_path)
        card = entities.format_entity_card(andrey, mentions, co)
        self.assertIn("👤 Андрей (Человек)", card)
        self.assertIn("Задачи:", card)
        self.assertIn("Позвонить Андрею по проекту", card)
        self.assertIn("Знания:", card)
        self.assertIn("Отчёт по сделке", card)
        self.assertIn("Рядом упоминаются:", card)
        self.assertIn("Ромашка (1)", card)


class EntityFlowTests(unittest.IsolatedAsyncioTestCase):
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
        task_search.refresh_from_pages(
            [task_page("t1", "Позвонить Андрею по проекту")],
            "tasks-db",
            db_path=self.db_path,
        )
        knowledge.upsert_item(
            "k1",
            "kb-db",
            title="Отчёт по сделке",
            body="Договор подписал Андрей, компания Ромашка помогает.",
            db_path=self.db_path,
        )

    def _update(self, user_id=123):
        return types.SimpleNamespace(
            effective_user=types.SimpleNamespace(id=user_id),
            effective_chat=types.SimpleNamespace(id=user_id),
        )

    def _sent_texts(self):
        return [call.kwargs["text"] for call in self.context.bot.send_message.await_args_list]

    async def test_cmd_entities(self):
        await main.cmd_entities(self._update(), self.context)
        text = self._sent_texts()[-1]
        self.assertIn("Андрей", text)
        self.assertIn("Ромашка", text)

    async def test_cmd_entity_card_usage_and_missing(self):
        self.context.args = ["Андрей"]
        await main.cmd_entity(self._update(), self.context)
        text = self._sent_texts()[-1]
        self.assertIn("👤 Андрей", text)
        self.assertIn("Позвонить Андрею по проекту", text)
        self.assertIn("Отчёт по сделке", text)

        self.context.args = []
        await main.cmd_entity(self._update(), self.context)
        self.assertIn("Использование", self._sent_texts()[-1])

        self.context.args = ["Несуществующий"]
        await main.cmd_entity(self._update(), self.context)
        self.assertIn("не найдена", self._sent_texts()[-1])

    async def test_cmd_graph(self):
        await main.cmd_graph(self._update(), self.context)
        text = self._sent_texts()[-1]
        self.assertIn("Граф связей", text)
        self.assertIn("Андрей", text)

    async def test_commands_denied_and_errors(self):
        await main.cmd_entities(self._update(user_id=999), self.context)
        self.context.bot.send_message.assert_not_awaited()

        with mock.patch.object(
            main.entities, "sync_from_index", side_effect=RuntimeError("db down")
        ):
            await main.cmd_graph(self._update(), self.context)
        self.assertIn("⚠️", self._sent_texts()[-1])

    def test_sync_database_updates_entities(self):
        pages = [task_page("t9", "Позвонить Андрею по проекту")]
        with mock.patch.object(search_sync.config, "NOTION_DB_ID", "tasks-db"), \
             mock.patch.object(search_sync.config, "KNOWLEDGE_DB_ID", None), \
             mock.patch.object(search_sync.notion, "query_database", return_value=pages), \
             mock.patch.object(
                 search_sync.notion, "get_page_content", return_value="Позвонить Андрею"
             ):
            search_sync.sync_database("tasks-db", db_path=self.db_path)
        names = [e.name for e in entities.list_entities(db_path=self.db_path)]
        self.assertIn("Андрей", names)


if __name__ == "__main__":
    unittest.main()
