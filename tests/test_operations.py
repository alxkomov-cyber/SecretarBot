"""Тесты журнала операций: запись, статусы, поиск последней активной."""
import tempfile
import unittest
from pathlib import Path

from core import operations


class OperationsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db_path = Path(tmp.name) / "assistant.db"

    def test_log_and_get_operation_roundtrip(self):
        op = operations.log_operation(
            operations.KIND_CREATE_TASKS,
            {"items": [{"page_id": "p1", "title": "Купить хлеб", "url": "https://notion.so/p1"}]},
            created_at="2026-12-29T10:00:00+00:00",
            db_path=self.db_path,
        )
        self.assertTrue(op.id)
        self.assertEqual(op.status, operations.STATUS_DONE)
        self.assertIsNone(op.undone_at)

        stored = operations.get_operation(op.id, db_path=self.db_path)
        self.assertEqual(stored, op)

    def test_unknown_kind_is_rejected(self):
        with self.assertRaises(ValueError):
            operations.log_operation("delete_everything", {}, db_path=self.db_path)

    def test_get_operation_returns_none_for_missing(self):
        self.assertIsNone(operations.get_operation("missing", db_path=self.db_path))

    def test_mark_undone_sets_status_and_timestamp_and_is_idempotent(self):
        op = operations.log_operation(
            operations.KIND_UPDATE_STATUS, {"page_id": "p1"}, db_path=self.db_path
        )
        self.assertTrue(operations.mark_undone(op.id, db_path=self.db_path))
        undone = operations.get_operation(op.id, db_path=self.db_path)
        self.assertEqual(undone.status, operations.STATUS_UNDONE)
        self.assertIsNotNone(undone.undone_at)
        self.assertFalse(operations.mark_undone(op.id, db_path=self.db_path))

    def test_last_active_operation_skips_undone(self):
        first = operations.log_operation(
            operations.KIND_CREATE_TASKS,
            {"items": []},
            created_at="2026-12-29T10:00:00+00:00",
            db_path=self.db_path,
        )
        second = operations.log_operation(
            operations.KIND_CREATE_TASKS,
            {"items": []},
            created_at="2026-12-29T11:00:00+00:00",
            db_path=self.db_path,
        )
        self.assertEqual(operations.last_active_operation(db_path=self.db_path).id, second.id)
        operations.mark_undone(second.id, db_path=self.db_path)
        self.assertEqual(operations.last_active_operation(db_path=self.db_path).id, first.id)
        operations.mark_undone(first.id, db_path=self.db_path)
        self.assertIsNone(operations.last_active_operation(db_path=self.db_path))

    def test_list_operations_returns_newest_first(self):
        first = operations.log_operation(
            operations.KIND_CREATE_TASKS,
            {"items": []},
            created_at="2026-12-29T10:00:00+00:00",
            db_path=self.db_path,
        )
        second = operations.log_operation(
            operations.KIND_UPDATE_STATUS,
            {"page_id": "p1"},
            created_at="2026-12-29T11:00:00+00:00",
            db_path=self.db_path,
        )
        listed = operations.list_operations(db_path=self.db_path)
        self.assertEqual([op.id for op in listed], [second.id, first.id])


if __name__ == "__main__":
    unittest.main()
