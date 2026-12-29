"""Повторяющиеся задачи Version 2 (этап 4.2).

Правила повтора (rule):
- daily / weekly / monthly / weekdays (будни) / yearly;
- every:N:days | every:N:weeks | every:N:months (N от 1 до 365);
- русские синонимы («каждый день», «по будням», «каждые 2 недели» и т.п.).

Планировщик (run_recurrence_job) без бесконечного rollover:
- пропущенные периоды НЕ догоняются пачкой задач: next_date перематывается на
  ближайшую дату >= сегодня (не более одной задачи на запись за запуск);
- если ближайшая дата совпала с сегодня — создаётся одна задача на сегодня,
  next_date сдвигается на следующий период;
- повторный запуск в тот же день ничего не создаёт (next_date уже в будущем);
- ошибка создания не сдвигает next_date — попытка повторится в следующий запуск.
"""
from __future__ import annotations

import calendar
import json
import logging
import re
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

import config
from core import storage
from services import notion

logger = logging.getLogger(__name__)

_RULE_ALIASES = {
    "daily": "daily",
    "каждый день": "daily", "ежедневно": "daily", "каждодневно": "daily", "день": "daily",
    "weekly": "weekly",
    "каждую неделю": "weekly", "еженедельно": "weekly", "неделя": "weekly",
    "monthly": "monthly",
    "каждый месяц": "monthly", "ежемесячно": "monthly", "месяц": "monthly",
    "weekdays": "weekdays",
    "по будням": "weekdays", "будни": "weekdays", "по рабочим дням": "weekdays",
    "yearly": "yearly",
    "каждый год": "yearly", "ежегодно": "yearly", "год": "yearly",
}
_EVERY_RE = re.compile(r"^every:(\d+):(days?|weeks?|months?)$")
_EVERY_RU_RE = re.compile(
    r"^каждые (\d+) (день|дня|дней|неделю|недели|недель|месяц|месяца|месяцев)$"
)
_RU_UNITS = {
    "день": "day", "дня": "day", "дней": "day",
    "неделю": "week", "недели": "week", "недель": "week",
    "месяц": "month", "месяца": "month", "месяцев": "month",
}
MAX_EVERY_N = 365
MAX_CATCHUP_STEPS = 10000

RULE_LABELS_RU = {
    "daily": "каждый день",
    "weekly": "каждую неделю",
    "monthly": "каждый месяц",
    "weekdays": "по будням",
    "yearly": "каждый год",
}


@dataclass(frozen=True)
class TaskRecurrence:
    id: str
    created_at: str
    updated_at: str
    title: str
    details: str
    category: str
    tags: tuple[str, ...]
    project: str | None
    rule: str
    next_date: str
    source_page_id: str | None = None
    last_page_id: str | None = None
    last_fired_at: str | None = None
    enabled: bool = True


@dataclass(frozen=True)
class RecurrenceReport:
    checked: int = 0
    created: int = 0
    skipped: int = 0
    errors: int = 0
    created_pages: tuple[str, ...] = ()


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def normalize_rule(value: Any) -> str | None:
    """Нормализует правило повтора; None — если правило не распознано."""
    if value is None:
        return None
    text = " ".join(str(value).strip().casefold().split())
    if not text:
        return None
    if text in _RULE_ALIASES:
        return _RULE_ALIASES[text]
    match = _EVERY_RE.match(text) or _EVERY_RU_RE.match(text)
    if match:
        count = int(match.group(1))
        unit_raw = match.group(2)
        if match.re is _EVERY_RU_RE:
            unit = _RU_UNITS.get(unit_raw)
        else:
            unit = unit_raw.rstrip("s")
        if 1 <= count <= MAX_EVERY_N and unit in ("day", "week", "month"):
            return f"every:{count}:{unit}"
    return None


def rule_label(rule: str) -> str:
    normalized = normalize_rule(rule) or rule
    if normalized in RULE_LABELS_RU:
        return RULE_LABELS_RU[normalized]
    match = _EVERY_RE.match(normalized)
    if match:
        count, unit = int(match.group(1)), match.group(2)
        unit_ru = {"day": "дн.", "week": "нед.", "month": "мес."}[unit]
        return f"каждые {count} {unit_ru}"
    return str(rule)


def _coerce_date(value: date | str | None) -> date:
    if value is None:
        return date.fromisoformat(config.today_str())
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if not text:
        return date.fromisoformat(config.today_str())
    try:
        return date.fromisoformat(text[:10])
    except ValueError as exc:
        raise ValueError(f"Не удалось разобрать дату: {value!r}") from exc


def _add_months(value: date, months: int) -> date:
    total = value.year * 12 + (value.month - 1) + months
    year, month_index = divmod(total, 12)
    month = month_index + 1
    last_day = calendar.monthrange(year, month)[1]
    return date(year, month, min(value.day, last_day))


