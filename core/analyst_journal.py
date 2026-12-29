"""Журнал действий «Аналитика» Version 2 (этап 3.5).

Каждый запуск (плановый или ручной) пишет строку в analyst_runs (миграция v8):
что сделано (заметок просмотрено/обработано, статей создано/слито, связей добавлено),
статус и детали (id статей, id обработанных заметок, ошибка).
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

STATUS_DONE = "done"
STATUS_EMPTY = "empty"
STATUS_ERROR = "error"
STATUS_SKIPPED = "skipped"


@dataclass(frozen=True)
class AnalystRun:
    id: str
    started_at: str
    finished_at: str
    status: str
    notes_seen: int = 0
    notes_processed: int = 0
    articles_created: int = 0
    articles_merged: int = 0
    links_added: int = 0
    details: dict[str, Any] = None  # type: ignore[assignment]

    def __post_init__(self):
        if self.details is None:
            object.__setattr__(self, "details", {})


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _row_to_run(row: sqlite3.Row) -> AnalystRun:
    try:
        details = json.loads(row["details"] or "{}")
    except (TypeError, ValueError):
        details = {}
    if not isinstance(details, dict):
        details = {}
    return AnalystRun(
        id=row["id"],
        started_at=row["started_at"],
        finished_at=row["finished_at"],
        status=row["status"],
        notes_seen=int(row["notes_seen"]),
        notes_processed=int(row["notes_processed"]),
        articles_created=int(row["articles_created"]),
        articles_merged=int(row["articles_merged"]),
        links_added=int(row["links_added"]),
        details=details,
    )


def record_run(
    *,
    started_at: str,
    status: str,
    notes_seen: int = 0,
    notes_processed: int = 0,
    articles_created: int = 0,
    articles_merged: int = 0,
    links_added: int = 0,
    details: dict[str, Any] | None = None,
    finished_at: str | None = None,
    run_id: str | None = None,
    db_path: str | Path | None = None,
) -> AnalystRun:
    """Записывает запуск «Аналитика» в журнал."""
    run_id = run_id or uuid.uuid4().hex
    finished_at = finished_at or _utc_now_iso()
    details = details or {}
    storage.ensure_db(db_path)
    with storage.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO analyst_runs "
            "(id, started_at, finished_at, status, notes_seen, notes_processed, "
            " articles_created, articles_merged, links_added, details) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                run_id,
                started_at,
                finished_at,
                status,
                int(notes_seen),
                int(notes_processed),
                int(articles_created),
                int(articles_merged),
                int(links_added),
                json.dumps(details, ensure_ascii=False),
            ),
        )
    logger.info(
        "Analyst journal: %s (status=%s, заметок %d/%d, статей +%d/~%d, связей +%d)",
        run_id, status, notes_processed, notes_seen,
        articles_created, articles_merged, links_added,
    )
    return AnalystRun(
        id=run_id,
        started_at=started_at,
        finished_at=finished_at,
        status=status,
        notes_seen=int(notes_seen),
        notes_processed=int(notes_processed),
        articles_created=int(articles_created),
        articles_merged=int(articles_merged),
        links_added=int(links_added),
        details=details,
    )


def list_runs(*, limit: int = 20, db_path: str | Path | None = None) -> list[AnalystRun]:
    """Последние запуски «Аналитика» (сначала новые)."""
    if limit <= 0:
        return []
    storage.ensure_db(db_path)
    with storage.connect(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM analyst_runs ORDER BY started_at DESC, rowid DESC LIMIT ?",
            (int(limit),),
        ).fetchall()
    return [_row_to_run(row) for row in rows]


def last_run(*, db_path: str | Path | None = None) -> AnalystRun | None:
    runs = list_runs(limit=1, db_path=db_path)
    return runs[0] if runs else None


def count_runs(*, db_path: str | Path | None = None) -> int:
    storage.ensure_db(db_path)
    with storage.connect(db_path) as conn:
        row = conn.execute("SELECT COUNT(*) AS n FROM analyst_runs").fetchone()
    return int(row["n"])
