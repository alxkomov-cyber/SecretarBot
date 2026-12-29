"""Дайджесты и статистика Version 2 (этап 4.3).

- Утренний дайджест (`build_morning_digest`): задачи на сегодня, просрочка,
  ближайшие 3 дня, напоминания на сегодня, новые знания, очередь обзора.
- Недельный обзор (`build_weekly_digest`): итоги предыдущих 7 дней (выполненные
  задачи, активные/просроченные, планы на неделю, знания, проекты, аналитик).
- `/stats` (`collect_stats` / `format_stats`): сводные счётчики по всем слоям.
"""
from __future__ import annotations

import logging
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import config
from core import analyst_journal, inbox, knowledge, projects, reminders, review, task_search

logger = logging.getLogger(__name__)

_WEEKDAYS_RU = ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс")
_EXCLUDED_TASK_STATUSES = {status.casefold() for status in task_search.EXCLUDED_FROM_PLANS}


def _coerce_date(value: date | str | None) -> date:
    if value is None:
        return date.fromisoformat(config.today_str())
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    try:
        return date.fromisoformat(text[:10])
    except ValueError as exc:
        raise ValueError(f"Не удалось разобрать дату: {value!r}") from exc


def _local_date_of(utc_iso: str | None) -> str:
    """UTC ISO -> локальная дата YYYY-MM-DD (пустая строка при ошибке)."""
    if not utc_iso:
        return ""
    try:
        parsed = datetime.fromisoformat(str(utc_iso))
    except (TypeError, ValueError):
        return ""
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(config.TIMEZONE).strftime("%Y-%m-%d")


def _format_date_ru(value: date) -> str:
    return f"{value.strftime('%d.%m.%Y')} ({_WEEKDAYS_RU[value.weekday()]})"


def _all_tasks(db_path: str | Path | None) -> list:
    return task_search.search_tasks(
        include_done=True, limit=100000, db_path=db_path
    )


def _all_knowledge(db_path: str | Path | None) -> list:
    return knowledge.list_items(limit=100000, db_path=db_path)


def _task_is_active(task) -> bool:
    return (task.status or "").casefold() not in _EXCLUDED_TASK_STATUSES


# --- утренний дайджест ---

def build_morning_digest(
    *, today: date | str | None = None, db_path: str | Path | None = None
) -> str:
    today_date = _coerce_date(today)
    today_iso = today_date.isoformat()

    tasks = _all_tasks(db_path)
    active = [task for task in tasks if _task_is_active(task)]
    overdue = [
        task for task in active if task.due_date and task.due_date < today_iso
    ]
    overdue.sort(key=lambda task: (task.due_date or "", task.title.casefold()))
    due_today = sorted(
        (task for task in active if task.due_date == today_iso),
        key=lambda task: task.title.casefold(),
    )
    soon_end = (today_date + timedelta(days=3)).isoformat()
    upcoming = [
        task
        for task in active
        if task.due_date and today_iso < task.due_date <= soon_end
    ]
    upcoming.sort(key=lambda task: (task.due_date or "", task.title.casefold()))

    pending_reminders = reminders.list_reminders(
        status=reminders.STATUS_PENDING, limit=1000, db_path=db_path
    )
    today_reminders = [
        reminder
        for reminder in pending_reminders
        if _local_date_of(reminder.remind_at) == today_iso
    ]

    items = _all_knowledge(db_path)
    active_items = [item for item in items if item.status != knowledge.STATUS_ARCHIVED]
    new_knowledge = [
        item
        for item in active_items
        if _local_date_of(item.last_edited_time or item.indexed_at) == today_iso
    ]
    queue = review.find_review_queue(items=active_items, db_path=db_path)

    lines = [f"☀️ Доброе утро! {_format_date_ru(today_date)}"]
    lines.append(
        f"📅 Задач на сегодня: {len(due_today)}, просрочено: {len(overdue)}"
    )
    if not overdue and not due_today:
        lines.append("✅ Задач на сегодня нет.")

    if overdue:
        lines.append("⚠️ Просрочено:")
        for task in overdue[:5]:
            lines.append(f"• {task.title} ({task.due_date})")
        if len(overdue) > 5:
            lines.append(f"… и ещё {len(overdue) - 5}")

    if due_today:
        lines.append("📌 Сегодня:")
        for task in due_today[:7]:
            status = (
                f" [{task.status}]"
                if task.status and task.status.casefold() == "in progress"
                else ""
            )
            lines.append(f"• {task.title}{status}")
        if len(due_today) > 7:
            lines.append(f"… и ещё {len(due_today) - 7}")

    if upcoming:
        lines.append(f"🗓 Ближайшие 3 дня ({len(upcoming)}):")
        for task in upcoming[:5]:
            lines.append(f"• {task.title} — {task.due_date}")
        if len(upcoming) > 5:
            lines.append(f"… и ещё {len(upcoming) - 5}")

    if today_reminders:
        lines.append(f"⏰ Напоминания на сегодня ({len(today_reminders)}):")
        for reminder in today_reminders[:5]:
            lines.append(
                f"• {reminders.format_remind_at(reminder.remind_at)} — {reminder.text}"
            )

    if new_knowledge:
        lines.append(f"📚 Новых знаний за сутки: {len(new_knowledge)}")

    if queue.total:
        lines.append(
            f"🔎 Очередь обзора: дублей {len(queue.duplicates)}, "
            f"сирот {len(queue.orphans)}, устаревшего {len(queue.outdated)}"
        )
    return "\n".join(lines)


