"""Поиск командой /find Version 2 (этап 4.5).

Объединяет гибридный поиск (FTS + стемы + эмбеддинги по обеим базам) и поиск по
индексу задач (статус/теги/проект), убирает дубли по page_id и форматирует карточки.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

import config
from core import hybrid_search, task_search

logger = logging.getLogger(__name__)

_KIND_ICONS = {"task": "📅", "knowledge": "📚", "document": "📄"}
_KIND_LABELS = {"task": "Задача", "knowledge": "Знание", "document": "Документ"}


@dataclass(frozen=True)
class FindResult:
    page_id: str
    title: str
    kind: str
    url: str | None = None
    snippet: str = ""


def _kind_for_database(database_id: str | None) -> str:
    if database_id and config.NOTION_DB_ID and database_id == config.NOTION_DB_ID:
        return "task"
    if database_id and config.KNOWLEDGE_DB_ID and database_id == config.KNOWLEDGE_DB_ID:
        return "knowledge"
    return "document"


def find_all(
    query: str, *, limit: int = 8, db_path: str | Path | None = None
) -> list[FindResult]:
    """Найти задачи и знания по запросу (гибридный поиск + индекс задач)."""
    text = str(query or "").strip()
    if not text or limit <= 0:
        return []
    results: list[FindResult] = []
    seen: set[str] = set()
    try:
        hits = hybrid_search.hybrid_search(text, limit=limit, db_path=db_path)
    except Exception:  # noqa: BLE001 — фолбэк на поиск по задачам
        logger.exception("Find: гибридный поиск не удался")
        hits = []
    for hit in hits:
        if hit.page_id in seen:
            continue
        seen.add(hit.page_id)
        results.append(
            FindResult(
                page_id=hit.page_id,
                title=hit.title or "Без названия",
                kind=_kind_for_database(hit.database_id),
                url=hit.url,
                snippet=hit.snippet or "",
            )
        )
    try:
        tasks = task_search.search_tasks(
            query=text, limit=limit, db_path=db_path
        )
    except Exception:  # noqa: BLE001
        logger.exception("Find: поиск по задачам не удался")
        tasks = []
    for task in tasks:
        if task.page_id in seen or len(results) >= limit:
            continue
        seen.add(task.page_id)
        parts = [task.status or "", task.project or ""]
        if task.tags:
            parts.append("теги: " + ", ".join(task.tags))
        if task.due_date:
            parts.append(f"срок {task.due_date}")
        results.append(
            FindResult(
                page_id=task.page_id,
                title=task.title,
                kind="task",
                url=task.url,
                snippet=" · ".join(part for part in parts if part),
            )
        )
    return results[:limit]


def format_find_results(query: str, results: list[FindResult]) -> str:
    if not results:
        return f"🔍 По запросу «{query}» ничего не найдено."
    lines = [f"🔍 Найдено по запросу «{query}» ({len(results)}):"]
    for index, result in enumerate(results, 1):
        icon = _KIND_ICONS.get(result.kind, "📄")
        label = _KIND_LABELS.get(result.kind, result.kind)
        line = f"{index}. {icon} {label}: {result.title}"
        if result.snippet:
            snippet = " ".join(result.snippet.split())
            if len(snippet) > 140:
                snippet = snippet[:139] + "…"
            line += f"\n   {snippet}"
        if result.url:
            line += f"\n   {result.url}"
        lines.append(line)
    return "\n".join(lines)
