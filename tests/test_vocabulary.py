"""Тесты 3.2: словари категорий/тегов/типов связей в конфиге и команда /vocab."""
import json
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

import config
import main
from core import knowledge, vocabulary
from core.vocabulary import Vocabulary


class VocabularyLoaderTests(unittest.TestCase):
    def test_missing_file_returns_defaults_with_relation_types(self):
        vocab = vocabulary.load_vocabulary(Path(tempfile.gettempdir()) / "no-such-vocab-32.json")
        self.assertIn("Работа", vocab.categories)
        self.assertIn("дом", vocab.tags)
        self.assertEqual(vocab.relation_types, vocabulary.DEFAULT_RELATION_TYPES)
        self.assertIn("развивает", vocab.relation_types)

    def test_file_overrides_all_sections(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "vocab.json"
            path.write_text(
                json.dumps(
                    {
                        "categories": ["Дом", "Работа"],
                        "tags": ["Кот", "Дом"],
                        "relation_types": ["Связано", "Основано"],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            vocab = vocabulary.load_vocabulary(path)
        self.assertEqual(vocab.categories, ("Дом", "Работа"))
        self.assertEqual(vocab.tags, ("кот", "дом"))
        self.assertEqual(vocab.relation_types, ("связано", "основано"))

    def test_file_without_relation_types_uses_defaults(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "vocab.json"
            path.write_text(
                json.dumps({"categories": ["Входящие"], "tags": ["a"]}), encoding="utf-8"
            )
            vocab = vocabulary.load_vocabulary(path)
        self.assertEqual(vocab.relation_types, vocabulary.DEFAULT_RELATION_TYPES)

    def test_save_and_load_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "nested" / "vocab.json"
            original = Vocabulary(
                categories=("Работа", "Входящие"),
                tags=("работа", "дом"),
                relation_types=("связано", "основано"),
            )
            saved = vocabulary.save_vocabulary(original, path)
            self.assertEqual(saved, path)
            loaded = vocabulary.load_vocabulary(path)
            self.assertEqual(loaded, original)
            raw = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(raw["relation_types"], ["связано", "основано"])
            self.assertFalse(list(path.parent.glob("*.tmp")))


class VocabularyEditingTests(unittest.TestCase):
    def setUp(self):
        self.vocab = Vocabulary(
            categories=("Работа", "Входящие"),
            tags=("работа", "дом"),
            relation_types=("связано", "развивает"),
        )

    def test_resolve_section_aliases(self):
        self.assertEqual(vocabulary.resolve_section("категория"), "categories")
        self.assertEqual(vocabulary.resolve_section("Category"), "categories")
        self.assertEqual(vocabulary.resolve_section("тег"), "tags")
        self.assertEqual(vocabulary.resolve_section("relation"), "relation_types")
        self.assertEqual(vocabulary.resolve_section("связь"), "relation_types")
        self.assertIsNone(vocabulary.resolve_section("неизвестно"))

    def test_add_entry(self):
        updated = vocabulary.add_entry(self.vocab, "категория", "  Учеба  ")
        self.assertEqual(updated.categories, ("Работа", "Входящие", "Учеба"))
        updated = vocabulary.add_entry(updated, "тег", " Кот ")
        self.assertEqual(updated.tags, ("работа", "дом", "кот"))
        updated = vocabulary.add_entry(updated, "связь", "Основано")
        self.assertEqual(updated.relation_types, ("связано", "развивает", "основано"))
        # Исходный словарь не меняется (frozen).
        self.assertEqual(self.vocab.tags, ("работа", "дом"))

    def test_add_entry_rejects_duplicates_and_unknown_section(self):
        with self.assertRaises(ValueError):
            vocabulary.add_entry(self.vocab, "тег", "ДОМ")
        with self.assertRaises(ValueError):
            vocabulary.add_entry(self.vocab, "тег", "   ")
        with self.assertRaises(ValueError):
            vocabulary.add_entry(self.vocab, "марс", "x")

    def test_remove_entry(self):
        updated = vocabulary.remove_entry(self.vocab, "тег", "ДОМ")
        self.assertEqual(updated.tags, ("работа",))
        updated = vocabulary.remove_entry(updated, "связь", "развивает")
        self.assertEqual(updated.relation_types, ("связано",))
        updated = vocabulary.remove_entry(updated, "категория", "работа")
        self.assertEqual(updated.categories, ("Входящие",))
        with self.assertRaises(ValueError):
            vocabulary.remove_entry(self.vocab, "тег", "нет-такого")
        with self.assertRaises(ValueError):
            vocabulary.remove_entry(self.vocab, "марс", "x")

    def test_format_vocabulary_lists_all_sections(self):
        text = vocabulary.format_vocabulary(self.vocab)
        self.assertIn("Категории", text)
        self.assertIn("Работа", text)
        self.assertIn("Теги", text)
        self.assertIn("дом", text)
        self.assertIn("Типы связей", text)
        self.assertIn("развивает", text)
        self.assertIn("/vocab add", vocabulary.VOCAB_HELP)

    def test_knowledge_uses_vocabulary_relation_types(self):
        vocab = Vocabulary(
            categories=("Входящие",),
            tags=("дом",),
            relation_types=("связано", "основано"),
        )
        self.assertEqual(
            knowledge.resolve_relation_type("основано", vocab), "основано"
        )
        self.assertIsNone(knowledge.resolve_relation_type("развивает", vocab))
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db_path = Path(tmp.name) / "assistant.db"
        self.assertTrue(
            knowledge.add_relation(
                "a", "b", "основано", vocabulary=vocab, db_path=db_path
            )
        )
        self.assertEqual(
            knowledge.list_relations("b", db_path=db_path)[0].relation_type, "основано"
        )
        with self.assertRaises(ValueError):
            knowledge.add_relation(
                "a", "c", "развивает", vocabulary=vocab, db_path=db_path
            )


class VocabCommandTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.vocab_path = Path(tmp.name) / "vocabulary.json"
        self.vocab_path.write_text(
            json.dumps(
                {
                    "categories": ["Работа", "Входящие"],
                    "tags": ["работа", "дом"],
                    "relation_types": ["связано", "развивает"],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        for patcher in (
            mock.patch.object(config, "ALLOWED_USER_ID", "123"),
            mock.patch.object(config, "VOCABULARY_PATH", self.vocab_path),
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

    async def test_vocab_without_args_shows_all_sections(self):
        await main.cmd_vocab(self._update(), self.context)
        texts = self._sent_texts()
        self.assertEqual(len(texts), 2)
        self.assertIn("Категории", texts[0])
        self.assertIn("дом", texts[0])
        self.assertIn("развивает", texts[0])
        self.assertIn("/vocab add", texts[1])

    async def test_vocab_add_and_remove_tag_persists(self):
        self.context.args = ["add", "тег", "Кот"]
        await main.cmd_vocab(self._update(), self.context)
        saved = vocabulary.load_vocabulary(self.vocab_path)
        self.assertIn("кот", saved.tags)
        self.assertIn("Добавлено", self._sent_texts()[-1])

        self.context.bot.send_message.await_args_list.clear()
        self.context.args = ["remove", "тег", "кот"]
        await main.cmd_vocab(self._update(), self.context)
        saved = vocabulary.load_vocabulary(self.vocab_path)
        self.assertNotIn("кот", saved.tags)
        self.assertIn("Удалено", self._sent_texts()[-1])

    async def test_vocab_add_category_and_relation(self):
        self.context.args = ["add", "категория", "Учеба"]
        await main.cmd_vocab(self._update(), self.context)
        self.context.args = ["добавить", "связь", "Основано"]
        await main.cmd_vocab(self._update(), self.context)
        saved = vocabulary.load_vocabulary(self.vocab_path)
        self.assertIn("Учеба", saved.categories)
        self.assertIn("основано", saved.relation_types)

    async def test_vocab_errors_are_reported(self):
        self.context.args = ["add", "тег", "дом"]
        await main.cmd_vocab(self._update(), self.context)
        self.assertIn("уже есть", self._sent_texts()[-1])

        self.context.bot.send_message.await_args_list.clear()
        self.context.args = ["remove", "тег", "нет-такого"]
        await main.cmd_vocab(self._update(), self.context)
        self.assertIn("нет в словаре", self._sent_texts()[-1])

        self.context.bot.send_message.await_args_list.clear()
        self.context.args = ["add", "тег"]
        await main.cmd_vocab(self._update(), self.context)
        self.assertIn("/vocab add", self._sent_texts()[-1])

        self.context.bot.send_message.await_args_list.clear()
        self.context.args = ["что-то-непонятное"]
        await main.cmd_vocab(self._update(), self.context)
        self.assertIn("/vocab add", self._sent_texts()[-1])

    async def test_vocab_denies_other_user(self):
        self.context.args = ["add", "тег", "кот"]
        await main.cmd_vocab(self._update(user_id=999), self.context)
        self.context.bot.send_message.assert_not_awaited()
        saved = vocabulary.load_vocabulary(self.vocab_path)
        self.assertNotIn("кот", saved.tags)


if __name__ == "__main__":
    unittest.main()
