"""Защита от бесконечного переноса просроченных задач (этап 4.2).

Миграция v10: таблица task_rollovers (page_id, rollover_count, last_rolled_on,
first_rolled_on, updated_at).

Правила:
- одну и ту же задачу нельзя переносить дважды в один день;
- автоматических переносов не больше MAX_ROLLOVERS (3) — дальше задача остаётся
  просроченной, «Дворник» её пропускает (без бесконечного rollover).
"""
from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from core import storage

logger = logging.getLogger(__name__)

MAX_ROLLOVERS = 3


@dataclass(frozen=True)
class RolloverState:
    page_id: str
    rollover_count: int
    last_rolled_on: str | None
    first_rolled_on: str | None
    updated_at: str


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _row_to_state(row: sqlite3.Row) -> RolloverState:
    return RolloverState(
        page_id=row["page_id"],
        rollover_count=int(row["rollover_count"]),
        last_rolled_on=row["last_rolled_on"],
        first_rolled_on=row["first_rolled_on"],
        updated_at=row["updated_at"],
    )


def get_state(
    page_id: str, *, db_path: str | Path | None = None
) -> RolloverState | None:
    storage.ensure_db(db_path)
    with storage.connect(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM task_rollovers WHERE page_id = ?", (page_id,)
        ).fetchone()
    return _row_to_state(row) if row else None


def can_rollover(
    page_id: str,
    today: str,
    *,
    max_rollovers: int = MAX_ROLLOVERS,
    db_path: str | Path | None = None,
) -> tuple[bool, str]:
    """Можно ли перенести задачу на сегодня: (разрешено, причина)."""
    state = get_state(page_id, db_path=db_path)
    if state is None:
        return True, "первый перенос"
    if state.last_rolled_on == today:
        return False, "уже перенесено сегодня"
    if state.rollover_count >= max_rollovers:
        return False, f"лимит переносов исчерпан ({state.rollover_count}/{max_rollovers})"
    return True, "перенос разрешён"


def record_rollover(
    page_id: str,
    today: str,
    *,
    db_path: str | Path | None = None,
) -> RolloverState:
    """Фиксирует состоявшийся перенос задачи на дату today (YYYY-MM-DD)."""
    now = _utc_now_iso()
    storage.ensure_db(db_path)
    with storage.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO task_rollovers "
            "(page_id, rollover_count, last_rolled_on, first_rolled_on, updated_at) "
            "VALUES (?, 1, ?, ?, ?) "
            "ON CONFLICT(page_id) DO UPDATE SET "
            "rollover_count = task_rollovers.rollover_count + 1, "
            "last_rolled_on = excluded.last_rolled_on, "
            "first_rolled_on = COALESCE(task_rollovers.first_rolled_on, excluded.first_rolled_on), "
            "updated_at = excluded.updated_at",
            (page_id, today, today, now),
        )
        row = conn.execute(
            "SELECT * FROM task_rollovers WHERE page_id = ?", (page_id,)
        ).fetchone()
    logger.info("Rollover: задача %s перенесена (%s)", page_id, today)
    return _row_to_state(row)


def reset_rollover(page_id: str, *, db_path: str | Path | None = None) -> bool:
    """Сбрасывает счётчик переносов задачи (например, после ручного изменения срока)."""
    storage.ensure_db(db_path)
    with storage.connect(db_path) as conn:
        cursor = conn.execute(
            "DELETE FROM task_rollovers WHERE page_id = ?", (page_id,)
        )
        return cursor.rowcount > 0
