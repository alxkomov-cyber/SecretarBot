"""Напоминания Version 2 (этап 4.2).

Напоминание — текст на момент времени (UTC ISO в БД, ввод/вывод — локальное время
пользователя config.TIMEZONE). Статусы: pending → sent / cancelled.

Планировщик вызывает run_reminders_job(send_fn): отправляет только наступившие
напоминания и помечает их sent; ошибка отправки оставляет напоминание pending до
следующего тика (без потерь и без повторной отправки уже отправленных).
"""
from __future__ import annotations

import logging
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import config
from core import storage

logger = logging.getLogger(__name__)

STATUS_PENDING = "pending"
STATUS_SENT = "sent"
STATUS_CANCELLED = "cancelled"
ALL_STATUSES = (STATUS_PENDING, STATUS_SENT, STATUS_CANCELLED)

REMIND_HELP = (
    "Создать напоминание:\n"
    "/remind 2026-12-30 09:00 Купить молоко\n"
    "или /remind 2026-12-30T09:00 Купить молоко\n"
    "/reminders — активные напоминания"
)


@dataclass(frozen=True)
class Reminder:
    id: str
    created_at: str
    remind_at: str  # UTC ISO
    text: str
    page_id: str | None = None
    status: str = STATUS_PENDING
    sent_at: str | None = None


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _utc_iso(value: datetime | None = None) -> str:
    if value is None:
        return _utc_now_iso()
    if value.tzinfo is None:
        value = value.replace(tzinfo=config.TIMEZONE)
    return value.astimezone(timezone.utc).isoformat(timespec="seconds")


def parse_remind_at(value: Any) -> str:
    """Строка даты/времени -> UTC ISO. Наивное время трактуется в config.TIMEZONE.

    Принимает: ISO («2026-12-30T09:00», «2026-12-30 09:00», с поясом),
    «30.12.2026 09:00», дату без времени («2026-12-30» → 09:00).
    """
    if isinstance(value, datetime):
        return _utc_iso(value)
    if not isinstance(value, str):
        raise ValueError("Время напоминания должно быть строкой.")
    raw = value.strip()
    if not raw:
        raise ValueError("Пустое время напоминания.")
    parsed: datetime | None = None
    if len(raw) == 10 and raw[4] == "-" and raw[7] == "-":
        raw = raw + " 09:00"
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        parsed = None
    if parsed is None:
        for fmt in ("%d.%m.%Y %H:%M", "%d.%m.%Y %H:%M:%S", "%d.%m.%Y"):
            try:
                parsed = datetime.strptime(raw, fmt)
                break
            except ValueError:
                continue
    if parsed is None:
        raise ValueError(f"Не удалось разобрать время напоминания: {value!r}")
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=config.TIMEZONE)
    return parsed.astimezone(timezone.utc).isoformat(timespec="seconds")


def format_remind_at(utc_iso: str) -> str:
    """UTC ISO -> локальное «ДД.ММ.ГГГГ ЧЧ:ММ» для показа пользователю."""
    try:
        parsed = datetime.fromisoformat(str(utc_iso))
    except (TypeError, ValueError):
        return str(utc_iso)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(config.TIMEZONE).strftime("%d.%m.%Y %H:%M")


def _row_to_reminder(row: sqlite3.Row) -> Reminder:
    return Reminder(
        id=row["id"],
        created_at=row["created_at"],
        remind_at=row["remind_at"],
        text=row["text"],
        page_id=row["page_id"],
        status=row["status"],
        sent_at=row["sent_at"],
    )


def add_reminder(
    text: str,
    remind_at: Any,
    *,
    page_id: str | None = None,
    reminder_id: str | None = None,
    created_at: str | None = None,
    db_path: str | Path | None = None,
) -> Reminder:
    """Создаёт напоминание (remind_at — строка/дата в локальном времени или UTC ISO)."""
    clean_text = str(text or "").strip()
    if not clean_text:
        raise ValueError("Текст напоминания не может быть пустым.")
    remind_at_utc = parse_remind_at(remind_at)
    reminder_id = reminder_id or uuid.uuid4().hex
    created_at = created_at or _utc_now_iso()
    storage.ensure_db(db_path)
    with storage.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO reminders (id, created_at, remind_at, text, page_id, status) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (reminder_id, created_at, remind_at_utc, clean_text, page_id, STATUS_PENDING),
        )
    logger.info("Напоминания: создано %s на %s", reminder_id, remind_at_utc)
    return Reminder(
        id=reminder_id,
        created_at=created_at,
        remind_at=remind_at_utc,
        text=clean_text,
        page_id=page_id,
        status=STATUS_PENDING,
    )


