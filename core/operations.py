"""Журнал операций Version 2: что бот изменил и как это отменить.

Каждая запись — одна операция записи (например, создание задач из голосового
сообщения). В payload лежит всё нужное для отмены; статус меняется с done на undone.
"""
from __future__ import annotations

import json
import logging
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from core import storage

logger = logging.getLogger(__name__)

KIND_CREATE_TASKS = "create_tasks"
KIND_UPDATE_STATUS = "update_status"
ALL_KINDS = frozenset({KIND_CREATE_TASKS, KIND_UPDATE_STATUS})

STATUS_DONE = "done"
STATUS_UNDONE = "undone"
ALL_STATUSES = frozenset({STATUS_DONE, STATUS_UNDONE})


@dataclass(frozen=True)
class Operation:
    id: str
    created_at: str
    kind: str
    payload: dict[str, Any]
    status: str = STATUS_DONE
    undone_at: str | None = None


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _row_to_operation(row: sqlite3.Row) -> Operation:
    return Operation(
        id=row["id"],
        created_at=row["created_at"],
        kind=row["kind"],
        payload=json.loads(row["payload"]),
        status=row["status"],
        undone_at=row["undone_at"],
    )


def log_operation(
    kind: str,
    payload: dict[str, Any],
    *,
    op_id: str | None = None,
    created_at: str | None = None,
    db_path: str | Path | None = None,
) -> Operation:
    """Записывает операцию в журнал со статусом done."""
    if kind not in ALL_KINDS:
        raise ValueError(f"Operations: неизвестный тип операции {kind!r}")
    op_id = op_id or uuid.uuid4().hex
    created_at = created_at or _utc_now_iso()
    storage.ensure_db(db_path)
    with storage.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO operations (id, created_at, kind, payload, status) VALUES (?, ?, ?, ?, ?)",
            (op_id, created_at, kind, json.dumps(payload, ensure_ascii=False), STATUS_DONE),
        )
    logger.info("Operations: записана операция %s (%s)", op_id, kind)
    return Operation(id=op_id, created_at=created_at, kind=kind, payload=payload, status=STATUS_DONE)


def get_operation(op_id: str, *, db_path: str | Path | None = None) -> Operation | None:
    storage.ensure_db(db_path)
    with storage.connect(db_path) as conn:
        row = conn.execute("SELECT * FROM operations WHERE id = ?", (op_id,)).fetchone()
    return _row_to_operation(row) if row else None


def list_operations(*, limit: int = 20, db_path: str | Path | None = None) -> list[Operation]:
    """Последние операции (сначала новые)."""
    if limit <= 0:
        raise ValueError("Operations: limit должен быть > 0")
    storage.ensure_db(db_path)
    with storage.connect(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM operations ORDER BY created_at DESC, rowid DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [_row_to_operation(row) for row in rows]


def last_active_operation(*, db_path: str | Path | None = None) -> Operation | None:
    """Последняя неотменённая (status='done') операция."""
    storage.ensure_db(db_path)
    with storage.connect(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM operations WHERE status = ? ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (STATUS_DONE,),
        ).fetchone()
    return _row_to_operation(row) if row else None


def mark_undone(op_id: str, *, db_path: str | Path | None = None) -> bool:
    """Помечает операцию отменённой. False — если её нет или она уже отменена."""
    storage.ensure_db(db_path)
    with storage.connect(db_path) as conn:
        cursor = conn.execute(
            "UPDATE operations SET status = ?, undone_at = ? WHERE id = ? AND status = ?",
            (STATUS_UNDONE, _utc_now_iso(), op_id, STATUS_DONE),
        )
        return cursor.rowcount > 0
