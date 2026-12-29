"""Админ-поверхность Version 2 (этап 4.5): дашборд.

- collect_dashboard: сводные данные (статистика, проекты, очередь обзора,
  последние события, напоминания, запуски «Аналитика»);
- render_dashboard_html / build_dashboard_html: автономная HTML-страница (без
  внешних ресурсов) для Flask-маршрута /dashboard;
- build_dashboard_text: компактная сводка для Telegram-команды /dashboard.
"""
from __future__ import annotations

import html
import logging
from pathlib import Path
from typing import Any

from core import (
    analyst_journal,
    digests,
    projects,
    recent,
    reminders,
    review,
)

logger = logging.getLogger(__name__)

_CSS = """
body { font-family: -apple-system, Segoe UI, Roboto, Arial, sans-serif; margin: 0;
       background: #f5f6fa; color: #1f2330; }
header { background: #2c3e50; color: #fff; padding: 18px 28px; }
header h1 { margin: 0; font-size: 22px; }
main { max-width: 1100px; margin: 0 auto; padding: 20px 24px 48px; }
h2 { font-size: 18px; margin: 26px 0 10px; }
.grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(190px, 1fr));
        gap: 12px; }
.card { background: #fff; border-radius: 10px; padding: 14px 16px;
        box-shadow: 0 1px 3px rgba(0,0,0,.08); }
.card .label { color: #6b7280; font-size: 13px; }
.card .value { font-size: 26px; font-weight: 700; margin-top: 4px; }
table { border-collapse: collapse; width: 100%; background: #fff;
        border-radius: 10px; overflow: hidden; }
th, td { text-align: left; padding: 8px 12px; border-bottom: 1px solid #eef0f4;
         font-size: 14px; }
th { background: #eef1f7; color: #374151; }
.muted { color: #6b7280; font-size: 13px; }
.tag { display: inline-block; background: #e8edf7; border-radius: 6px;
       padding: 1px 7px; margin-right: 4px; font-size: 12px; }
ul.plain { list-style: none; padding: 0; margin: 0; }
ul.plain li { background: #fff; border-radius: 8px; padding: 8px 12px;
              margin-bottom: 6px; font-size: 14px; }
a { color: #2563eb; text-decoration: none; }
"""


def collect_dashboard(*, db_path: str | Path | None = None) -> dict[str, Any]:
    """Собирает все данные для дашборда."""
    stats = digests.collect_stats(db_path=db_path)
    summaries = projects.list_summaries(include_archived=False, db_path=db_path)
    queue = review.find_review_queue(db_path=db_path)
    recent_entries = recent.collect_recent(limit=15, db_path=db_path)
    pending_reminders = reminders.list_reminders(
        status=reminders.STATUS_PENDING, limit=10, db_path=db_path
    )
    runs = analyst_journal.list_runs(limit=5, db_path=db_path)
    return {
        "stats": stats,
        "projects": summaries,
        "queue": queue,
        "recent": recent_entries,
        "reminders": pending_reminders,
        "analyst_runs": runs,
    }


def _esc(value: Any) -> str:
    return html.escape(str(value if value is not None else ""), quote=True)


