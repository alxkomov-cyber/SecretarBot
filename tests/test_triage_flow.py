"""Тесты 1.4: triage в потоке голоса и текста, уточняющие кнопки."""
import json
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

import config
import main
from core import inbox, operations, triage


class TriageFlowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db_path = Path(tmp.name) / "assistant.db"
        self.vocab_path = Path(tmp.name) / "vocabulary.json"
        self.vocab_path.write_text(
            json.dumps(
                {
                    "categories": ["Работа", "Личное", "Идея", "Покупки", "Обучение", "Входящие"],
                    "tags": ["дом", "работа", "покупки", "личное"],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        for patcher in (
            mock.patch.object(config, "DB_PATH", self.db_path),
            mock.patch.object(config, "ALLOWED_USER_ID", "123"),
            mock.patch.object(config, "VOCABULARY_PATH", self.vocab_path),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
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

    def _callback_update(self, data):
        query = types.SimpleNamespace(
            data=data,
            answer=mock.AsyncMock(),
            edit_message_text=mock.AsyncMock(),
            message=types.SimpleNamespace(message_id=7, text="question"),
        )
        return types.SimpleNamespace(
            effective_user=types.SimpleNamespace(id=123),
            effective_chat=types.SimpleNamespace(id=123),
            callback_query=query,
        )

    @staticmethod
    def _buttons(reply_markup):
        return [button for row in reply_markup.inline_keyboard for button in row]

    @staticmethod
    def _make_item(confidence=0.4):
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

    async def test_low_confidence_voice_save_asks_kind_buttons_and_does_not_write(self):
        llm_resp = {
            "intent": "save",
            "items": [{
                "kind": "task",
                "title": "Купить молоко",
                "details": "Купить молоко завтра",
                "category": "Покупки",
                "tags": ["дом"],
                "date": None,
                "confidence": 0.4,
            }],
        }
        with mock.patch.object(
            main.voice, "transcribe_voice", new=mock.AsyncMock(return_value="Купить молоко завтра")
        ), mock.patch.object(main.llm, "analyze_text", return_value=llm_resp), \
             mock.patch.object(main.notion, "create_task") as create_task:
            await main.handle_voice(self._voice_update(), self.context)

        create_task.assert_not_called()

        question_call = self.context.bot.send_message.await_args
        self.assertIn("Как записать", question_call.kwargs["text"])
        markup = question_call.kwargs["reply_markup"]
        buttons = self._buttons(markup)
        self.assertEqual(
            {b.callback_data.split(":")[2] for b in buttons}, set(triage.ALL_KINDS)
        )
        self.assertEqual(
            {b.text for b in buttons},
            {"Задача", "Заметка", "Идея", "Ссылка", "Событие"},
        )

        pending_id = buttons[0].callback_data.split(":")[1]
        pending = triage.get_pending(pending_id, db_path=self.db_path)
        self.assertIsNotNone(pending)
        self.assertEqual(pending.status, triage.STATUS_OPEN)
        self.assertIsNone(operations.last_active_operation(db_path=self.db_path))

    async def test_triage_callback_creates_record_and_undoable_card(self):
        pending = triage.create_pending(
            self._make_item(confidence=0.4), "Купить молоко завтра", db_path=self.db_path
        )
        update = self._callback_update(f"triage:{pending.id}:idea")
        created_page = {"id": "page-9", "url": "https://notion.so/page-9"}
        with mock.patch.object(
            main.notion, "create_task", return_value=created_page
        ) as create_task:
            await main.handle_triage_callback(update, self.context)

        create_task.assert_called_once()
        args = create_task.call_args.args
        self.assertEqual(args[0], "Купить молоко")
        self.assertEqual(args[1], "Покупки")
        self.assertEqual(args[4], ["дом"])

        stored = triage.get_pending(pending.id, db_path=self.db_path)
        self.assertEqual(stored.status, triage.STATUS_RESOLVED)
        self.assertEqual(stored.resolved_kind, "idea")

        op = operations.last_active_operation(db_path=self.db_path)
        self.assertIsNotNone(op)
        self.assertEqual(op.kind, operations.KIND_CREATE_TASKS)
        self.assertEqual(op.payload["items"][0]["page_id"], "page-9")

        update.callback_query.edit_message_text.assert_awaited_once()
        edit_kwargs = update.callback_query.edit_message_text.await_args.kwargs
        self.assertIn("Купить молоко", edit_kwargs["text"])
        markup = edit_kwargs["reply_markup"]
        buttons = self._buttons(markup)
        self.assertTrue(any(b.url == "https://notion.so/page-9" for b in buttons))
        self.assertTrue(
            any(b.callback_data and b.callback_data.startswith("undo:") for b in buttons)
        )

    async def test_triage_callback_is_idempotent(self):
        pending = triage.create_pending(self._make_item(), "сырьё", db_path=self.db_path)
        triage.resolve_pending(pending.id, "task", db_path=self.db_path)
        update = self._callback_update(f"triage:{pending.id}:task")
        with mock.patch.object(main.notion, "create_task") as create_task:
            await main.handle_triage_callback(update, self.context)

        create_task.assert_not_called()
        update.callback_query.answer.assert_awaited_once()
        self.assertIn("Уже обработано", update.callback_query.answer.await_args.args[0])

    async def test_triage_callback_unknown_pending(self):
        update = self._callback_update("triage:missing:task")
        await main.handle_triage_callback(update, self.context)

        update.callback_query.answer.assert_awaited_once()
        self.assertTrue(update.callback_query.answer.await_args.kwargs.get("show_alert"))

    async def test_text_message_is_triaged_and_saved(self):
        llm_resp = {
            "intent": "save",
            "items": [{
                "kind": "task",
                "title": "Позвонить маме",
                "details": "Позвонить маме вечером",
                "category": "Личное",
                "tags": ["личное"],
                "date": None,
                "confidence": 0.9,
            }],
        }
        update = types.SimpleNamespace(
            message=types.SimpleNamespace(
                text="Позвонить маме вечером", forward_origin=None, forward_date=None
            ),
            effective_user=types.SimpleNamespace(id=123),
            effective_chat=types.SimpleNamespace(id=123),
        )
        with mock.patch.object(
            main.llm, "analyze_text", return_value=llm_resp
        ) as analyze, mock.patch.object(
            main.notion, "create_task", return_value={"id": "p1", "url": "https://notion.so/p1"}
        ) as create_task:
            await main.handle_text(update, self.context)

        analyze.assert_called_once_with("Позвонить маме вечером")
        create_task.assert_called_once()
        self.assertEqual(create_task.call_args.args[0], "Позвонить маме")

        items = inbox.list_items(db_path=self.db_path)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].text, "Позвонить маме вечером")
        self.assertEqual(items[0].source, "text")

    async def test_voice_save_validates_tags_and_category_from_vocabulary(self):
        llm_resp = {
            "intent": "save",
            "items": [{
                "kind": "task",
                "title": "Купить молоко",
                "details": "Купить молоко",
                "category": "Марс",
                "tags": ["Дом", "невиданное"],
                "confidence": 0.9,
            }],
        }
        with mock.patch.object(
            main.voice, "transcribe_voice", new=mock.AsyncMock(return_value="Купить молоко")
        ), mock.patch.object(main.llm, "analyze_text", return_value=llm_resp), \
             mock.patch.object(
                 main.notion, "create_task", return_value={"id": "p2", "url": "https://notion.so/p2"}
             ) as create_task:
            await main.handle_voice(self._voice_update(), self.context)

        create_task.assert_called_once()
        args = create_task.call_args.args
        self.assertEqual(args[1], "Входящие")
        self.assertEqual(args[4], ["дом"])


if __name__ == "__main__":
    unittest.main()
