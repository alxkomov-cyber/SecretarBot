"""Inbox Version 2: неизменяемое сырьё (полный текст, метка времени, источник).

InboxItem — единственная точка входа для голоса, текста и пересылок. Сырьё не меняется:
на уровне БД стоит триггер на UPDATE полей id/created_at/source/raw_text.
Менять можно только статус обработки (new -> processed -> archived).
"""
from __future__ import annotations

import logging
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from core import storage

logger = logging.getLogger(__name__)

STATUS_NEW = "new"
STATUS_PROCESSED = "processed"
STATUS_ARCHIVED = "archived"
ALL_STATUSES = frozenset({STATUS_NEW, STATUS_PROCESSED, STATUS_ARCHIVED})


@dataclass(frozen=True)
class InboxItem:
    """Неизменяемая запись входящего сырья."""

    id: str
    created_at: str
    source: str
    text: str
    status: str = STATUS_NEW


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _row_to_item(row: sqlite3.Row) -> InboxItem:
    return InboxItem(
        id=row["id"],
        created_at=row["created_at"],
        source=row["source"],
        text=row["raw_text"],
        status=row["status"],
    )


def add_item(
    text: str,
    source: str = "text",
    *,
    item_id: str | None = None,
    created_at: str | None = None,
    db_path: str | Path | None = None,
) -> InboxItem:
    """Сохраняет сырьё в Inbox. Полный текст сохраняется без обрезки."""
    if not isinstance(text, str) or not text.strip():
        raise ValueError("Inbox: пустой текст — нечего сохранять")
    source = (source or "").strip() or "unknown"
    item_id = item_id or uuid.uuid4().hex
    created_at = created_at or _utc_now_iso()

    storage.ensure_db(db_path)
    with storage.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO inbox (id, created_at, source, raw_text, status) VALUES (?, ?, ?, ?, ?)",
            (item_id, created_at, source, text, STATUS_NEW),
        )
    logger.info("Inbox: сохранено %s (source=%s, %d символов)", item_id, source, len(text))
    return InboxItem(id=item_id, created_at=created_at, source=source, text=text, status=STATUS_NEW)


def get_item(item_id: str, *, db_path: str | Path | None = None) -> InboxItem | None:
    storage.ensure_db(db_path)
    with storage.connect(db_path) as conn:
        row = conn.execute("SELECT * FROM inbox WHERE id = ?", (item_id,)).fetchone()
    return _row_to_item(row) if row else None


def list_items(
    *,
    status: str | None = None,
    source: str | None = None,
    limit: int = 50,
    db_path: str | Path | None = None,
) -> list[InboxItem]:
    """Последние записи Inbox (сначала новые)."""
    if limit <= 0:
        raise ValueError("Inbox: limit должен быть > 0")
    storage.ensure_db(db_path)
    clauses: list[str] = []
    params: list = []
    if status is not None:
        clauses.append("status = ?")
        params.append(status)
    if source is not None:
        clauses.append("source = ?")
        params.append(source)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    sql = f"SELECT * FROM inbox {where} ORDER BY created_at DESC, rowid DESC LIMIT ?"
    params.append(limit)
    with storage.connect(db_path) as conn:
        rows = conn.execute(sql, params).fetchall()
    return [_row_to_item(row) for row in rows]


def set_status(item_id: str, status: str, *, db_path: str | Path | None = None) -> bool:
    """Меняет только статус обработки; сырьё остаётся неизменным."""
    if status not in ALL_STATUSES:
        raise ValueError(
            f"Inbox: недопустимый статус {status!r}; допустимы: {sorted(ALL_STATUSES)}"
        )
    storage.ensure_db(db_path)
    with storage.connect(db_path) as conn:
        cursor = conn.execute("UPDATE inbox SET status = ? WHERE id = ?", (status, item_id))
        return cursor.rowcount > 0


def count_items(*, status: str | None = None, db_path: str | Path | None = None) -> int:
    storage.ensure_db(db_path)
    with storage.connect(db_path) as conn:
        if status is None:
            row = conn.execute("SELECT COUNT(*) AS n FROM inbox").fetchone()
        else:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM inbox WHERE status = ?", (status,)
            ).fetchone()
    return int(row["n"])
