"""Тесты 2.3: ответы по базе (гибридный поиск → LLM с цитатами; «не знаю»)."""
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

import config
import main
from core import qa, search_index


def _index_doc(
    db_path,
    page_id="p1",
    database_id="knowledge",
    title="Отель в Сочи",
    body="Мы бронировали отель «Море» в Сочи, 12000 рублей за ночь.",
    url="https://notion.so/p1",
):
    search_index.index_document(
        page_id,
        database_id,
        title=title,
        body=body,
        url=url,
        last_edited_time="2026-12-29T10:00:00.000Z",
        db_path=db_path,
    )


class QaTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db_path = Path(tmp.name) / "assistant.db"

    def test_answer_uses_context_and_returns_cited_sources(self):
        _index_doc(self.db_path)
        seen = {}

        def fake_answer(query, context):
            seen["query"] = query
            seen["context"] = context
            return "Отель «Море» стоил 12000 рублей за ночь [1]."

        answer = qa.answer_question(
            "в каком отеле мы останавливались", db_path=self.db_path, answer_fn=fake_answer
        )
        self.assertTrue(answer.found)
        self.assertIn("[1]", answer.text)
        self.assertEqual(len(answer.sources), 1)
        self.assertEqual(answer.sources[0].title, "Отель в Сочи")
        self.assertEqual(answer.sources[0].url, "https://notion.so/p1")
        self.assertIn("[1] Отель в Сочи", seen["context"])
        self.assertIn("Море", seen["context"])
        self.assertEqual(seen["query"], "в каком отеле мы останавливались")

    def test_unknown_when_nothing_found(self):
        _index_doc(self.db_path)
        calls = []
        answer = qa.answer_question(
            "курс биткоина на марс",
            db_path=self.db_path,
            answer_fn=lambda q, c: calls.append(1) or "не должно вызываться",
        )
        self.assertFalse(answer.found)
        self.assertEqual(answer.text, qa.UNKNOWN_ANSWER)
        self.assertEqual(answer.sources, ())
        self.assertEqual(calls, [])

    def test_unknown_when_llm_returns_marker(self):
        _index_doc(self.db_path)
        answer = qa.answer_question(
            "в каком отеле", db_path=self.db_path, answer_fn=lambda q, c: "НЕ ЗНАЮ"
        )
        self.assertFalse(answer.found)
        self.assertEqual(answer.text, qa.UNKNOWN_ANSWER)
        self.assertEqual(answer.sources, ())

    def test_llm_error_is_reported_without_exception(self):
        _index_doc(self.db_path)

        def boom(query, context):
            raise RuntimeError("llm down")

        answer = qa.answer_question("отель", db_path=self.db_path, answer_fn=boom)
        self.assertFalse(answer.found)
        self.assertIn("Не удалось", answer.text)

    def test_empty_query_returns_unknown(self):
        answer = qa.answer_question("   ", db_path=self.db_path)
        self.assertFalse(answer.found)
        self.assertEqual(answer.text, qa.UNKNOWN_ANSWER)

    def test_format_answer_adds_source_links(self):
        _index_doc(self.db_path)
        answer = qa.answer_question(
            "отель", db_path=self.db_path, answer_fn=lambda q, c: "Ответ [1]."
        )
        text = qa.format_answer(answer)
        self.assertIn("Ответ [1].", text)
        self.assertIn("Источники:", text)
        self.assertIn("[Отель в Сочи](https://notion.so/p1)", text)
        self.assertEqual(
            qa.format_answer(qa.Answer(text=qa.UNKNOWN_ANSWER)), qa.UNKNOWN_ANSWER
        )

    def test_build_context_respects_doc_and_total_limits(self):
        _index_doc(self.db_path, "p1", title="Длинная", body="а" * 500)
        _index_doc(self.db_path, "p2", title="Вторая", body="б" * 500)
        hits = [
            search_index.SearchHit("p1", "knowledge", "Длинная", None, "", 1.0, ""),
            search_index.SearchHit("p2", "knowledge", "Вторая", None, "", 0.9, ""),
        ]
        context, sources = qa.build_context(
            hits, db_path=self.db_path, max_docs=3, max_doc_chars=50, max_chars=70
        )
        self.assertEqual(len(sources), 1)
        self.assertIn("[1] Длинная", context)
        self.assertNotIn("Вторая", context)


class QaFlowTests(unittest.IsolatedAsyncioTestCase):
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
        _index_doc(self.db_path)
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

    async def test_search_knowledge_intent_answers_with_citations(self):
        llm_resp = {"intent": "search_knowledge", "query_text": "в каком отеле"}
        with mock.patch.object(
            main.voice, "transcribe_voice", new=mock.AsyncMock(return_value="В каком отеле мы жили?")
        ), mock.patch.object(main.llm, "analyze_text", return_value=llm_resp), \
             mock.patch.object(
                 main.llm, "answer_with_context", return_value="Отель «Море» [1]."
             ) as answer_llm, \
             mock.patch.object(main.notion, "search_advanced") as legacy_search:
            await main.handle_voice(self._voice_update(), self.context)

        legacy_search.assert_not_called()
        answer_llm.assert_called_once()
        self.assertEqual(answer_llm.call_args.args[0], "в каком отеле")

        shown = self.context.bot.edit_message_text.await_args.kwargs["text"]
        self.assertIn("Отель «Море» [1].", shown)
        self.assertIn("Источники:", shown)
        self.assertIn("https://notion.so/p1", shown)

    async def test_search_knowledge_unknown_does_not_call_llm(self):
        llm_resp = {"intent": "search_knowledge", "query_text": "курс биткоина на марс"}
        with mock.patch.object(
            main.voice, "transcribe_voice", new=mock.AsyncMock(return_value="Курс биткоина?")
        ), mock.patch.object(main.llm, "analyze_text", return_value=llm_resp), \
             mock.patch.object(main.llm, "answer_with_context") as answer_llm:
            await main.handle_voice(self._voice_update(), self.context)

        answer_llm.assert_not_called()
        shown = self.context.bot.edit_message_text.await_args.kwargs["text"]
        self.assertEqual(shown, qa.UNKNOWN_ANSWER)


if __name__ == "__main__":
    unittest.main()