def get_reminder(reminder_id: str, *, db_path: str | Path | None = None) -> Reminder | None:
    storage.ensure_db(db_path)
    with storage.connect(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM reminders WHERE id = ?", (reminder_id,)
        ).fetchone()
    return _row_to_reminder(row) if row else None


def list_reminders(
    *,
    status: str | None = None,
    limit: int = 50,
    db_path: str | Path | None = None,
) -> list[Reminder]:
    """Напоминания (ближайшие первыми)."""
    if limit <= 0:
        return []
    storage.ensure_db(db_path)
    params: list = []
    where = ""
    if status is not None:
        if status not in ALL_STATUSES:
            raise ValueError(f"Напоминания: неизвестный статус {status!r}")
        where = "WHERE status = ?"
        params.append(status)
    sql = f"SELECT * FROM reminders {where} ORDER BY remind_at ASC, rowid ASC LIMIT ?"
    params.append(int(limit))
    with storage.connect(db_path) as conn:
        rows = conn.execute(sql, params).fetchall()
    return [_row_to_reminder(row) for row in rows]


def due_reminders(
    *,
    now: datetime | None = None,
    db_path: str | Path | None = None,
) -> list[Reminder]:
    """Наступившие (pending и remind_at <= now) напоминания."""
    now_utc = _utc_iso(now)
    storage.ensure_db(db_path)
    with storage.connect(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM reminders WHERE status = ? AND remind_at <= ? "
            "ORDER BY remind_at ASC, rowid ASC",
            (STATUS_PENDING, now_utc),
        ).fetchall()
    return [_row_to_reminder(row) for row in rows]


def mark_sent(
    reminder_id: str,
    *,
    sent_at: str | None = None,
    db_path: str | Path | None = None,
) -> bool:
    storage.ensure_db(db_path)
    with storage.connect(db_path) as conn:
        cursor = conn.execute(
            "UPDATE reminders SET status = ?, sent_at = ? WHERE id = ? AND status = ?",
            (STATUS_SENT, sent_at or _utc_now_iso(), reminder_id, STATUS_PENDING),
        )
        return cursor.rowcount > 0


def cancel_reminder(
    reminder_id: str, *, db_path: str | Path | None = None
) -> bool:
    """Отменяет ожидающее напоминание (идемпотентно; sent отменить нельзя)."""
    storage.ensure_db(db_path)
    with storage.connect(db_path) as conn:
        cursor = conn.execute(
            "UPDATE reminders SET status = ? WHERE id = ? AND status = ?",
            (STATUS_CANCELLED, reminder_id, STATUS_PENDING),
        )
        return cursor.rowcount > 0


def count_reminders(
    *, status: str | None = None, db_path: str | Path | None = None
) -> int:
    storage.ensure_db(db_path)
    with storage.connect(db_path) as conn:
        if status is None:
            row = conn.execute("SELECT COUNT(*) AS n FROM reminders").fetchone()
        else:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM reminders WHERE status = ?", (status,)
            ).fetchone()
    return int(row["n"])


def format_reminder_message(reminder: Reminder) -> str:
    return f"⏰ Напоминание: {reminder.text}"


def format_reminders_list(reminders: list[Reminder]) -> str:
    if not reminders:
        return "⏰ Активных напоминаний нет.\nСоздать: /remind 2026-12-30 09:00 Купить молоко"
    lines = [f"⏰ Напоминания ({len(reminders)}):"]
    for reminder in reminders:
        lines.append(
            f"• {format_remind_at(reminder.remind_at)} — {reminder.text}"
        )
    return "\n".join(lines)


def run_reminders_job(
    send_fn: Callable[[str], Any],
    *,
    now: datetime | None = None,
    db_path: str | Path | None = None,
) -> list[Reminder]:
    """Отправляет наступившие напоминания. Возвращает список отправленных."""
    due = due_reminders(now=now, db_path=db_path)
    sent: list[Reminder] = []
    for reminder in due:
        message = format_reminder_message(reminder)
        try:
            result = send_fn(message)
        except Exception:  # noqa: BLE001 — оставляем pending до следующего тика
            logger.exception("Напоминания: не удалось отправить %s", reminder.id)
            continue
        if result is False:
            logger.warning("Напоминания: отправка %s вернула False", reminder.id)
            continue
        mark_sent(reminder.id, db_path=db_path)
        sent.append(reminder)
        logger.info("Напоминания: отправлено %s", reminder.id)
    return sent
