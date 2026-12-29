"""Тесты контракта triage: валидация, словарь, pending-уточнения."""
import json
import tempfile
import unittest
from pathlib import Path

from core import triage
from core.vocabulary import Vocabulary, load_vocabulary

VOCAB = Vocabulary(
    categories=("Работа", "Личное", "Идея", "Покупки", "Обучение", "Входящие"),
    tags=("дом", "работа", "идея", "покупки", "учёба"),
)


class TriageValidationTests(unittest.TestCase):
    def test_full_contract_is_normalized(self):
        raw = {
            "kind": "note",
            "title": "  Мысль о поездке  ",
            "details": "Подробности мысли",
            "date": "2026-12-31",
            "category": "путешествия",  # нет в категориях -> Входящие
            "tags": ["Дом", "неизвестный", "дом", "работа"],
            "project": "  Отпуск  ",
            "links": ["Море", "", "Море"],
            "confidence": 0.9,
            "isolated": True,
        }
        item = triage.validate_item(raw, "сырьё", VOCAB)
        self.assertEqual(item.kind, triage.KIND_NOTE)
        self.assertEqual(item.title, "Мысль о поездке")
        self.assertEqual(item.date, "2026-12-31")
        self.assertEqual(item.category, "Входящие")
        self.assertEqual(item.tags, ("дом", "работа"))
        self.assertEqual(item.project, "Отпуск")
        self.assertEqual(item.links, ("Море",))
        self.assertEqual(item.confidence, 0.9)
        self.assertTrue(item.isolated)

    def test_russian_kind_synonym_is_accepted(self):
        item = triage.validate_item(
            {"kind": "задача", "title": "Купить хлеб", "confidence": 0.9}, "купить хлеб", VOCAB
        )
        self.assertEqual(item.kind, triage.KIND_TASK)

    def test_unknown_kind_lowers_confidence_and_asks(self):
        item = triage.validate_item(
            {"kind": "загадка", "title": "X", "confidence": 0.9}, "X", VOCAB
        )
        self.assertEqual(item.kind, triage.KIND_TASK)
        self.assertLessEqual(item.confidence, 0.3)
        self.assertTrue(triage.needs_clarification(item, threshold=0.6))

    def test_missing_kind_counts_as_uncertain(self):
        item = triage.validate_item({"title": "X", "confidence": 0.99}, "X", VOCAB)
        self.assertEqual(item.kind, triage.KIND_TASK)
        self.assertTrue(triage.needs_clarification(item, threshold=0.6))

    def test_low_and_high_confidence_threshold(self):
        low = triage.validate_item({"kind": "task", "title": "X", "confidence": 0.4}, "X", VOCAB)
        high = triage.validate_item({"kind": "task", "title": "X", "confidence": 0.9}, "X", VOCAB)
        self.assertTrue(triage.needs_clarification(low, threshold=0.6))
        self.assertFalse(triage.needs_clarification(high, threshold=0.6))

    def test_invalid_date_becomes_none(self):
        for bad in ("2026-13-40", "завтра", "31.12.2026", "", None, 20261231):
            item = triage.validate_item(
                {"kind": "task", "title": "X", "date": bad, "confidence": 0.9}, "X", VOCAB
            )
            self.assertIsNone(item.date, msg=f"дата {bad!r} должна отбрасываться")

    def test_tags_filtered_by_vocabulary_and_limited(self):
        vocab = Vocabulary(categories=("Входящие",), tags=("a", "b", "c", "d", "e"))
        item = triage.validate_item(
            {"kind": "task", "title": "X", "tags": ["A", "b", "zzz", "c", "d", "e"], "confidence": 0.9},
            "X",
            vocab,
        )
        self.assertEqual(item.tags, ("a", "b", "c", "d"))

    def test_empty_vocabulary_tags_allows_normalized_tags(self):
        vocab = Vocabulary(categories=("Входящие",), tags=())
        item = triage.validate_item(
            {"kind": "task", "title": "X", "tags": [" Дом ", "Дом", "Работа"], "confidence": 0.9},
            "X",
            vocab,
        )
        self.assertEqual(item.tags, ("дом", "работа"))

    def test_title_and_details_fallbacks(self):
        item = triage.validate_item(
            {"kind": "task", "summary": "", "details": "", "confidence": 0.9},
            "Сырой текст сообщения",
            VOCAB,
        )
        self.assertEqual(item.details, "Сырой текст сообщения")
        self.assertEqual(item.title, "Сырой текст сообщения")

        item2 = triage.validate_item(
            {"kind": "task", "summary": "Сдать отчет", "details": "ок", "confidence": 0.9},
            "Сырой",
            VOCAB,
        )
        self.assertEqual(item2.title, "Сдать отчет")
        self.assertEqual(item2.details, "Сырой")

    def test_confidence_clamped_and_defaults(self):
        item = triage.validate_item({"kind": "task", "title": "X", "confidence": 7}, "X", VOCAB)
        self.assertEqual(item.confidence, 1.0)
        item = triage.validate_item({"kind": "task", "title": "X", "confidence": -3}, "X", VOCAB)
        self.assertEqual(item.confidence, 0.0)
        item = triage.validate_item({"kind": "task", "title": "X", "confidence": "abc"}, "X", VOCAB)
        self.assertEqual(item.confidence, 0.5)

    def test_validate_items_skips_garbage(self):
        raw_items = [None, "строка", 42, {"kind": "task", "title": "A", "confidence": 0.9}]
        items = triage.validate_items(raw_items, "сырьё", VOCAB)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].title, "A")
        self.assertEqual(triage.validate_items("не список", "сырьё", VOCAB), [])

    def test_links_cleaned_and_limited(self):
        raw = {
            "kind": "note",
            "title": "X",
            "confidence": 0.9,
            "links": ["1", "1", "2", "3", "4", "5", "6", ""],
        }
        item = triage.validate_item(raw, "X", VOCAB)
        self.assertEqual(item.links, ("1", "2", "3", "4", "5"))


