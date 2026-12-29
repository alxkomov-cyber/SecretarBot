"""Тесты 1.2: текстовый захват в Inbox (свободный текст, пересылка, голос)."""
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

import config
import main
from core import inbox


def make_text_update(text, *, forwarded=False, user_id=123):
    message = types.SimpleNamespace(
        text=text,
        forward_origin=object() if forwarded else None,
        forward_date=None,
    )
    return types.SimpleNamespace(
        message=message,
        effective_user=types.SimpleNamespace(id=user_id),
        effective_chat=types.SimpleNamespace(id=user_id),
    )


class CaptureTests(unittest.IsolatedAsyncioTestCase):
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
                send_message=mock.AsyncMock(return_value=types.SimpleNamespace(message_id=1)),
                edit_message_text=mock.AsyncMock(),
            )
        )

    async def test_plain_text_is_saved_to_inbox(self):
        update = make_text_update("Купить молоко завтра")
        with mock.patch.object(
            main.llm, "analyze_text", return_value={"intent": "error", "error": "test"}
        ):
            await main.handle_text(update, self.context)

        items = inbox.list_items(db_path=self.db_path)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].text, "Купить молоко завтра")
        self.assertEqual(items[0].source, "text")
        self.assertEqual(items[0].status, inbox.STATUS_NEW)

        self.context.bot.send_message.assert_awaited_once()
        reply = self.context.bot.send_message.await_args.kwargs["text"]
        self.assertIn("входящие", reply)

    async def test_forwarded_text_keeps_forward_source(self):
        update = make_text_update("Пересланная ссылка", forwarded=True)
        with mock.patch.object(
            main.llm, "analyze_text", return_value={"intent": "error", "error": "test"}
        ):
            await main.handle_text(update, self.context)

        items = inbox.list_items(db_path=self.db_path)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].source, "forward")

    async def test_menu_button_is_not_saved_to_inbox(self):
        update = make_text_update("🧹 Дворник")
        with mock.patch.object(main, "cmd_clean", new=mock.AsyncMock()) as cmd_clean:
            await main.handle_text(update, self.context)

        cmd_clean.assert_awaited_once_with(update, self.context)
        self.assertEqual(inbox.count_items(db_path=self.db_path), 0)

    async def test_whitespace_text_is_not_saved(self):
        update = make_text_update("   ")
        await main.handle_text(update, self.context)

        self.assertEqual(inbox.count_items(db_path=self.db_path), 0)

    async def test_inbox_failure_is_reported_gracefully(self):
        update = make_text_update("мысль")
        with mock.patch.object(main.inbox, "add_item", side_effect=RuntimeError("db down")):
            await main.handle_text(update, self.context)

        reply = self.context.bot.send_message.await_args.kwargs["text"]
        self.assertIn("Не удалось", reply)

    async def test_voice_transcript_is_saved_before_analysis_and_keeps_full_text(self):
        transcript = "Длинная голосовая мысль. " * 300
        update = types.SimpleNamespace(
            message=types.SimpleNamespace(voice=types.SimpleNamespace(file_id="f1")),
            effective_user=types.SimpleNamespace(id=123),
            effective_chat=types.SimpleNamespace(id=123),
        )
        seen_at_analysis = {}

        def fake_analyze(text):
            # На момент вызова LLM сырьё уже должно лежать в Inbox.
            seen_at_analysis["items"] = inbox.list_items(db_path=self.db_path)
            return {"intent": "error", "error": "test"}

        with mock.patch.object(
            main.voice, "transcribe_voice", new=mock.AsyncMock(return_value=transcript)
        ), mock.patch.object(main.llm, "analyze_text", side_effect=fake_analyze):
            await main.handle_voice(update, self.context)

        items = inbox.list_items(db_path=self.db_path)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].source, "voice")
        self.assertEqual(items[0].text, transcript)
        self.assertEqual(len(seen_at_analysis["items"]), 1)
        self.assertEqual(seen_at_analysis["items"][0].text, transcript)


if __name__ == "__main__":
    unittest.main()
