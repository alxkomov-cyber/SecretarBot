"""Тесты 4.2: напоминания — время, хранилище, планировщик, команды, triage-поля."""
import tempfile
import types
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import config
import main
from core import inbox, knowledge, reminders, storage, triage
from core.vocabulary import Vocabulary

VOCAB = Vocabulary(
    categories=("Работа", "Входящие"),
    tags=("дом", "работа"),
    relation_types=("связано",),
)


class ReminderTimeTests(unittest.TestCase):
    def test_parse_local_iso_to_utc(self):
        self.assertEqual(
            reminders.parse_remind_at("2026-12-30T09:00"),
            "2026-12-30T06:00:00+00:00",
        )
        self.assertEqual(
            reminders.parse_remind_at("2026-12-30 09:00"),
            "2026-12-30T06:00:00+00:00",
        )
        self.assertEqual(
            reminders.parse_remind_at("30.12.2026 09:00"),
            "2026-12-30T06:00:00+00:00",
        )
        # Дата без времени — 09:00 локального времени.
        self.assertEqual(
            reminders.parse_remind_at("2026-12-30"),
            "2026-12-30T06:00:00+00:00",
        )
        # Явный часовой пояс учитывается.
        self.assertEqual(
            reminders.parse_remind_at("2026-12-30T12:00+03:00"),
            "2026-12-30T09:00:00+00:00",
        )

    def test_parse_invalid_raises(self):
        for bad in ("", "   ", "завтра", "2026-13-40 99:99", None, 42):
            with self.assertRaises(ValueError, msg=repr(bad)):
                reminders.parse_remind_at(bad)

    def test_format_remind_at_local(self):
        self.assertEqual(
            reminders.format_remind_at("2026-12-30T06:00:00+00:00"),
            "30.12.2026 09:00",
        )


class ReminderStorageTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db_path = Path(tmp.name) / "assistant.db"

    def test_migration_v10_tables_exist(self):
        storage.init_db(self.db_path)
        with storage.connect(self.db_path) as conn:
            names = {
                row["name"]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
            version = conn.execute("PRAGMA user_version").fetchone()[0]
        self.assertGreaterEqual(version, 10)
        self.assertEqual(version, storage.MIGRATIONS[-1][0])
        for table in ("reminders", "task_recurrences", "task_rollovers"):
            self.assertIn(table, names)

    def test_add_get_list_cancel(self):
        first = reminders.add_reminder(
            "  Купить молоко ", "2026-12-30T09:00", page_id="p1", db_path=self.db_path
        )
        second = reminders.add_reminder(
            "Позвонить маме", "2026-12-29T10:00", db_path=self.db_path
        )
        self.assertEqual(first.text, "Купить молоко")
        self.assertEqual(first.page_id, "p1")
        self.assertEqual(first.status, reminders.STATUS_PENDING)
        self.assertEqual(first.remind_at, "2026-12-30T06:00:00+00:00")
        stored = reminders.get_reminder(first.id, db_path=self.db_path)
        self.assertEqual(stored, first)

        listed = reminders.list_reminders(db_path=self.db_path)
        self.assertEqual([r.id for r in listed], [second.id, first.id])
        self.assertEqual(reminders.count_reminders(db_path=self.db_path), 2)
        self.assertEqual(reminders.count_reminders(status=reminders.STATUS_PENDING,
                                                   db_path=self.db_path), 2)

        self.assertTrue(reminders.cancel_reminder(first.id, db_path=self.db_path))
        self.assertFalse(reminders.cancel_reminder(first.id, db_path=self.db_path))
        self.assertEqual(
            reminders.get_reminder(first.id, db_path=self.db_path).status,
            reminders.STATUS_CANCELLED,
        )
        self.assertEqual(
            [r.id for r in reminders.list_reminders(status=reminders.STATUS_PENDING,
                                                    db_path=self.db_path)],
            [second.id],
        )
        self.assertEqual(reminders.list_reminders(limit=0, db_path=self.db_path), [])
        with self.assertRaises(ValueError):
            reminders.list_reminders(status="неизвестно", db_path=self.db_path)
        with self.assertRaises(ValueError):
            reminders.add_reminder("   ", "2026-12-30T09:00", db_path=self.db_path)

    def test_due_reminders_and_mark_sent(self):
        past = reminders.add_reminder("Прошлое", "2026-12-29T08:00", db_path=self.db_path)
        future = reminders.add_reminder("Будущее", "2026-12-31T08:00", db_path=self.db_path)
        cancelled = reminders.add_reminder("Отменённое", "2026-12-29T07:00", db_path=self.db_path)
        reminders.cancel_reminder(cancelled.id, db_path=self.db_path)

        now = datetime(2026, 12, 29, 9, 0, tzinfo=config.TIMEZONE)
        due = reminders.due_reminders(now=now, db_path=self.db_path)
        self.assertEqual([r.id for r in due], [past.id])
        self.assertNotIn(future.id, [r.id for r in due])

        self.assertTrue(reminders.mark_sent(past.id, db_path=self.db_path))
        self.assertFalse(reminders.mark_sent(past.id, db_path=self.db_path))
        sent = reminders.get_reminder(past.id, db_path=self.db_path)
        self.assertEqual(sent.status, reminders.STATUS_SENT)
        self.assertIsNotNone(sent.sent_at)
        self.assertEqual(reminders.due_reminders(now=now, db_path=self.db_path), [])

    def test_run_reminders_job_sends_due_once_and_retries_failures(self):
        due1 = reminders.add_reminder("Раз", "2026-12-29T08:00", db_path=self.db_path)
        reminders.add_reminder("Два", "2026-12-29T08:30", db_path=self.db_path)
        reminders.add_reminder("Потом", "2026-12-31T08:00", db_path=self.db_path)
        now = datetime(2026, 12, 29, 9, 0, tzinfo=config.TIMEZONE)
        sent_messages = []
        sent = reminders.run_reminders_job(
            sent_messages.append, now=now, db_path=self.db_path
        )
        self.assertEqual(len(sent), 2)
        self.assertEqual(sent_messages, ["⏰ Напоминание: Раз", "⏰ Напоминание: Два"])
        self.assertEqual(reminders.count_reminders(status=reminders.STATUS_SENT,
                                                   db_path=self.db_path), 2)
        # Повторный запуск ничего не отправляет.
        self.assertEqual(
            reminders.run_reminders_job(sent_messages.append, now=now, db_path=self.db_path),
            [],
        )
        self.assertEqual(len(sent_messages), 2)

        # Ошибка отправки (исключение или False) оставляет напоминание pending.
        retry = reminders.add_reminder("Повтор", "2026-12-29T10:05", db_path=self.db_path)
        later = datetime(2026, 12, 29, 10, 10, tzinfo=config.TIMEZONE)

        def boom(message):
            raise RuntimeError("network down")

        self.assertEqual(
            reminders.run_reminders_job(boom, now=later, db_path=self.db_path), []
        )
        self.assertEqual(
            reminders.get_reminder(retry.id, db_path=self.db_path).status,
            reminders.STATUS_PENDING,
        )
        self.assertEqual(
            reminders.run_reminders_job(lambda m: False, now=later, db_path=self.db_path),
            [],
        )
        self.assertEqual(
            reminders.get_reminder(retry.id, db_path=self.db_path).status,
            reminders.STATUS_PENDING,
        )
        delivered = []
        sent_retry = reminders.run_reminders_job(
            lambda m: delivered.append(m) or True, now=later, db_path=self.db_path
        )
        self.assertEqual([r.id for r in sent_retry], [retry.id])
        self.assertEqual(delivered, ["⏰ Напоминание: Повтор"])


class TriageReminderFieldsTests(unittest.TestCase):
    def test_remind_at_and_recurrence_are_validated(self):
        item = triage.validate_item(
            {
                "kind": "task", "title": "Купить молоко", "confidence": 0.9,
                "remind_at": "2026-12-30T09:00",
                "recurrence": "каждые 2 недели",
            },
            "напомни завтра в 9 купить молоко", VOCAB,
        )
        self.assertEqual(item.remind_at, "2026-12-30T09:00")
        self.assertEqual(item.recurrence, "every:2:week")

    def test_invalid_fields_become_none(self):
        item = triage.validate_item(
            {
                "kind": "task", "title": "X", "confidence": 0.9,
                "remind_at": "вечером", "recurrence": "иногда",
            },
            "X", VOCAB,
        )
        self.assertIsNone(item.remind_at)
        self.assertIsNone(item.recurrence)

    def test_date_only_remind_at_defaults_to_9am(self):
        item = triage.validate_item(
            {"kind": "task", "title": "X", "confidence": 0.9, "remind_at": "2026-12-30"},
            "X", VOCAB,
        )
        self.assertEqual(item.remind_at, "2026-12-30T09:00")


class ReminderFlowTests(unittest.IsolatedAsyncioTestCase):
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

    def _update(self, user_id=123):
        return types.SimpleNamespace(
            effective_user=types.SimpleNamespace(id=user_id),
            effective_chat=types.SimpleNamespace(id=user_id),
        )

    def _sent_texts(self):
        return [call.kwargs["text"] for call in self.context.bot.send_message.await_args_list]

    async def test_cmd_remind_creates_reminder(self):
        self.context.args = ["2026-12-30", "09:00", "Купить", "молоко"]
        await main.cmd_remind(self._update(), self.context)
        text = self._sent_texts()[-1]
        self.assertIn("30.12.2026 09:00", text)
        self.assertIn("Купить молоко", text)
        items = reminders.list_reminders(db_path=self.db_path)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].text, "Купить молоко")

        self.context.args = ["2026-12-31T10:30", "Позвонить"]
        await main.cmd_remind(self._update(), self.context)
        self.assertEqual(reminders.count_reminders(db_path=self.db_path), 2)

    async def test_cmd_remind_usage_and_bad_time(self):
        self.context.args = []
        await main.cmd_remind(self._update(), self.context)
        self.assertIn("/remind", self._sent_texts()[-1])

        self.context.args = ["завтра", "купить"]
        await main.cmd_remind(self._update(), self.context)
        self.assertIn("Не удалось разобрать", self._sent_texts()[-1])
        self.assertEqual(reminders.count_reminders(db_path=self.db_path), 0)

    async def test_cmd_remind_denied(self):
        self.context.args = ["2026-12-30", "09:00", "Секрет"]
        await main.cmd_remind(self._update(user_id=999), self.context)
        self.context.bot.send_message.assert_not_awaited()

    async def test_cmd_reminders_lists_pending(self):
        await main.cmd_reminders(self._update(), self.context)
        self.assertIn("Активных напоминаний нет", self._sent_texts()[-1])

        reminders.add_reminder("Купить молоко", "2026-12-30T09:00", db_path=self.db_path)
        await main.cmd_reminders(self._update(), self.context)
        text = self._sent_texts()[-1]
        self.assertIn("30.12.2026 09:00", text)
        self.assertIn("Купить молоко", text)

    async def test_write_triage_item_creates_reminder_and_recurrence(self):
        item = triage.TriageItem(
            kind=triage.KIND_TASK,
            title="Платить за квартиру",
            details="Платить за квартиру каждый месяц",
            date="2026-12-30",
            category="Личное",
            tags=("дом",),
            project=None,
            links=(),
            confidence=0.9,
            remind_at="2026-12-30T09:00",
            recurrence="monthly",
        )
        with mock.patch.object(
            main.notion, "create_task", return_value={"id": "p1", "url": "https://notion.so/p1"}
        ):
            await main._write_triage_item(item)
        saved = reminders.list_reminders(db_path=self.db_path)
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0].text, "Платить за квартиру")
        self.assertEqual(saved[0].page_id, "p1")
        from core import recurrences

        recs = recurrences.list_recurrences(db_path=self.db_path)
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0].rule, "monthly")
        self.assertEqual(recs[0].next_date, "2027-01-30")
        self.assertEqual(recs[0].source_page_id, "p1")

    def test_scheduled_reminders_job_uses_sender(self):
        reminders.add_reminder("Срочно", "2020-01-01T00:00", db_path=self.db_path)
        with mock.patch.object(main, "send_silent_notification") as sender:
            main.scheduled_reminders_job()
        sender.assert_called_once_with("⏰ Напоминание: Срочно")
        self.assertEqual(
            reminders.count_reminders(status=reminders.STATUS_SENT, db_path=self.db_path), 1
        )


if __name__ == "__main__":
    unittest.main()
