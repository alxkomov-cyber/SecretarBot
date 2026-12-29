"""Лента последних событий Version 2 (этап 4.5, команда /recent).

Объединяет свежие записи из Inbox, знаний, задач, напоминаний и журнала операций
в одну ленту, отсортированную по времени (сначала новые).
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import config
from core import inbox, knowledge, operations, reminders, task_search

logger = logging.getLogger(__name__)

_KIND_ICONS = {
    "inbox": "📥",
    "knowledge": "📚",
    "task": "📅",
    "operation": "🛠",
    "reminder": "⏰",
}
_KIND_LABELS = {
    "inbox": "Inbox",
    "knowledge": "Знание",
    "task": "Задача",
    "operation": "Операция",
    "reminder": "Напоминание",
}


@dataclass(frozen=True)
class RecentEntry:
    kind: str
    title: str
    timestamp: str
    subtitle: str = ""
    url: str | None = None


def _parse_timestamp(value: str | None) -> datetime:
    if not value:
        return datetime.min.replace(tzinfo=timezone.utc)
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return datetime.min.replace(tzinfo=timezone.utc)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _format_timestamp(value: str | None) -> str:
    parsed = _parse_timestamp(value)
    if parsed == datetime.min.replace(tzinfo=timezone.utc):
        return "—"
    return parsed.astimezone(config.TIMEZONE).strftime("%d.%m.%Y %H:%M")


def collect_recent(
    *, limit: int = 10, db_path: str | Path | None = None
) -> list[RecentEntry]:
    """Последние события всех типов (сначала новые)."""
    if limit <= 0:
        return []
    entries: list[RecentEntry] = []
    per_source = max(limit, 10)

    try:
        for item in inbox.list_items(limit=per_source, db_path=db_path):
            entries.append(
                RecentEntry(
                    kind="inbox",
                    title=(item.text or "").strip().splitlines()[0][:120] or "(пусто)",
                    timestamp=item.created_at,
                    subtitle=f"источник: {item.source}",
                )
            )
    except Exception:  # noqa: BLE001 — одна секция не должна ронять ленту
        logger.exception("Recent: не удалось прочитать Inbox")

    try:
        for item in knowledge.list_items(limit=per_source, db_path=db_path):
            entries.append(
                RecentEntry(
                    kind="knowledge",
                    title=item.title,
                    timestamp=item.last_edited_time or item.indexed_at,
                    subtitle=" · ".join(p for p in (item.status, item.project or "") if p),
                    url=item.url,
                )
            )
    except Exception:  # noqa: BLE001
        logger.exception("Recent: не удалось прочитать знания")

    try:
        tasks = task_search.search_tasks(include_done=True, limit=100000, db_path=db_path)
        tasks.sort(
            key=lambda task: _parse_timestamp(task.last_edited_time), reverse=True
        )
        for task in tasks[:per_source]:
            entries.append(
                RecentEntry(
                    kind="task",
                    title=task.title,
                    timestamp=task.last_edited_time,
                    subtitle=" · ".join(
                        p for p in (task.status or "", task.project or "") if p
                    ),
                    url=task.url,
                )
            )
    except Exception:  # noqa: BLE001
        logger.exception("Recent: не удалось прочитать задачи")

    try:
        for operation in operations.list_operations(limit=per_source, db_path=db_path):
            items = operation.payload.get("items") or []
            title = (
                ", ".join(str(item.get("title") or "") for item in items[:3]).strip(", ")
                if isinstance(items, list)
                else ""
            )
            if not title:
                title = str(operation.payload.get("title") or operation.kind)
            entries.append(
                RecentEntry(
                    kind="operation",
                    title=title[:120],
                    timestamp=operation.created_at,
                    subtitle=f"{operation.kind} · {operation.status}",
                )
            )
    except Exception:  # noqa: BLE001
        logger.exception("Recent: не удалось прочитать журнал операций")

    try:
        for reminder in reminders.list_reminders(limit=per_source, db_path=db_path):
            entries.append(
                RecentEntry(
                    kind="reminder",
                    title=reminder.text,
                    timestamp=reminder.created_at,
                    subtitle=f"на {reminders.format_remind_at(reminder.remind_at)} · {reminder.status}",
                )
            )
    except Exception:  # noqa: BLE001
        logger.exception("Recent: не удалось прочитать напоминания")

    entries.sort(key=lambda entry: _parse_timestamp(entry.timestamp), reverse=True)
    return entries[:limit]


def format_recent(entries: list[RecentEntry]) -> str:
    if not entries:
        return "🕒 Последних событий пока нет."
    lines = [f"🕒 Последние события ({len(entries)}):"]
    for entry in entries:
        icon = _KIND_ICONS.get(entry.kind, "•")
        label = _KIND_LABELS.get(entry.kind, entry.kind)
        when = _format_timestamp(entry.timestamp)
        subtitle = f" ({entry.subtitle})" if entry.subtitle else ""
        lines.append(f"{icon} {label}: «{entry.title}»{subtitle} — {when}")
    return "\n".join(lines)