# --- недельный обзор ---

def build_weekly_digest(
    *, today: date | str | None = None, db_path: str | Path | None = None
) -> str:
    """Обзор предыдущих 7 дней (неделя, закончившаяся вчера)."""
    today_date = _coerce_date(today)
    end_date = today_date - timedelta(days=1)
    start_date = end_date - timedelta(days=6)
    start_iso = start_date.isoformat()
    end_iso = end_date.isoformat()
    today_iso = today_date.isoformat()
    next_week_end = (today_date + timedelta(days=7)).isoformat()

    tasks = _all_tasks(db_path)
    active = [task for task in tasks if _task_is_active(task)]
    overdue = [task for task in active if task.due_date and task.due_date < today_iso]
    done_in_period = [
        task
        for task in tasks
        if (task.status or "").casefold() == task_search.STATUS_DONE.casefold()
        and start_iso <= _local_date_of(task.last_edited_time) <= end_iso
    ]
    next_week = [
        task
        for task in active
        if task.due_date and today_iso <= task.due_date <= next_week_end
    ]
    next_week.sort(key=lambda task: (task.due_date or "", task.title.casefold()))

    items = _all_knowledge(db_path)
    active_items = [item for item in items if item.status != knowledge.STATUS_ARCHIVED]
    new_items = [
        item
        for item in active_items
        if start_iso <= _local_date_of(item.last_edited_time or item.indexed_at) <= end_iso
    ]
    queue = review.find_review_queue(items=active_items, db_path=db_path)

    summaries = projects.list_summaries(db_path=db_path)
    pending_reminders = reminders.count_reminders(
        status=reminders.STATUS_PENDING, db_path=db_path
    )
    last_run = analyst_journal.last_run(db_path=db_path)

    lines = [
        f"📊 Недельный обзор: {start_date.strftime('%d.%m.%Y')} – {end_date.strftime('%d.%m.%Y')}"
    ]
    lines.append(f"✅ Выполнено задач: {len(done_in_period)}")
    if done_in_period:
        for task in done_in_period[:5]:
            lines.append(f"• {task.title}")
        if len(done_in_period) > 5:
            lines.append(f"… и ещё {len(done_in_period) - 5}")
    lines.append(f"📅 Активных задач: {len(active)}, просрочено: {len(overdue)}")
    lines.append(f"🗓 На следующую неделю: {len(next_week)}")
    for task in next_week[:5]:
        lines.append(f"• {task.title} — {task.due_date}")
    if len(next_week) > 5:
        lines.append(f"… и ещё {len(next_week) - 5}")
    lines.append(
        f"📚 Знания: всего {len(active_items)}, новых за неделю {len(new_items)}"
    )
    if summaries:
        lines.append(f"📁 Проекты ({len(summaries)}):")
        for summary in summaries[:5]:
            lines.append(
                f"• {summary.project.name} — задач {summary.active_tasks}, "
                f"знаний {summary.knowledge_count}"
            )
        if len(summaries) > 5:
            lines.append(f"… и ещё {len(summaries) - 5}")
    else:
        lines.append("📁 Проектов нет.")
    lines.append(f"⏰ Напоминаний в ожидании: {pending_reminders}")
    lines.append(
        f"🔎 Обзор: дублей {len(queue.duplicates)}, "
        f"сирот {len(queue.orphans)}, устаревшего {len(queue.outdated)}"
    )
    if last_run is not None:
        run_date = _local_date_of(last_run.started_at) or last_run.started_at
        lines.append(
            f"🧠 Аналитик: {run_date} — {last_run.status} "
            f"(создано {last_run.articles_created}, слито {last_run.articles_merged})"
        )
    else:
        lines.append("🧠 Аналитик: запусков ещё не было.")
    return "\n".join(lines)


