"""Тесты 3.1: схема «Знания» — тип, статус, тезис, тело блоками, теги, связи, проект, источник."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from core import knowledge, search_sync, storage
from core.vocabulary import Vocabulary
from services import notion

VOCAB = Vocabulary(
    categories=("Работа", "Личное", "Идея", "Покупки", "Обучение", "Входящие"),
    tags=("дом", "работа", "проекты", "отчеты"),
)


def knowledge_page(
    page_id,
    title,
    *,
    kind="Статья",
    status="Актуально",
    tags=("работа",),
    project=None,
    sources=(),
    relations=(),
    archived=False,
    url=None,
    edited="2026-12-29T10:00:00.000Z",
):
    properties = {
        "Тезис": {"type": "title", "title": [{"plain_text": title}]},
        "Тип": {"type": "select", "select": {"name": kind} if kind else None},
        "Статус": {"type": "select", "select": {"name": status} if status else None},
        "Теги": {"type": "multi_select", "multi_select": [{"name": t} for t in tags]},
        "Источник": {"type": "relation", "relation": [{"id": s} for s in sources]},
        "Связи": {"type": "relation", "relation": [{"id": r} for r in relations]},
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


class KnowledgeSchemaTests(unittest.TestCase):
    def test_vocabularies_and_normalizers(self):
        self.assertIn(knowledge.KIND_ARTICLE, knowledge.KNOWLEDGE_KINDS)
        self.assertIn(knowledge.STATUS_ACTUAL, knowledge.KNOWLEDGE_STATUSES)
        self.assertIn(knowledge.RELATION_DEVELOPS, knowledge.DEFAULT_RELATION_TYPES)
        self.assertEqual(knowledge.normalize_kind("статья"), knowledge.KIND_ARTICLE)
        self.assertEqual(knowledge.normalize_kind("article"), knowledge.KIND_ARTICLE)
        self.assertEqual(knowledge.normalize_kind("неизвестно"), knowledge.DEFAULT_KIND)
        self.assertEqual(knowledge.normalize_status("черновик"), knowledge.STATUS_DRAFT)
        self.assertEqual(knowledge.normalize_status("outdated"), knowledge.STATUS_OUTDATED)
        self.assertEqual(knowledge.normalize_status("???"), knowledge.DEFAULT_STATUS)
        self.assertEqual(
            knowledge.normalize_relation_type("развивает"), knowledge.RELATION_DEVELOPS
        )
        self.assertEqual(
            knowledge.normalize_relation_type("unknown"), knowledge.DEFAULT_RELATION_TYPE
        )


class KnowledgeBlocksTests(unittest.TestCase):
    def test_parse_blocks_types(self):
        text = (
            "## Раздел\n"
            "Абзац текста.\n"
            "- пункт 1\n"
            "* пункт 2\n"
            "1. первый\n"
            "2) второй\n"
            "> цитата\n"
            "```\nкод\nстрока 2\n```\n"
            "### Подраздел\n"
            "Второй абзац."
        )
        blocks = knowledge.parse_blocks(text)
        types = [block.type for block in blocks]
        self.assertEqual(
            types,
            [
                knowledge.BLOCK_HEADING_2,
                knowledge.BLOCK_PARAGRAPH,
                knowledge.BLOCK_BULLETED,
                knowledge.BLOCK_BULLETED,
                knowledge.BLOCK_NUMBERED,
                knowledge.BLOCK_NUMBERED,
                knowledge.BLOCK_QUOTE,
                knowledge.BLOCK_CODE,
                knowledge.BLOCK_HEADING_3,
                knowledge.BLOCK_PARAGRAPH,
            ],
        )
        self.assertEqual(blocks[0].text, "Раздел")
        self.assertEqual(blocks[1].text, "Абзац текста.")
        self.assertEqual(blocks[7].text, "код\nстрока 2")

    def test_blocks_text_roundtrip(self):
        text = "## Раздел\nАбзац\n- пункт\n1. первый\n> цитата\n```\nкод\n```"
        blocks = knowledge.parse_blocks(text)
        rendered = knowledge.blocks_to_text(blocks)
        self.assertEqual(knowledge.parse_blocks(rendered), blocks)
        self.assertEqual(knowledge.parse_blocks("   "), ())
        self.assertEqual(knowledge.blocks_to_text(()), "")

    def test_dicts_roundtrip_and_aliases(self):
        blocks = knowledge.blocks_from_dicts(
            [
                {"type": "h2", "text": "Заголовок"},
                {"type": "bulleted", "text": "пункт"},
                {"type": "неизвестный", "text": "абзац"},
                {"type": "quote", "text": "   "},
            ]
        )
        self.assertEqual(
            [block.type for block in blocks],
            [knowledge.BLOCK_HEADING_2, knowledge.BLOCK_BULLETED, knowledge.BLOCK_PARAGRAPH],
        )
        self.assertEqual(knowledge.blocks_from_dicts(knowledge.blocks_to_dicts(blocks)), blocks)

    def test_blocks_from_notion_maps_types(self):
        raw = [
            {"type": "heading_2", "heading_2": {"rich_text": [{"plain_text": "Раздел"}]}},
            {"type": "callout", "callout": {"rich_text": [{"plain_text": "Заметка"}]}},
            {"type": "to_do", "to_do": {"rich_text": [{"plain_text": "Дело"}]}},
            {"type": "image"},
            {"type": "paragraph", "paragraph": {"rich_text": []}},
        ]
        blocks = knowledge.blocks_from_notion(raw)
        self.assertEqual(
            [(b.type, b.text) for b in blocks],
            [
                (knowledge.BLOCK_HEADING_2, "Раздел"),
                (knowledge.BLOCK_PARAGRAPH, "Заметка"),
                (knowledge.BLOCK_BULLETED, "Дело"),
            ],
        )


class KnowledgeValidationTests(unittest.TestCase):
    def test_validate_draft_full(self):
        raw = {
            "title": "  Отчёты в 1С сдаются до 25 числа  ",
            "type": "статья",
            "status": "черновик",
            "tags": ["Работа", "неизвестный", "работа", "Дом"],
            "project": "  1С  ",
            "sources": ["s1", "", "s1", "s2"],
            "content": "## Сроки\nОтчёты сдаются до 25 числа.\n- квартал\n- год",
        }
        draft = knowledge.validate_knowledge(raw, VOCAB)
        self.assertEqual(draft.title, "Отчёты в 1С сдаются до 25 числа")
        self.assertEqual(draft.kind, knowledge.KIND_ARTICLE)
        self.assertEqual(draft.status, knowledge.STATUS_DRAFT)
        self.assertEqual(draft.tags, ("работа", "дом"))
        self.assertEqual(draft.project, "1С")
        self.assertEqual(draft.sources, ("s1", "s2"))
        self.assertEqual(draft.blocks[0].type, knowledge.BLOCK_HEADING_2)
        self.assertEqual(draft.blocks[1].type, knowledge.BLOCK_PARAGRAPH)
        self.assertIn("Отчёты сдаются до 25 числа", draft.body)

    def test_validate_draft_blocks_preferred_over_content(self):
        raw = {
            "thesis": "Тезис",
            "blocks": [{"type": "heading_2", "text": "Раздел"}, {"type": "paragraph", "text": "Текст"}],
            "content": "этот текст не должен попасть в тело",
        }
        draft = knowledge.validate_knowledge(raw)
        self.assertEqual(draft.title, "Тезис")
        self.assertEqual([b.type for b in draft.blocks], ["heading_2", "paragraph"])
        self.assertNotIn("не должен", draft.body)

    def test_validate_draft_garbage_returns_none(self):
        self.assertIsNone(knowledge.validate_knowledge(None))
        self.assertIsNone(knowledge.validate_knowledge("строка"))

    def test_validate_draft_without_vocabulary_lowercases_tags(self):
        draft = knowledge.validate_knowledge({"title": "X", "tags": [" Дом ", "Дом", "Работа"]})
        self.assertEqual(draft.tags, ("дом", "работа"))


class KnowledgeNotionTests(unittest.TestCase):
    def test_knowledge_blocks_to_notion_builds_types(self):
        blocks = notion.knowledge_blocks_to_notion(
            [
                {"type": "heading_2", "text": "Раздел"},
                {"type": "bulleted_list_item", "text": "пункт"},
                {"type": "numbered_list_item", "text": "первый"},
                {"type": "quote", "text": "цитата"},
                {"type": "code", "text": "print(1)"},
                {"type": "unknown", "text": "абзац"},
                {"type": "paragraph", "text": ""},
                {"type": "quote", "text": "   "},
            ]
        )
        self.assertEqual(
            [b["type"] for b in blocks],
            [
                "heading_2",
                "bulleted_list_item",
                "numbered_list_item",
                "quote",
                "code",
                "paragraph",
                "paragraph",
            ],
        )
        self.assertEqual(blocks[0]["heading_2"]["rich_text"][0]["text"]["content"], "Раздел")
        self.assertEqual(blocks[4]["code"]["language"], "plain text")
        self.assertEqual(blocks[6]["paragraph"]["rich_text"], [])

    def test_knowledge_blocks_to_notion_splits_long_text(self):
        blocks = notion.knowledge_blocks_to_notion(
            [{"type": "paragraph", "text": "а" * 4500}]
        )
        self.assertEqual(len(blocks), 3)
        contents = [b["paragraph"]["rich_text"][0]["text"]["content"] for b in blocks]
        self.assertEqual("".join(contents), "а" * 4500)
        self.assertTrue(all(len(c) <= notion.TEXT_LIMIT for c in contents))

    def test_create_knowledge_record_new_schema(self):
        captured = {}

        def fake_request(method, path, payload=None, params=None):
            captured["method"] = method
            captured["path"] = path
            captured["payload"] = payload
            return {"id": "kb-page", "url": "https://notion.so/kb-page"}

        with mock.patch.object(notion.config, "KNOWLEDGE_DB_ID", "kb-db"), \
             mock.patch.object(notion, "_request", side_effect=fake_request):
            url = notion.create_knowledge_record(
                "Тезис статьи",
                "Сводный текст",
                ["работа", "отчеты"],
                ["src-1"],
                kind="Статья",
                status="Черновик",
                project="1С",
                relation_ids=["rel-1"],
                blocks=[{"type": "heading_2", "text": "Раздел"}, {"type": "paragraph", "text": "Текст"}],
            )

        self.assertEqual(url, "https://notion.so/kb-page")
        self.assertEqual(captured["path"], "/pages")
        props = captured["payload"]["properties"]
        self.assertEqual(props["Тезис"]["title"][0]["text"]["content"], "Тезис статьи")
        self.assertEqual(props["Тип"]["select"]["name"], "Статья")
        self.assertEqual(props["Статус"]["select"]["name"], "Черновик")
        self.assertEqual(props["Теги"]["multi_select"], [{"name": "работа"}, {"name": "отчеты"}])
        self.assertEqual(props["Проект"]["select"]["name"], "1С")
        self.assertEqual(props["Источник"]["relation"], [{"id": "src-1"}])
        self.assertEqual(props["Связи"]["relation"], [{"id": "rel-1"}])
        children = captured["payload"]["children"]
        self.assertEqual([c["type"] for c in children], ["heading_2", "paragraph"])
        self.assertEqual(captured["payload"]["parent"], {"database_id": "kb-db"})

    def test_create_knowledge_record_defaults_and_content_fallback(self):
        captured = {}

        def fake_request(method, path, payload=None, params=None):
            captured["payload"] = payload
            return {"id": "kb-page", "url": "https://notion.so/kb-page"}

        with mock.patch.object(notion.config, "KNOWLEDGE_DB_ID", "kb-db"), \
             mock.patch.object(notion, "_request", side_effect=fake_request):
            notion.create_knowledge_record("Тезис", "Первая строка\nВторая строка", [], [])

        props = captured["payload"]["properties"]
        self.assertEqual(props["Тип"]["select"]["name"], notion.DEFAULT_KNOWLEDGE_TYPE)
        self.assertEqual(props["Статус"]["select"]["name"], notion.DEFAULT_KNOWLEDGE_STATUS)
        self.assertNotIn("Проект", props)
        children = captured["payload"]["children"]
        self.assertEqual([c["type"] for c in children], ["paragraph", "paragraph"])

    def test_get_page_blocks_reads_nested_blocks(self):
        blocks = {
            "page": [
                {"id": "b1", "type": "heading_2", "has_children": False,
                 "heading_2": {"rich_text": [{"plain_text": "Раздел"}]}},
                {"id": "b2", "type": "bulleted_list_item", "has_children": True,
                 "bulleted_list_item": {"rich_text": [{"plain_text": "Пункт"}]}},
                {"id": "b3", "type": "image", "has_children": False},
            ],
            "b2": [
                {"id": "b4", "type": "paragraph", "has_children": False,
                 "paragraph": {"rich_text": [{"plain_text": "Вложенный"}]}},
            ],
        }

        def fake_request(method, path, payload=None, params=None):
            if path == "/blocks/page/children":
                return {"results": blocks["page"], "has_more": False}
            if path == "/blocks/b2/children":
                return {"results": blocks["b2"], "has_more": False}
            raise AssertionError(path)

        with mock.patch.object(notion, "_request", side_effect=fake_request):
            result = notion.get_page_blocks("page")
        self.assertEqual(
            result,
            [
                {"type": "heading_2", "text": "Раздел"},
                {"type": "bulleted_list_item", "text": "Пункт"},
                {"type": "paragraph", "text": "Вложенный"},
            ],
        )

    def test_set_page_relations_patches_relation_property(self):
        captured = {}

        def fake_request(method, path, payload=None, params=None):
            captured["method"] = method
            captured["path"] = path
            captured["payload"] = payload
            return {}

        with mock.patch.object(notion, "_request", side_effect=fake_request):
            notion.set_page_relations("page-1", ["r1", "r2"])
        self.assertEqual(captured["method"], "PATCH")
        self.assertEqual(captured["path"], "/pages/page-1")
        self.assertEqual(
            captured["payload"]["properties"]["Связи"]["relation"],
            [{"id": "r1"}, {"id": "r2"}],
        )


class KnowledgeStorageTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db_path = Path(tmp.name) / "assistant.db"

    def test_migration_v7_creates_knowledge_tables(self):
        storage.init_db(self.db_path)
        with storage.connect(self.db_path) as conn:
            names = {
                row["name"]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
            version = conn.execute("PRAGMA user_version").fetchone()[0]
        self.assertEqual(version, storage.MIGRATIONS[-1][0])
        self.assertGreaterEqual(version, 7)
        for table in ("knowledge_items", "knowledge_relations"):
            self.assertIn(table, names)

    def test_refresh_parses_fields_and_removes_missing(self):
        knowledge.refresh_from_pages(
            [
                knowledge_page(
                    "k1",
                    "Тезис о 1С",
                    kind="Статья",
                    status="Черновик",
                    tags=("работа", "отчеты"),
                    project="1С",
                    sources=("s1",),
                    relations=("k2",),
                ),
                knowledge_page("k2", "Вторая статья", tags=("дом",)),
            ],
            "kb-db",
            db_path=self.db_path,
        )
        item = knowledge.get_item("k1", db_path=self.db_path)
        self.assertEqual(item.title, "Тезис о 1С")
        self.assertEqual(item.kind, knowledge.KIND_ARTICLE)
        self.assertEqual(item.status, knowledge.STATUS_DRAFT)
        self.assertEqual(item.tags, ("работа", "отчеты"))
        self.assertEqual(item.project, "1С")
        self.assertEqual(item.sources, ("s1",))
        self.assertEqual(item.database_id, "kb-db")
        self.assertEqual(knowledge.count_items(db_path=self.db_path), 2)

        # Связь из Notion стала двусторонней в операционном слое.
        self.assertEqual(set(knowledge.related_ids("k1", db_path=self.db_path)), {"k2"})
        self.assertEqual(set(knowledge.related_ids("k2", db_path=self.db_path)), {"k1"})

        # Исчезнувшая/архивная страница удаляется из индекса.
        knowledge.refresh_from_pages(
            [knowledge_page("k1", "Тезис о 1С"), knowledge_page("k2", "Вторая", archived=True)],
            "kb-db",
            db_path=self.db_path,
        )
        self.assertIsNone(knowledge.get_item("k2", db_path=self.db_path))
        self.assertEqual(knowledge.count_items(db_path=self.db_path), 1)

    def test_update_body_and_list_filters(self):
        knowledge.refresh_from_pages(
            [
                knowledge_page("k1", "Статья", kind="Статья", status="Актуально", project="1С"),
                knowledge_page("k2", "Заметка", kind="Заметка", status="Устарело"),
            ],
            "kb-db",
            db_path=self.db_path,
        )
        self.assertTrue(
            knowledge.update_body(
                "k1", "## Раздел\nАбзац с текстом", db_path=self.db_path
            )
        )
        item = knowledge.get_item("k1", db_path=self.db_path)
        self.assertIn("Абзац с текстом", item.body)
        self.assertEqual(item.blocks[0].type, knowledge.BLOCK_HEADING_2)
        self.assertTrue(
            knowledge.update_body(
                "k1",
                "",
                blocks=[{"type": "quote", "text": "Только блок"}],
                db_path=self.db_path,
            )
        )
        self.assertEqual(knowledge.get_item("k1", db_path=self.db_path).blocks[0].type, "quote")
        self.assertFalse(knowledge.update_body("missing", "x", db_path=self.db_path))

        self.assertEqual([i.page_id for i in knowledge.list_items(kind="Заметка", db_path=self.db_path)], ["k2"])
        self.assertEqual([i.page_id for i in knowledge.list_items(status="Устарело", db_path=self.db_path)], ["k2"])
        self.assertEqual([i.page_id for i in knowledge.list_items(project="1с", db_path=self.db_path)], ["k1"])
        self.assertEqual(knowledge.count_items(kind="Статья", db_path=self.db_path), 1)
        self.assertEqual(knowledge.list_items(limit=0, db_path=self.db_path), [])

    def test_set_status(self):
        knowledge.refresh_from_pages([knowledge_page("k1", "Статья")], "kb-db", db_path=self.db_path)
        self.assertTrue(knowledge.set_status("k1", "устарело", db_path=self.db_path))
        self.assertEqual(
            knowledge.get_item("k1", db_path=self.db_path).status, knowledge.STATUS_OUTDATED
        )
        with self.assertRaises(ValueError):
            knowledge.set_status("k1", "неизвестный", db_path=self.db_path)
        self.assertFalse(knowledge.set_status("missing", "Архив", db_path=self.db_path))


class KnowledgeRelationsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db_path = Path(tmp.name) / "assistant.db"

    def test_relations_are_bidirectional_and_idempotent(self):
        self.assertTrue(
            knowledge.add_relation("a", "b", "развивает", db_path=self.db_path)
        )
        self.assertFalse(
            knowledge.add_relation("a", "b", "развивает", db_path=self.db_path)
        )
        # Обратная запись той же связи не создаёт дубль.
        self.assertFalse(
            knowledge.add_relation("b", "a", "развивает", db_path=self.db_path)
        )
        self.assertEqual(knowledge.related_ids("a", db_path=self.db_path), ("b",))
        self.assertEqual(knowledge.related_ids("b", db_path=self.db_path), ("a",))

        outgoing = knowledge.list_relations("a", db_path=self.db_path)
        self.assertEqual(len(outgoing), 1)
        self.assertEqual(outgoing[0].relation_type, knowledge.RELATION_DEVELOPS)
        incoming = knowledge.list_relations("b", db_path=self.db_path)
        self.assertEqual(len(incoming), 1)
        self.assertEqual(incoming[0].source_page_id, "a")

        self.assertTrue(
            knowledge.add_relation("a", "b", "уточняет", db_path=self.db_path)
        )
        self.assertEqual(len(knowledge.list_relations("a", db_path=self.db_path)), 2)
        self.assertEqual(
            len(
                knowledge.list_relations(
                    "a", relation_type="уточняет", db_path=self.db_path
                )
            ),
            1,
        )

    def test_remove_relation_and_validation(self):
        knowledge.add_relation("a", "b", db_path=self.db_path)
        self.assertEqual(knowledge.remove_relation("b", "a", db_path=self.db_path), 1)
        self.assertEqual(knowledge.related_ids("a", db_path=self.db_path), ())
        self.assertEqual(
            knowledge.remove_relation("a", "b", db_path=self.db_path), 0
        )
        knowledge.add_relation("a", "c", "дублирует", db_path=self.db_path)
        self.assertEqual(
            knowledge.remove_relation(
                "a", "c", "дублирует", db_path=self.db_path
            ),
            1,
        )
        with self.assertRaises(ValueError):
            knowledge.add_relation("a", "a", db_path=self.db_path)
        with self.assertRaises(ValueError):
            knowledge.add_relation("a", "b", "неизвестно", db_path=self.db_path)
        with self.assertRaises(ValueError):
            knowledge.add_relation("", "b", db_path=self.db_path)

    def test_refresh_does_not_duplicate_typed_relations(self):
        knowledge.refresh_from_pages(
            [knowledge_page("a", "A", relations=("b",)), knowledge_page("b", "B", relations=("a",))],
            "kb-db",
            db_path=self.db_path,
        )
        relations = knowledge.list_relations("a", db_path=self.db_path)
        self.assertEqual(len(relations), 1)


class KnowledgeSyncTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db_path = Path(tmp.name) / "assistant.db"

    def test_sync_database_updates_knowledge_index_and_body(self):
        pages = [
            knowledge_page(
                "k1",
                "Тезис о 1С",
                kind="Статья",
                status="Актуально",
                tags=("работа",),
                project="1С",
                sources=("s1",),
                relations=("k2",),
            ),
            knowledge_page("k2", "Вторая статья", kind="Заметка", status="Черновик"),
        ]
        with mock.patch.object(search_sync.config, "NOTION_DB_ID", "tasks-db"), \
             mock.patch.object(search_sync.config, "KNOWLEDGE_DB_ID", "kb-db"), \
             mock.patch.object(search_sync.notion, "query_database", return_value=pages), \
             mock.patch.object(
                 search_sync.notion, "get_page_content", return_value="## Раздел\nТекст статьи"
             ):
            results = search_sync.sync_database("kb-db", db_path=self.db_path)

        self.assertTrue(results.ok)
        items = knowledge.list_items(db_path=self.db_path)
        self.assertEqual({item.page_id for item in items}, {"k1", "k2"})
        item = knowledge.get_item("k1", db_path=self.db_path)
        self.assertEqual(item.title, "Тезис о 1С")
        self.assertEqual(item.kind, knowledge.KIND_ARTICLE)
        self.assertEqual(item.project, "1С")
        self.assertEqual(item.sources, ("s1",))
        self.assertIn("Текст статьи", item.body)
        self.assertEqual(item.blocks[0].type, knowledge.BLOCK_HEADING_2)
        self.assertEqual(knowledge.related_ids("k1", db_path=self.db_path), ("k2",))


if __name__ == "__main__":
    unittest.main()
