"""Тесты 1.3: карточка «что создано» с кнопками «Открыть»/«Отменить» и undo."""
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

import config
import main
from core import operations


class UndoTests(unittest.IsolatedAsyncioTestCase):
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

    def _chat_update(self):
        return types.SimpleNamespace(
            effective_user=types.SimpleNamespace(id=123),
            effective_chat=types.SimpleNamespace(id=123),
        )

    def _callback_update(self, data):
        query = types.SimpleNamespace(
            data=data,
            answer=mock.AsyncMock(),
            edit_message_text=mock.AsyncMock(),
            message=types.SimpleNamespace(message_id=7, text="card"),
        )
        return types.SimpleNamespace(
            effective_user=types.SimpleNamespace(id=123),
            effective_chat=types.SimpleNamespace(id=123),
            callback_query=query,
        )

    @staticmethod
    def _buttons(reply_markup):
        return [button for row in reply_markup.inline_keyboard for button in row]

    async def test_voice_save_shows_card_with_open_and_undo_buttons(self):
        llm_resp = {
            "intent": "save",
            "items": [{
                "kind": "task",
                "title": "Купить молоко",
                "category": "Покупки",
                "details": "Купить молоко",
                "tags": ["дом"],
                "date": None,
                "confidence": 0.95,
                "isolated": False,
            }],
        }
        created_page = {"id": "page-1", "url": "https://notion.so/page-1"}
        with mock.patch.object(
            main.voice, "transcribe_voice", new=mock.AsyncMock(return_value="Купить молоко")
        ), mock.patch.object(main.llm, "analyze_text", return_value=llm_resp), \
             mock.patch.object(main.notion, "create_task", return_value=created_page):
            await main.handle_voice(self._voice_update(), self.context)

        last_edit = self.context.bot.edit_message_text.await_args
        markup = last_edit.kwargs.get("reply_markup")
        self.assertIsNotNone(markup)
        buttons = self._buttons(markup)
        open_buttons = [b for b in buttons if b.url]
        undo_buttons = [b for b in buttons if b.callback_data]
        self.assertEqual(len(open_buttons), 1)
        self.assertEqual(open_buttons[0].url, "https://notion.so/page-1")
        self.assertIn("Открыть", open_buttons[0].text)
        self.assertEqual(len(undo_buttons), 1)
        self.assertIn("Отменить", undo_buttons[0].text)
        self.assertTrue(undo_buttons[0].callback_data.startswith("undo:"))

        op = operations.last_active_operation(db_path=self.db_path)
        self.assertEqual(op.kind, operations.KIND_CREATE_TASKS)
        self.assertEqual(op.payload["items"][0]["page_id"], "page-1")
        self.assertEqual(undo_buttons[0].callback_data, f"undo:{op.id}")

    async def test_undo_callback_archives_created_pages(self):
        op = operations.log_operation(
            operations.KIND_CREATE_TASKS,
            {"items": [
                {"page_id": "p1", "title": "A", "url": "u1"},
                {"page_id": "p2", "title": "B", "url": "u2"},
            ]},
            db_path=self.db_path,
        )
        update = self._callback_update(f"undo:{op.id}")
        with mock.patch.object(main.notion, "archive_page", return_value=True) as archive:
            await main.handle_undo_callback(update, self.context)

        archive.assert_any_call("p1")
        archive.assert_any_call("p2")
        self.assertEqual(
            operations.get_operation(op.id, db_path=self.db_path).status,
            operations.STATUS_UNDONE,
        )
        update.callback_query.edit_message_text.assert_awaited_once()
        shown = update.callback_query.edit_message_text.await_args.kwargs["text"]
        self.assertIn("Отменено", shown)

    async def test_undo_callback_is_idempotent(self):
        op = operations.log_operation(
            operations.KIND_CREATE_TASKS,
            {"items": [{"page_id": "p1", "url": "u1"}]},
            db_path=self.db_path,
        )
        operations.mark_undone(op.id, db_path=self.db_path)
        update = self._callback_update(f"undo:{op.id}")
        with mock.patch.object(main.notion, "archive_page") as archive:
            await main.handle_undo_callback(update, self.context)

        archive.assert_not_called()
        update.callback_query.answer.assert_awaited_once()
        self.assertIn("Уже отменено", update.callback_query.answer.await_args.args[0])
        update.callback_query.edit_message_text.assert_not_called()

    async def test_undo_callback_unknown_operation(self):
        update = self._callback_update("undo:missing")
        await main.handle_undo_callback(update, self.context)

        update.callback_query.answer.assert_awaited_once()
        self.assertEqual(update.callback_query.answer.await_args.kwargs.get("show_alert"), True)

    async def test_cmd_undo_restores_previous_status(self):
        op = operations.log_operation(
            operations.KIND_UPDATE_STATUS,
            {"page_id": "p9", "previous_status": "Not started", "new_status": "Done"},
            db_path=self.db_path,
        )
        with mock.patch.object(main.notion, "update_status", return_value=True) as upd:
            await main.cmd_undo(self._chat_update(), self.context)

        upd.assert_called_once_with("p9", "Not started", True)
        self.assertEqual(
            operations.get_operation(op.id, db_path=self.db_path).status,
            operations.STATUS_UNDONE,
        )
        reply = self.context.bot.send_message.await_args.kwargs["text"]
        self.assertIn("Статус возвращён", reply)

    async def test_cmd_undo_without_operations(self):
        await main.cmd_undo(self._chat_update(), self.context)
        reply = self.context.bot.send_message.await_args.kwargs["text"]
        self.assertIn("нечего", reply)

    async def test_update_status_intent_creates_undoable_card(self):
        llm_resp = {"intent": "update_status", "target_task": "молоко", "new_status": "Done"}
        changed = {
            "page_id": "p9",
            "title": "Купить молоко",
            "url": "https://notion.so/p9",
            "previous_status": "Not started",
            "new_status": "Done",
        }
        with mock.patch.object(
            main.voice, "transcribe_voice", new=mock.AsyncMock(return_value="Молоко готово")
        ), mock.patch.object(main.llm, "analyze_text", return_value=llm_resp), \
             mock.patch.object(main.notion, "change_task_status", return_value=changed):
            await main.handle_voice(self._voice_update(), self.context)

        markup = self.context.bot.edit_message_text.await_args.kwargs.get("reply_markup")
        self.assertIsNotNone(markup)
        buttons = self._buttons(markup)
        self.assertTrue(any(b.url == "https://notion.so/p9" for b in buttons))
        self.assertTrue(
            any(b.callback_data and b.callback_data.startswith("undo:") for b in buttons)
        )

        op = operations.last_active_operation(db_path=self.db_path)
        self.assertEqual(op.kind, operations.KIND_UPDATE_STATUS)
        self.assertEqual(op.payload["previous_status"], "Not started")


if __name__ == "__main__":
    unittest.main()