# --- /stats ---

def collect_stats(*, db_path: str | Path | None = None) -> dict[str, Any]:
    tasks = _all_tasks(db_path)
    task_statuses: dict[str, int] = {}
    for task in tasks:
        status = (task.status or "").strip() or "Без статуса"
        task_statuses[status] = task_statuses.get(status, 0) + 1

    items = _all_knowledge(db_path)
    knowledge_statuses: dict[str, int] = {}
    for item in items:
        knowledge_statuses[item.status] = knowledge_statuses.get(item.status, 0) + 1

    queue = review.find_review_queue(items=items, db_path=db_path)
    relations = knowledge.list_relations(db_path=db_path)
    all_projects = projects.list_projects(db_path=db_path)
    active_projects = [
        project for project in all_projects if project.status == projects.STATUS_ACTIVE
    ]
    return {
        "inbox_total": inbox.count_items(db_path=db_path),
        "inbox_new": inbox.count_items(status=inbox.STATUS_NEW, db_path=db_path),
        "tasks_total": len(tasks),
        "task_statuses": task_statuses,
        "knowledge_total": len(items),
        "knowledge_statuses": knowledge_statuses,
        "relations_total": len(relations),
        "orphans": len(queue.orphans),
        "duplicates": len(queue.duplicates),
        "outdated": len(queue.outdated),
        "projects_total": len(all_projects),
        "projects_active": len(active_projects),
        "reminders_pending": reminders.count_reminders(
            status=reminders.STATUS_PENDING, db_path=db_path
        ),
        "last_analyst_run": analyst_journal.last_run(db_path=db_path),
    }


def format_stats(stats: dict[str, Any]) -> str:
    lines = ["📊 Статистика"]
    lines.append(
        f"📥 Inbox: всего {stats['inbox_total']} (новых {stats['inbox_new']})"
    )
    lines.append(f"📅 Задачи (всего {stats['tasks_total']}):")
    if stats["task_statuses"]:
        for status, count in sorted(stats["task_statuses"].items()):
            lines.append(f"  • {status}: {count}")
    else:
        lines.append("  • нет задач")
    lines.append(f"📚 Знания (всего {stats['knowledge_total']}):")
    if stats["knowledge_statuses"]:
        for status, count in sorted(stats["knowledge_statuses"].items()):
            lines.append(f"  • {status}: {count}")
    else:
        lines.append("  • нет знаний")
    lines.append(f"  🔗 Связей: {stats['relations_total']}")
    lines.append(
        f"  🧩 Сирот: {stats['orphans']} · 🔀 Дублей: {stats['duplicates']} · "
        f"⏳ Устаревшего: {stats['outdated']}"
    )
    lines.append(
        f"📁 Проекты: всего {stats['projects_total']} "
        f"(активных {stats['projects_active']})"
    )
    lines.append(f"⏰ Напоминания: ожидает {stats['reminders_pending']}")
    last_run = stats.get("last_analyst_run")
    if last_run is not None:
        run_date = _local_date_of(last_run.started_at) or last_run.started_at
        lines.append(
            f"🧠 Аналитик: {run_date} — {last_run.status} "
            f"(создано {last_run.articles_created}, слито {last_run.articles_merged})"
        )
    else:
        lines.append("🧠 Аналитик: запусков ещё не было.")
    return "\n".join(lines)


def build_stats(*, db_path: str | Path | None = None) -> str:
    return format_stats(collect_stats(db_path=db_path))
