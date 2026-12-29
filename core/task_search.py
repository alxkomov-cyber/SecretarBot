"""Поиск по задачам Version 2 (этап 2.4): структурированный индекс задач и фильтры.

`task_index` заполняется при синхронизации из Notion (core/search_sync.py):
статус, категория, теги, проект, дата. По умолчанию Done/Archived исключаются —
в «планы» они не попадают.
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from core import storage

logger = logging.getLogger(__name__)

STATUS_NOT_STARTED = "Not started"
STATUS_IN_PROGRESS = "In progress"
STATUS_DONE = "Done"
STATUS_ARCHIVED = "Archived"
EXCLUDED_FROM_PLANS = (STATUS_DONE, STATUS_ARCHIVED)
_EXCLUDED_LOWER = {status.casefold() for status in EXCLUDED_FROM_PLANS}

_TOKEN_RE = re.compile(r"\w+", re.UNICODE)


@dataclass(frozen=True)
class TaskInfo:
    page_id: str
    database_id: str
    title: str
    status: str | None
    category: str | None
    tags: tuple[str, ...]
    project: str | None
    due_date: str | None
    url: str | None
    last_edited_time: str


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _prop_text(prop: Any) -> str | None:
    """Текст из select / status / rich_text свойства (например, проект)."""
    if not isinstance(prop, dict):
        return None
    ptype = prop.get("type")
    if ptype in ("select", "status"):
        option = prop.get(ptype)
        if isinstance(option, dict):
            name = option.get("name")
            if isinstance(name, str) and name.strip():
                return name.strip()
        return None
    if ptype == "rich_text":
        text = "".join(t.get("plain_text", "") for t in prop.get("rich_text") or []).strip()
        return text or None
    return None


def _parse_task_page(page: dict) -> dict[str, Any] | None:
    """Достаёт поля задачи из страницы Notion. None — архивная или без id."""
    page_id = page.get("id")
    if not page_id or page.get("archived") or page.get("in_trash"):
        return None
    props = page.get("properties") or {}

    title = ""
    for prop in props.values():
        if isinstance(prop, dict) and prop.get("type") == "title":
            title = "".join(t.get("plain_text", "") for t in prop.get("title") or []).strip()
            break

    status = _prop_text(props.get("Статус"))
    category = _prop_text(props.get("Категория"))

    tags: list[str] = []
    tags_prop = props.get("Теги")
    if isinstance(tags_prop, dict) and tags_prop.get("type") == "multi_select":
        for option in tags_prop.get("multi_select") or []:
            if isinstance(option, dict) and option.get("name"):
                tags.append(str(option["name"]))

    project = _prop_text(props.get("Проект"))

    due_date = None
    date_prop = props.get("Дата")
    if isinstance(date_prop, dict) and date_prop.get("type") == "date":
        date_obj = date_prop.get("date")
        if isinstance(date_obj, dict) and date_obj.get("start"):
            due_date = str(date_obj["start"])[:10]

    return {
        "page_id": page_id,
        "title": title or "Без названия",
        "status": status,
        "category": category,
        "tags": tags,
        "project": project,
        "due_date": due_date,
        "url": page.get("url"),
        "last_edited_time": page.get("last_edited_time") or "",
    }


def refresh_from_pages(
    pages: list[dict], database_id: str, *, db_path: str | Path | None = None
) -> int:
    """Обновляет task_index по списку страниц Notion (upsert + удаление исчезнувших)."""
    parsed: list[dict[str, Any]] = []
    seen: set[str] = set()
    for page in pages:
        meta = _parse_task_page(page)
        if meta is None:
            continue
        seen.add(meta["page_id"])
        parsed.append(meta)

    storage.ensure_db(db_path)
    indexed_at = _utc_now_iso()
    with storage.connect(db_path) as conn:
        for meta in parsed:
            conn.execute(
                "INSERT INTO task_index "
                "(page_id, database_id, title, status, category, tags_json, project, due_date, "
                " url, last_edited_time, indexed_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(page_id) DO UPDATE SET database_id = excluded.database_id, "
                "title = excluded.title, status = excluded.status, category = excluded.category, "
                "tags_json = excluded.tags_json, project = excluded.project, "
                "due_date = excluded.due_date, url = excluded.url, "
                "last_edited_time = excluded.last_edited_time, indexed_at = excluded.indexed_at",
                (
                    meta["page_id"],
                    database_id,
                    meta["title"],
                    meta["status"],
                    meta["category"],
                    json.dumps(meta["tags"], ensure_ascii=False),
                    meta["project"],
                    meta["due_date"],
                    meta["url"],
                    meta["last_edited_time"],
                    indexed_at,
                ),
            )
        rows = conn.execute(
            "SELECT page_id FROM task_index WHERE database_id = ?", (database_id,)
        ).fetchall()
        for row in rows:
            if row["page_id"] not in seen:
                conn.execute("DELETE FROM task_index WHERE page_id = ?", (row["page_id"],))
    return len(parsed)


def count_tasks(*, db_path: str | Path | None = None) -> int:
    storage.ensure_db(db_path)
    with storage.connect(db_path) as conn:
        row = conn.execute("SELECT COUNT(*) AS n FROM task_index").fetchone()
    return int(row["n"])


def search_tasks(
    *,
    query: str | None = None,
    status: str | None = None,
    tags: list[str] | tuple[str, ...] | None = None,
    project: str | None = None,
    due_after: str | None = None,
    due_before: str | None = None,
    include_done: bool = False,
    limit: int = 20,
    db_path: str | Path | None = None,
) -> list[TaskInfo]:
    """Поиск задач по индексу с фильтрами. По умолчанию Done/Archived исключены."""
    if limit <= 0:
        return []
    storage.ensure_db(db_path)
    with storage.connect(db_path) as conn:
        rows = conn.execute("SELECT * FROM task_index").fetchall()

    status_filter = (
        status.strip().casefold() if isinstance(status, str) and status.strip() else None
    )
    tag_filter = [str(tag).strip().casefold() for tag in (tags or []) if str(tag).strip()]
    project_filter = (
        project.strip().casefold() if isinstance(project, str) and project.strip() else None
    )
    query_tokens = [token for token in _TOKEN_RE.findall((query or "").casefold()) if token]

    result: list[TaskInfo] = []
    for row in rows:
        row_status = row["status"] or ""
        row_status_cf = row_status.casefold()
        if status_filter:
            if row_status_cf != status_filter:
                continue
        elif not include_done and row_status_cf in _EXCLUDED_LOWER:
            continue

        row_project = row["project"] or ""
        if project_filter and row_project.casefold() != project_filter:
            continue

        try:
            row_tags = tuple(json.loads(row["tags_json"] or "[]"))
        except ValueError:
            row_tags = ()
        row_tags_cf = {tag.casefold() for tag in row_tags}
        if tag_filter and any(tag not in row_tags_cf for tag in tag_filter):
            continue

        due_date = row["due_date"]
        if due_after and (not due_date or due_date < due_after):
            continue
        if due_before and (not due_date or due_date > due_before):
            continue

        if query_tokens:
            haystack = " ".join(
                [row["title"] or "", row_project, " ".join(row_tags)]
            ).casefold()
            if not all(token in haystack for token in query_tokens):
                continue

        result.append(
            TaskInfo(
                page_id=row["page_id"],
                database_id=row["database_id"],
                title=row["title"],
                status=row["status"],
                category=row["category"],
                tags=row_tags,
                project=row["project"],
                due_date=due_date,
                url=row["url"],
                last_edited_time=row["last_edited_time"],
            )
        )

    result.sort(
        key=lambda task: (task.due_date is None, task.due_date or "", task.title.casefold())
    )
    return result[:limit]
