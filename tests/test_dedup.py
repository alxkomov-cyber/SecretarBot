"""Тесты 3.3: дедупликация знаний — поиск похожих, слияние/обновление вместо дубля."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from core import dedup, knowledge
from core.vocabulary import Vocabulary

VOCAB = Vocabulary(
    categories=("Работа", "Личное", "Идея", "Покупки", "Обучение", "Входящие"),
    tags=("дом", "работа", "проекты", "отчеты", "1с"),
)


class DedupSearchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db_path = Path(tmp.name) / "assistant.db"

    def _add_item(
        self,
        page_id,
        title,
        *,
        body="",
        tags=(),
        project=None,
        sources=(),
        status=knowledge.STATUS_ACTUAL,
        blocks=(),
    ):
        knowledge.upsert_item(
            page_id,
            "kb-db",
            title=title,
            status=status,
            tags=tags,
            project=project,
            sources=sources,
            blocks=blocks or ([{"type": "paragraph", "text": body}] if body else []),
            body=body,
            db_path=self.db_path,
        )

    def _draft(self, title, *, content="", tags=(), project=None, sources=(), status="Актуально"):
        raw = {"title": title, "status": status, "tags": list(tags), "project": project,
               "sources": list(sources)}
        if content:
            raw["content"] = content
        return knowledge.validate_knowledge(raw, VOCAB)

    def test_empty_base_creates(self):
        decision = dedup.find_duplicates(self._draft("Отчёты в 1С"), db_path=self.db_path)
        self.assertEqual(decision.action, dedup.ACTION_CREATE)
        self.assertIsNone(decision.candidate)
        self.assertEqual(decision.candidates, ())

    def test_exact_title_is_duplicate(self):
        self._add_item("k1", "Отчёты в 1С сдаются до 25 числа", body="Текст")
        decision = dedup.find_duplicates(
            self._draft("отчеты в 1с сдаются до 25 числа"), db_path=self.db_path
        )
        self.assertEqual(decision.action, dedup.ACTION_MERGE)
        self.assertEqual(decision.candidate.page_id, "k1")
        self.assertTrue(decision.candidate.is_duplicate)
        self.assertIn("совпадает тезис", decision.candidate.reasons)

    def test_rephrased_article_is_duplicate_by_similarity(self):
        self._add_item("k1", "Отчёты в 1С сдаются до 25 числа", body="Отчеты сдаются до 25 числа")
        decision = dedup.find_duplicates(
            self._draft(
                "Отчетность в 1С: сроки сдачи отчетов до 25 числа",
                content="Отчеты в 1С сдаются до 25 числа",
            ),
            db_path=self.db_path,
        )
        self.assertEqual(decision.action, dedup.ACTION_MERGE)
        self.assertEqual(decision.candidate.page_id, "k1")
        self.assertTrue(
            any("сходство текста" in reason for reason in decision.candidate.reasons)
        )

    def test_moderately_similar_goes_to_review(self):
        self._add_item("k1", "Как оформить кредит Андрея")
        decision = dedup.find_duplicates(
            self._draft("Оформление кредита Андрея: бланки и ссылки"), db_path=self.db_path
        )
        self.assertEqual(decision.action, dedup.ACTION_REVIEW)
        self.assertEqual(decision.candidate.page_id, "k1")
        self.assertFalse(decision.candidate.is_duplicate)

    def test_unrelated_text_creates(self):
        self._add_item("k1", "Отчёты в 1С сдаются до 25 числа")
        decision = dedup.find_duplicates(
            self._draft("Рецепт борща: свекла, капуста, картофель"), db_path=self.db_path
        )
        self.assertEqual(decision.action, dedup.ACTION_CREATE)
        self.assertEqual(decision.candidates, ())

    def test_shared_sources_are_reported_and_trigger_merge(self):
        self._add_item(
            "k1",
            "Отчёт по продажам за март",
            body="Выручка выросла на 10 процентов",
            sources=("src-1",),
            tags=("работа",),
        )
        draft = self._draft(
            "Отчёт по продажам",
            content="Выручка выросла на 10 процентов",
            sources=("src-1",),
            tags=("работа",),
        )
        decision = dedup.find_duplicates(draft, db_path=self.db_path)
        self.assertEqual(decision.action, dedup.ACTION_MERGE)
        self.assertEqual(decision.candidate.shared_sources, ("src-1",))
        self.assertIn("работа", decision.candidate.shared_tags)
        self.assertTrue(any("общие источники" in reason for reason in decision.candidate.reasons))

    def test_archived_items_are_ignored(self):
        self._add_item("k1", "Отчёты в 1С сдаются до 25 числа", status=knowledge.STATUS_ARCHIVED)
        decision = dedup.find_duplicates(
            self._draft("Отчёты в 1С сдаются до 25 числа"), db_path=self.db_path
        )
        self.assertEqual(decision.action, dedup.ACTION_CREATE)


class MergeDraftTests(unittest.TestCase):
    def _item(self, **overrides):
        values = dict(
            page_id="k1",
            database_id="kb-db",
            title="Отчёты в 1С",
            kind=knowledge.KIND_ARTICLE,
            status=knowledge.STATUS_OUTDATED,
            tags=("работа",),
            project=None,
            sources=("s1",),
            body="Старый абзац",
            blocks=(knowledge.KnowledgeBlock(knowledge.BLOCK_PARAGRAPH, "Старый абзац"),),
            url="https://notion.so/k1",
            last_edited_time="",
            indexed_at="",
        )
        values.update(overrides)
        return knowledge.KnowledgeItem(**values)

    def test_merge_combines_tags_sources_and_new_blocks_only(self):
        existing = self._item()
        draft = knowledge.validate_knowledge(
            {
                "title": "Другой тезис",
                "status": "Актуально",
                "tags": ["работа", "отчеты", "1с"],
                "project": "1С",
                "sources": ["s1", "s2"],
                "blocks": [
                    {"type": "paragraph", "text": "Старый абзац"},
                    {"type": "paragraph", "text": "Новый абзац"},
                    {"type": "quote", "text": "Старый абзац"},
                ],
            },
            VOCAB,
        )
        merged = dedup.merge_draft(existing, draft)
        self.assertEqual(merged.title, "Отчёты в 1С")  # тезис существующего сохраняется
        self.assertEqual(merged.status, knowledge.STATUS_ACTUAL)  # устаревшее обновляется
        self.assertEqual(merged.tags, ("работа", "отчеты", "1с"))
        self.assertEqual(merged.project, "1С")
        self.assertEqual(merged.sources, ("s1", "s2"))
        self.assertEqual(
            [(b.type, b.text) for b in merged.new_blocks],
            [
                (knowledge.BLOCK_PARAGRAPH, "Новый абзац"),
                (knowledge.BLOCK_QUOTE, "Старый абзац"),
            ],
        )
        self.assertEqual(len(merged.blocks), 3)

    def test_merge_keeps_actual_status_and_default_title_replaced(self):
        existing = self._item(title="Без названия", status=knowledge.STATUS_ACTUAL)
        draft = knowledge.validate_knowledge(
            {"title": "Новый тезис", "status": "Черновик"}, VOCAB
        )
        merged = dedup.merge_draft(existing, draft)
        self.assertEqual(merged.title, "Новый тезис")
        self.assertEqual(merged.status, knowledge.STATUS_ACTUAL)


class SaveDraftTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db_path = Path(tmp.name) / "assistant.db"

    def test_save_draft_merges_duplicate_and_updates_existing(self):
        knowledge.upsert_item(
            "k1",
            "kb-db",
            title="Отчёты в 1С сдаются до 25 числа",
            status=knowledge.STATUS_OUTDATED,
            tags=("работа",),
            project="1С",
            sources=("s1",),
            blocks=[{"type": "paragraph", "text": "Старый текст"}],
            body="Старый текст",
            db_path=self.db_path,
        )
        draft = knowledge.validate_knowledge(
            {
                "title": "Отчёты в 1С сдаются до 25 числа",
                "status": "Актуально",
                "tags": ["работа", "отчеты"],
                "project": "1С",
                "sources": ["s1", "s2"],
                "blocks": [
                    {"type": "paragraph", "text": "Старый текст"},
                    {"type": "paragraph", "text": "Новый текст"},
                ],
            },
            VOCAB,
        )
        with mock.patch.object(dedup.notion, "update_knowledge_record") as update, \
             mock.patch.object(dedup.notion, "create_knowledge_page") as create:
            result = dedup.save_draft(draft, db_path=self.db_path)

        create.assert_not_called()
        update.assert_called_once()
        args = update.call_args.args
        kwargs = update.call_args.kwargs
        self.assertEqual(args[0], "k1")
        self.assertEqual(kwargs["status"], knowledge.STATUS_ACTUAL)
        self.assertEqual(kwargs["tags"], ["работа", "отчеты"])
        self.assertEqual(kwargs["source_ids"], ["s1", "s2"])
        self.assertEqual(
            kwargs["append_blocks"], [{"type": "paragraph", "text": "Новый текст"}]
        )
        self.assertEqual(result.action, "merged")
        self.assertEqual(result.merged_into, "k1")
        self.assertEqual(result.page_id, "k1")

        item = knowledge.get_item("k1", db_path=self.db_path)
        self.assertEqual(item.status, knowledge.STATUS_ACTUAL)
        self.assertEqual(item.tags, ("работа", "отчеты"))
        self.assertEqual(item.sources, ("s1", "s2"))
        self.assertIn("Новый текст", item.body)
        self.assertEqual(len(item.blocks), 2)

    def test_save_draft_creates_new_and_upserts_local_item(self):
        created_page = {
            "id": "new-page",
            "url": "https://notion.so/new-page",
            "last_edited_time": "2026-12-29T12:00:00.000Z",
        }
        draft = knowledge.validate_knowledge(
            {
                "title": "Рецепт борща",
                "type": "Заметка",
                "status": "Черновик",
                "tags": ["дом"],
                "project": "Дом",
                "sources": ["s1"],
                "content": "## Состав\nСвекла, капуста, картофель",
            },
            VOCAB,
        )
        with mock.patch.object(
            dedup.notion, "create_knowledge_page", return_value=created_page
        ) as create:
            result = dedup.save_draft(draft, database_id="kb-db", db_path=self.db_path)

        create.assert_called_once()
        kwargs = create.call_args.kwargs
        self.assertEqual(kwargs["kind"], knowledge.KIND_NOTE)
        self.assertEqual(kwargs["status"], knowledge.STATUS_DRAFT)
        self.assertEqual(kwargs["tags"], ["дом"])
        self.assertEqual(kwargs["project"], "Дом")
        self.assertEqual(kwargs["source_ids"], ["s1"])
        self.assertEqual(
            kwargs["blocks"][0], {"type": "heading_2", "text": "Состав"}
        )
        self.assertEqual(result.action, "created")
        self.assertEqual(result.page_id, "new-page")
        self.assertEqual(result.url, "https://notion.so/new-page")

        item = knowledge.get_item("new-page", db_path=self.db_path)
        self.assertEqual(item.title, "Рецепт борща")
        self.assertEqual(item.kind, knowledge.KIND_NOTE)
        self.assertEqual(item.status, knowledge.STATUS_DRAFT)
        self.assertEqual(item.project, "Дом")
        self.assertEqual(item.sources, ("s1",))
        self.assertIn("Свекла", item.body)
        self.assertEqual(item.blocks[0].type, knowledge.BLOCK_HEADING_2)

    def test_save_draft_review_creates_new_and_keeps_candidates(self):
        knowledge.upsert_item(
            "k1", "kb-db", title="Как оформить кредит Андрея", db_path=self.db_path
        )
        draft = knowledge.validate_knowledge(
            {"title": "Оформление кредита Андрея: бланки и ссылки"}, VOCAB
        )
        with mock.patch.object(
            dedup.notion,
            "create_knowledge_page",
            return_value={"id": "new-2", "url": "https://notion.so/new-2"},
        ) as create:
            result = dedup.save_draft(draft, database_id="kb-db", db_path=self.db_path)

        create.assert_called_once()
        self.assertEqual(result.action, "created")
        self.assertEqual(result.candidate_ids, ("k1",))

    def test_upsert_and_update_item_roundtrip(self):
        item = knowledge.upsert_item(
            "p1",
            "kb-db",
            title="  Тезис  ",
            kind="заметка",
            status="черновик",
            tags=["Работа", "работа", "дом"],
            project=" 1С ",
            sources=["s1", "s1"],
            blocks=[{"type": "h2", "text": "Раздел"}, {"type": "quote", "text": ""}],
            db_path=self.db_path,
        )
        self.assertEqual(item.title, "Тезис")
        self.assertEqual(item.kind, knowledge.KIND_NOTE)
        self.assertEqual(item.status, knowledge.STATUS_DRAFT)
        self.assertEqual(item.tags, ("работа", "дом"))
        self.assertEqual(item.project, "1С")
        self.assertEqual(item.sources, ("s1",))
        self.assertEqual([b.type for b in item.blocks], [knowledge.BLOCK_HEADING_2])
        self.assertEqual(item.body, "## Раздел")

        updated = knowledge.update_item(
            "p1", tags=["отчеты"], project=None, db_path=self.db_path
        )
        self.assertEqual(updated.tags, ("отчеты",))
        self.assertIsNone(updated.project)
        self.assertEqual(updated.title, "Тезис")
        self.assertIsNone(
            knowledge.update_item("missing", title="X", db_path=self.db_path)
        )


if __name__ == "__main__":
    unittest.main()