def next_occurrence(current: date, rule: str) -> date:
    """Следующая дата после current по правилу повтора."""
    normalized = normalize_rule(rule)
    if normalized is None:
        raise ValueError(f"Неизвестное правило повтора: {rule!r}")
    if normalized == "daily":
        return current + timedelta(days=1)
    if normalized == "weekly":
        return current + timedelta(days=7)
    if normalized == "monthly":
        return _add_months(current, 1)
    if normalized == "yearly":
        return _add_months(current, 12)
    if normalized == "weekdays":
        candidate = current + timedelta(days=1)
        while candidate.weekday() >= 5:
            candidate += timedelta(days=1)
        return candidate
    match = _EVERY_RE.match(normalized)
    if match:
        count, unit = int(match.group(1)), match.group(2)
        if unit == "day":
            return current + timedelta(days=count)
        if unit == "week":
            return current + timedelta(days=7 * count)
        if unit == "month":
            return _add_months(current, count)
    raise ValueError(f"Неизвестное правило повтора: {rule!r}")  # pragma: no cover


def _row_to_recurrence(row: sqlite3.Row) -> TaskRecurrence:
    try:
        tags = json.loads(row["tags_json"] or "[]")
    except (TypeError, ValueError):
        tags = []
    if not isinstance(tags, list):
        tags = []
    return TaskRecurrence(
        id=row["id"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        title=row["title"],
        details=row["details"],
        category=row["category"],
        tags=tuple(str(tag) for tag in tags),
        project=row["project"],
        rule=row["rule"],
        next_date=row["next_date"],
        source_page_id=row["source_page_id"],
        last_page_id=row["last_page_id"],
        last_fired_at=row["last_fired_at"],
        enabled=bool(row["enabled"]),
    )


def create_recurrence(
    title: str,
    rule: str,
    *,
    start_date: date | str | None = None,
    details: str = "",
    category: str = "Входящие",
    tags=(),
    project: str | None = None,
    source_page_id: str | None = None,
    db_path: str | Path | None = None,
) -> TaskRecurrence:
    """Регистрирует повтор задачи. next_date = следующий период после start_date.

    start_date — дата исходной задачи (по умолчанию сегодня): сама исходная задача —
    первое повторение, следующая появится по next_date.
    """
    clean_title = str(title or "").strip()
    if not clean_title:
        raise ValueError("Название повторяющейся задачи не может быть пустым.")
    normalized_rule = normalize_rule(rule)
    if normalized_rule is None:
        raise ValueError(f"Неизвестное правило повтора: {rule!r}")
    start = _coerce_date(start_date)
    next_date = next_occurrence(start, normalized_rule).isoformat()
    rec_id = uuid.uuid4().hex
    now = _utc_now_iso()
    clean_tags: list[str] = []
    for tag in tags or ():
        clean = str(tag).strip()
        if clean and clean not in clean_tags:
            clean_tags.append(clean)
    clean_project = str(project).strip() if project else None
    storage.ensure_db(db_path)
    with storage.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO task_recurrences "
            "(id, created_at, updated_at, title, details, category, tags_json, project, "
            " rule, next_date, source_page_id, enabled) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)",
            (
                rec_id, now, now, clean_title, str(details or ""), str(category or "Входящие"),
                json.dumps(clean_tags, ensure_ascii=False), clean_project,
                normalized_rule, next_date, source_page_id,
            ),
        )
    logger.info(
        "Повторы: создан повтор %s «%s» (%s), следующий %s",
        rec_id, clean_title, normalized_rule, next_date,
    )
    return TaskRecurrence(
        id=rec_id,
        created_at=now,
        updated_at=now,
        title=clean_title,
        details=str(details or ""),
        category=str(category or "Входящие"),
        tags=tuple(clean_tags),
        project=clean_project,
        rule=normalized_rule,
        next_date=next_date,
        source_page_id=source_page_id,
        enabled=True,
    )


def get_recurrence(
    recurrence_id: str, *, db_path: str | Path | None = None
) -> TaskRecurrence | None:
    storage.ensure_db(db_path)
    with storage.connect(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM task_recurrences WHERE id = ?", (recurrence_id,)
        ).fetchone()
    return _row_to_recurrence(row) if row else None


def list_recurrences(
    *, enabled_only: bool = False, db_path: str | Path | None = None
) -> list[TaskRecurrence]:
    storage.ensure_db(db_path)
    where = "WHERE enabled = 1" if enabled_only else ""
    with storage.connect(db_path) as conn:
        rows = conn.execute(
            f"SELECT * FROM task_recurrences {where} ORDER BY next_date ASC, rowid ASC"
        ).fetchall()
    return [_row_to_recurrence(row) for row in rows]


