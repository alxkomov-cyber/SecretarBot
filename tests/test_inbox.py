"""Тесты Inbox: неизменяемое сырьё в SQLite."""
import sqlite3
import tempfile
import unittest
from dataclasses import FrozenInstanceError
from datetime import datetime, timezone
from pathlib import Path

from core import inbox, storage


class InboxTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db_path = Path(self._tmp.name) / "assistant.db"

    def test_init_db_creates_schema_and_version(self):
        storage.init_db(self.db_path)
        self.assertTrue(self.db_path.exists())
        with storage.connect(self.db_path) as conn:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            tables = {
                row["name"]
                for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
        self.assertEqual(version, storage.MIGRATIONS[-1][0])
        self.assertIn("inbox", tables)
        self.assertIn("operations", tables)

    def test_add_item_roundtrip_preserves_full_text(self):
        long_text = "Очень длинная мысль.\n" * 500
        item = inbox.add_item(long_text, "voice", db_path=self.db_path)
        self.assertTrue(item.id)
        self.assertEqual(item.source, "voice")
        self.assertEqual(item.text, long_text)
        self.assertEqual(item.status, inbox.STATUS_NEW)

        parsed = datetime.fromisoformat(item.created_at)
        self.assertEqual(parsed.tzinfo, timezone.utc)

        stored = inbox.get_item(item.id, db_path=self.db_path)
        self.assertEqual(stored, item)

    def test_add_item_rejects_empty_text(self):
        with self.assertRaises(ValueError):
            inbox.add_item("   ", "text", db_path=self.db_path)
        self.assertEqual(inbox.count_items(db_path=self.db_path), 0)

    def test_get_item_returns_none_for_unknown_id(self):
        self.assertIsNone(inbox.get_item("missing", db_path=self.db_path))

    def test_list_items_returns_newest_first_and_filters(self):
        first = inbox.add_item(
            "первое", "text", created_at="2026-12-28T10:00:00+00:00", db_path=self.db_path
        )
        second = inbox.add_item(
            "второе", "voice", created_at="2026-12-29T11:00:00+00:00", db_path=self.db_path
        )
        third = inbox.add_item(
            "третье", "text", created_at="2026-12-29T12:00:00+00:00", db_path=self.db_path
        )
        inbox.set_status(second.id, inbox.STATUS_PROCESSED, db_path=self.db_path)

        all_items = inbox.list_items(db_path=self.db_path)
        self.assertEqual([i.id for i in all_items], [third.id, second.id, first.id])

        voice_items = inbox.list_items(source="voice", db_path=self.db_path)
        self.assertEqual([i.id for i in voice_items], [second.id])

        processed = inbox.list_items(status=inbox.STATUS_PROCESSED, db_path=self.db_path)
        self.assertEqual([i.id for i in processed], [second.id])

        self.assertEqual(len(inbox.list_items(limit=2, db_path=self.db_path)), 2)
        self.assertEqual(inbox.count_items(db_path=self.db_path), 3)
        self.assertEqual(inbox.count_items(status=inbox.STATUS_NEW, db_path=self.db_path), 2)

    def test_set_status_validates_and_updates_only_status(self):
        item = inbox.add_item("мысль", "text", db_path=self.db_path)
        self.assertTrue(inbox.set_status(item.id, inbox.STATUS_PROCESSED, db_path=self.db_path))

        updated = inbox.get_item(item.id, db_path=self.db_path)
        self.assertEqual(updated.status, inbox.STATUS_PROCESSED)
        self.assertEqual(updated.text, item.text)
        self.assertEqual(updated.created_at, item.created_at)

        self.assertFalse(inbox.set_status("missing", inbox.STATUS_ARCHIVED, db_path=self.db_path))
        with self.assertRaises(ValueError):
            inbox.set_status(item.id, "whatever", db_path=self.db_path)

    def test_raw_fields_are_immutable_in_db(self):
        item = inbox.add_item("мысль", "text", db_path=self.db_path)
        with storage.connect(self.db_path) as conn:
            with self.assertRaises(sqlite3.DatabaseError):
                conn.execute("UPDATE inbox SET raw_text = 'изменено' WHERE id = ?", (item.id,))
        self.assertEqual(inbox.get_item(item.id, db_path=self.db_path).text, "мысль")

    def test_item_dataclass_is_frozen(self):
        item = inbox.add_item("мысль", "text", db_path=self.db_path)
        with self.assertRaises(FrozenInstanceError):
            item.text = "другое"  # type: ignore[misc]


if __name__ == "__main__":
    unittest.main()