class VocabularyLoaderTests(unittest.TestCase):
    def test_missing_file_returns_defaults(self):
        vocab = load_vocabulary(Path(tempfile.gettempdir()) / "no-such-vocab-xyz.json")
        self.assertIn("Работа", vocab.categories)
        self.assertIn("дом", vocab.tags)

    def test_file_overrides(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "vocab.json"
            path.write_text(
                json.dumps({"categories": ["Дом", "Работа"], "tags": ["Кот", "Дом"]}),
                encoding="utf-8",
            )
            vocab = load_vocabulary(path)
        self.assertEqual(vocab.categories, ("Дом", "Работа"))
        self.assertEqual(vocab.tags, ("кот", "дом"))

    def test_empty_tags_in_file_disables_tags(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "vocab.json"
            path.write_text(
                json.dumps({"categories": ["Входящие"], "tags": []}), encoding="utf-8"
            )
            vocab = load_vocabulary(path)
        self.assertEqual(vocab.tags, ())


class PendingTriageTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db_path = Path(tmp.name) / "assistant.db"

    @staticmethod
    def _item(confidence=0.4):
        return triage.TriageItem(
            kind=triage.KIND_TASK,
            title="Купить молоко",
            details="Купить молоко завтра",
            date=None,
            category="Покупки",
            tags=("дом",),
            project=None,
            links=(),
            confidence=confidence,
            isolated=False,
        )

    def test_create_get_resolve_roundtrip(self):
        pending = triage.create_pending(self._item(), "Купить молоко", db_path=self.db_path)
        self.assertEqual(pending.status, triage.STATUS_OPEN)

        stored = triage.get_pending(pending.id, db_path=self.db_path)
        self.assertEqual(stored.item["title"], "Купить молоко")
        self.assertEqual(stored.raw_text, "Купить молоко")

        self.assertTrue(
            triage.resolve_pending(pending.id, triage.KIND_IDEA, db_path=self.db_path)
        )
        resolved = triage.get_pending(pending.id, db_path=self.db_path)
        self.assertEqual(resolved.status, triage.STATUS_RESOLVED)
        self.assertEqual(resolved.resolved_kind, triage.KIND_IDEA)
        self.assertIsNotNone(resolved.resolved_at)
        self.assertFalse(
            triage.resolve_pending(pending.id, triage.KIND_NOTE, db_path=self.db_path)
        )

    def test_resolve_rejects_unknown_kind(self):
        pending = triage.create_pending(self._item(), "сырьё", db_path=self.db_path)
        with self.assertRaises(ValueError):
            triage.resolve_pending(pending.id, "unknown", db_path=self.db_path)

    def test_apply_kind_overrides_type_and_confidence(self):
        pending = triage.create_pending(self._item(), "Купить молоко", db_path=self.db_path)
        item = triage.apply_kind(pending.item, triage.KIND_IDEA, pending.raw_text, VOCAB)
        self.assertEqual(item.kind, triage.KIND_IDEA)
        self.assertEqual(item.confidence, 1.0)
        self.assertEqual(item.title, "Купить молоко")


if __name__ == "__main__":
    unittest.main()