def render_dashboard_html(data: dict[str, Any]) -> str:
    stats = data.get("stats") or {}
    summaries = data.get("projects") or []
    queue = data.get("queue")
    recent_entries = data.get("recent") or []
    pending = data.get("reminders") or []
    runs = data.get("analyst_runs") or []

    cards = [
        ("Inbox (новых / всего)", f"{stats.get('inbox_new', 0)} / {stats.get('inbox_total', 0)}"),
        ("Задач всего", stats.get("tasks_total", 0)),
        ("Знаний всего", stats.get("knowledge_total", 0)),
        ("Связей знаний", stats.get("relations_total", 0)),
        ("Проектов активных", stats.get("projects_active", 0)),
        ("Напоминаний в ожидании", stats.get("reminders_pending", 0)),
    ]
    cards_html = "".join(
        f'<div class="card"><div class="label">{_esc(label)}</div>'
        f'<div class="value">{_esc(value)}</div></div>'
        for label, value in cards
    )

    projects_rows = "".join(
        f"<tr><td>{_esc(s.project.name)}</td>"
        f"<td>{_esc(projects.STATUS_LABELS_RU.get(s.project.status, s.project.status))}</td>"
        f"<td>{s.active_tasks}</td><td>{s.done_tasks}</td>"
        f"<td>{s.overdue_tasks}</td><td>{s.knowledge_count}</td>"
        f"<td>{_esc(s.next_due or '—')}</td></tr>"
        for s in summaries
    ) or '<tr><td colspan="7" class="muted">Проектов нет</td></tr>'

    recent_html = "".join(
        f"<li>{_esc(recent._KIND_LABELS.get(entry.kind, entry.kind))}: "
        f"«{_esc(entry.title)}»"
        + (f" <span class='muted'>({_esc(entry.subtitle)})</span>" if entry.subtitle else "")
        + f" <span class='muted'>— {_esc(recent._format_timestamp(entry.timestamp))}</span></li>"
        for entry in recent_entries
    ) or '<li class="muted">Событий пока нет</li>'

    reminders_html = "".join(
        f"<li>{_esc(reminders.format_remind_at(r.remind_at))} — {_esc(r.text)}</li>"
        for r in pending
    ) or '<li class="muted">Активных напоминаний нет</li>'

    runs_html = "".join(
        f"<tr><td>{_esc(recent._format_timestamp(run.started_at))}</td>"
        f"<td>{_esc(run.status)}</td><td>{run.notes_processed}/{run.notes_seen}</td>"
        f"<td>{run.articles_created}</td><td>{run.articles_merged}</td>"
        f"<td>{run.links_added}</td></tr>"
        for run in runs
    ) or '<tr><td colspan="6" class="muted">Запусков ещё не было</td></tr>'

    queue_html = (
        f"<p>Дублей: <b>{len(queue.duplicates)}</b> · "
        f"Сирот: <b>{len(queue.orphans)}</b> · "
        f"Устаревшего: <b>{len(queue.outdated)}</b></p>"
        if queue is not None
        else "<p class='muted'>Очередь обзора недоступна</p>"
    )

    return f"""<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>KomovSecretarBot — дашборд</title>
<style>{_CSS}</style>
</head>
<body>
<header><h1>KomovSecretarBot — админ-дашборд</h1></header>
<main>
<h2>Сводка</h2>
<div class="grid">{cards_html}</div>

<h2>Очередь обзора знаний</h2>
{queue_html}

<h2>Проекты</h2>
<table>
<tr><th>Проект</th><th>Статус</th><th>Активных задач</th><th>Выполнено</th>
<th>Просрочено</th><th>Знаний</th><th>Ближайший срок</th></tr>
{projects_rows}
</table>

<h2>Напоминания</h2>
<ul class="plain">{reminders_html}</ul>

<h2>Последние события</h2>
<ul class="plain">{recent_html}</ul>

<h2>Журнал «Аналитика»</h2>
<table>
<tr><th>Когда</th><th>Статус</th><th>Заметок обработано/всего</th>
<th>Создано статей</th><th>Слито</th><th>Связей</th></tr>
{runs_html}
</table>
</main>
</body>
</html>
"""


def build_dashboard_html(*, db_path: str | Path | None = None) -> str:
    return render_dashboard_html(collect_dashboard(db_path=db_path))


def build_dashboard_text(*, db_path: str | Path | None = None) -> str:
    """Компактная сводка для Telegram-команды /dashboard."""
    data = collect_dashboard(db_path=db_path)
    stats = data.get("stats") or {}
    queue = data.get("queue")
    lines = [
        "📊 Дашборд",
        f"📥 Inbox: {stats.get('inbox_new', 0)} новых из {stats.get('inbox_total', 0)}",
        f"📅 Задачи: {stats.get('tasks_total', 0)}",
        f"📚 Знания: {stats.get('knowledge_total', 0)} "
        f"(связей {stats.get('relations_total', 0)})",
        f"📁 Проекты: {stats.get('projects_active', 0)} активных "
        f"из {stats.get('projects_total', 0)}",
        f"⏰ Напоминаний в ожидании: {stats.get('reminders_pending', 0)}",
    ]
    if queue is not None:
        lines.append(
            f"🔎 Очередь обзора: дублей {len(queue.duplicates)}, "
            f"сирот {len(queue.orphans)}, устаревшего {len(queue.outdated)}"
        )
    lines.append("🌐 Веб-версия: /dashboard (Flask, порт 8080)")
    return "\n".join(lines)