def set_enabled(
    recurrence_id: str, enabled: bool, *, db_path: str | Path | None = None
) -> bool:
    storage.ensure_db(db_path)
    with storage.connect(db_path) as conn:
        cursor = conn.execute(
            "UPDATE task_recurrences SET enabled = ?, updated_at = ? WHERE id = ?",
            (1 if enabled else 0, _utc_now_iso(), recurrence_id),
        )
        return cursor.rowcount > 0


def delete_recurrence(
    recurrence_id: str, *, db_path: str | Path | None = None
) -> bool:
    storage.ensure_db(db_path)
    with storage.connect(db_path) as conn:
        cursor = conn.execute(
            "DELETE FROM task_recurrences WHERE id = ?", (recurrence_id,)
        )
        return cursor.rowcount > 0


def _update_next_date(
    recurrence_id: str, next_date: str, *, db_path: str | Path | None = None
) -> None:
    storage.ensure_db(db_path)
    with storage.connect(db_path) as conn:
        conn.execute(
            "UPDATE task_recurrences SET next_date = ?, updated_at = ? WHERE id = ?",
            (next_date, _utc_now_iso(), recurrence_id),
        )


def _mark_spawned(
    recurrence_id: str,
    *,
    next_date: str,
    page_id: str | None,
    fired_at: str,
    db_path: str | Path | None = None,
) -> None:
    storage.ensure_db(db_path)
    with storage.connect(db_path) as conn:
        conn.execute(
            "UPDATE task_recurrences SET next_date = ?, last_page_id = ?, "
            "source_page_id = COALESCE(?, source_page_id), last_fired_at = ?, updated_at = ? "
            "WHERE id = ?",
            (next_date, page_id, page_id, fired_at, _utc_now_iso(), recurrence_id),
        )


def run_recurrence_job(
    create_task_fn: Callable[..., dict] | None = None,
    *,
    today: date | str | None = None,
    db_path: str | Path | None = None,
) -> RecurrenceReport:
    """Создаёт задачи по повторяющимся записям без бесконечного rollover."""
    creator = create_task_fn if create_task_fn is not None else notion.create_task
    today_date = _coerce_date(today)
    today_iso = today_date.isoformat()
    now = _utc_now_iso()

    checked = 0
    created = 0
    skipped = 0
    errors = 0
    created_pages: list[str] = []

    for recurrence in list_recurrences(enabled_only=True, db_path=db_path):
        checked += 1
        try:
            scheduled = date.fromisoformat(recurrence.next_date)
        except ValueError:
            logger.warning(
                "Повторы: у записи %s некорректная next_date=%r",
                recurrence.id, recurrence.next_date,
            )
            errors += 1
            continue
        if scheduled > today_date:
            continue

        # Пропущенные периоды не догоняем пачкой: перематываем на ближайшую дату >= сегодня.
        target = scheduled
        steps = 0
        try:
            while target < today_date and steps < MAX_CATCHUP_STEPS:
                target = next_occurrence(target, recurrence.rule)
                steps += 1
        except ValueError:
            logger.warning("Повторы: у записи %s неизвестное правило %r", recurrence.id, recurrence.rule)
            errors += 1
            continue
        if steps > 0:
            skipped += 1

        if target != today_date:
            # Ближайшая дата в будущем — просто сдвигаем запись, ничего не создаём.
            if target.isoformat() != recurrence.next_date:
                _update_next_date(recurrence.id, target.isoformat(), db_path=db_path)
            continue

        try:
            page = creator(
                recurrence.title,
                category=recurrence.category,
                due_date=today_iso,
                content_text=recurrence.details,
                tags=list(recurrence.tags),
                project=recurrence.project,
            )
        except Exception:  # noqa: BLE001 — next_date не двигаем, повторим в следующий запуск
            logger.exception(
                "Повторы: не удалось создать задачу «%s» (запись %s)",
                recurrence.title, recurrence.id,
            )
            errors += 1
            continue
        page_id = page.get("id") if isinstance(page, dict) else None
        following = next_occurrence(target, recurrence.rule).isoformat()
        _mark_spawned(
            recurrence.id,
            next_date=following,
            page_id=page_id,
            fired_at=now,
            db_path=db_path,
        )
        created += 1
        if page_id:
            created_pages.append(page_id)

    if checked:
        logger.info(
            "Повторы: проверено %d, создано %d, пропущено %d, ошибок %d",
            checked, created, skipped, errors,
        )
    return RecurrenceReport(
        checked=checked,
        created=created,
        skipped=skipped,
        errors=errors,
        created_pages=tuple(created_pages),
    )
