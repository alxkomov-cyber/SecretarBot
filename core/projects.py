"""Проекты Version 2 (этап 4.1): сущность, привязка задач и знаний, обзор.

Проект — именованное направление (таблица projects, миграция v9):
- name / name_key (регистронезависимый ключ), описание, статус
  (active / paused / done / archived), created_at / updated_at;
- привязка задач и заметок — по названию проекта: task_index.project,
  knowledge_items.project (и свойство «Проект» в Notion);
- sync_from_index автоматически регистрирует проекты, встреченные в задачах и знаниях;
- обзор: активные/выполненные/просроченные задачи, ближайший срок, знания проекта.
"""
from __future__ import annotations

import logging
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import config
from core import knowledge, storage, task_search

logger = logging.getLogger(__name__)

STATUS_ACTIVE = "active"
STATUS_PAUSED = "paused"
STATUS_DONE = "done"
STATUS_ARCHIVED = "archived"
ALL_STATUSES = (STATUS_ACTIVE, STATUS_PAUSED, STATUS_DONE, STATUS_ARCHIVED)
STATUS_LABELS_RU = {
    STATUS_ACTIVE: "Активен",
    STATUS_PAUSED: "На паузе",
    STATUS_DONE: "Завершён",
    STATUS_ARCHIVED: "Архив",
}
_STATUS_ORDER = {
    STATUS_ACTIVE: 0,
    STATUS_PAUSED: 1,
    STATUS_DONE: 2,
    STATUS_ARCHIVED: 3,
}
_STATUS_SYNONYMS = {
    "active": STATUS_ACTIVE, "активен": STATUS_ACTIVE, "активный": STATUS_ACTIVE,
    "в работе": STATUS_ACTIVE,
    "paused": STATUS_PAUSED, "пауза": STATUS_PAUSED, "на паузе": STATUS_PAUSED,
    "done": STATUS_DONE, "завершён": STATUS_DONE, "завершен": STATUS_DONE,
    "готов": STATUS_DONE, "готово": STATUS_DONE,
    "archived": STATUS_ARCHIVED, "архив": STATUS_ARCHIVED, "архивный": STATUS_ARCHIVED,
}
_UNSET = object()


@dataclass(frozen=True)
class Project:
    id: str
    name: str
    name_key: str
    description: str | None
    status: str
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class ProjectSummary:
    project: Project
    active_tasks: int = 0
    total_tasks: int = 0
    done_tasks: int = 0
    overdue_tasks: int = 0
    knowledge_count: int = 0
    next_due: str | None = None


@dataclass(frozen=True)
class ProjectOverview:
    project: Project
    summary: ProjectSummary
    tasks: tuple[Any, ...] = ()       # активные задачи (TaskInfo)
    knowledge: tuple[Any, ...] = ()   # активные знания (KnowledgeItem)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def normalize_name(value: Any) -> str:
    """Название проекта: обрезаем края и схлопываем пробелы."""
    return " ".join(str(value or "").split())


def name_key(value: Any) -> str:
    return normalize_name(value).casefold()


def resolve_status(value: Any) -> str | None:
    text = normalize_name(value).casefold()
    return _STATUS_SYNONYMS.get(text)


def normalize_status(value: Any) -> str:
    return resolve_status(value) or STATUS_ACTIVE


def _row_to_project(row: sqlite3.Row) -> Project:
    return Project(
        id=row["id"],
        name=row["name"],
        name_key=row["name_key"],
        description=row["description"],
        status=row["status"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


# --- сущность проекта ---

def sync_from_index(*, db_path: str | Path | None = None) -> list[Project]:
    """Регистрирует проекты, встреченные в задачах и знаниях. Возвращает новые."""
    storage.ensure_db(db_path)
    with storage.connect(db_path) as conn:
        rows = conn.execute(
            "SELECT DISTINCT project FROM task_index "
            "WHERE project IS NOT NULL AND TRIM(project) <> '' "
            "UNION "
            "SELECT DISTINCT project FROM knowledge_items "
            "WHERE project IS NOT NULL AND TRIM(project) <> '' AND status <> ?",
            (knowledge.STATUS_ARCHIVED,),
        ).fetchall()
        names: dict[str, str] = {}
        for row in rows:
            name = normalize_name(row["project"])
            key = name_key(name)
            if key and key not in names:
                names[key] = name
        if not names:
            return []
        existing = {
            row["name_key"]
            for row in conn.execute("SELECT name_key FROM projects").fetchall()
        }
        created: list[Project] = []
        now = _utc_now_iso()
        for key in sorted(names):
            if key in existing:
                continue
            name = names[key]
            project_id = uuid.uuid4().hex
            conn.execute(
                "INSERT INTO projects (id, name, name_key, description, status, "
                "created_at, updated_at) VALUES (?, ?, ?, NULL, ?, ?, ?)",
                (project_id, name, key, STATUS_ACTIVE, now, now),
            )
            existing.add(key)
            created.append(
                Project(
                    id=project_id,
                    name=name,
                    name_key=key,
                    description=None,
                    status=STATUS_ACTIVE,
                    created_at=now,
                    updated_at=now,
                )
            )
    if created:
        logger.info(
            "Проекты: зарегистрированы из индекса: %s",
            ", ".join(project.name for project in created),
        )
    return created


def create_project(
    name: str,
    *,
    description: str | None = None,
    status: str = STATUS_ACTIVE,
    db_path: str | Path | None = None,
) -> Project:
    """Создаёт проект. ValueError — пустое имя, дубль или неизвестный статус."""
    clean_name = normalize_name(name)
    if not clean_name:
        raise ValueError("Название проекта не может быть пустым.")
    canonical_status = resolve_status(status)
    if canonical_status is None:
        raise ValueError(f"Неизвестный статус проекта: {status!r}")
    key = clean_name.casefold()
    storage.ensure_db(db_path)
    with storage.connect(db_path) as conn:
        existing = conn.execute(
            "SELECT 1 FROM projects WHERE name_key = ?", (key,)
        ).fetchone()
        if existing is not None:
            raise ValueError(f"Проект «{clean_name}» уже существует.")
        project_id = uuid.uuid4().hex
        now = _utc_now_iso()
        clean_description = (description or "").strip() or None
        conn.execute(
            "INSERT INTO projects (id, name, name_key, description, status, "
            "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (project_id, clean_name, key, clean_description, canonical_status, now, now),
        )
    logger.info("Проекты: создан проект «%s»", clean_name)
    return Project(
        id=project_id,
        name=clean_name,
        name_key=key,
        description=clean_description,
        status=canonical_status,
        created_at=now,
        updated_at=now,
    )


def ensure_project(
    name: str,
    *,
    description: str | None = None,
    db_path: str | Path | None = None,
) -> Project:
    """Возвращает проект по имени, создавая его при отсутствии (идемпотентно)."""
    clean_name = normalize_name(name)
    if not clean_name:
        raise ValueError("Название проекта не может быть пустым.")
    key = clean_name.casefold()
    storage.ensure_db(db_path)
    with storage.connect(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM projects WHERE name_key = ?", (key,)
        ).fetchone()
    if row is not None:
        existing = _row_to_project(row)
        if description is not None and description.strip() != (existing.description or ""):
            updated = update_project(
                existing.id, description=description, db_path=db_path
            )
            if updated is not None:
                return updated
        return existing
    try:
        return create_project(
            clean_name, description=description, db_path=db_path
        )
    except ValueError:
        # Параллельный вызов успел создать проект — возвращаем существующий.
        existing = _find_project(clean_name, db_path=db_path)
        if existing is None:
            raise
        return existing


def _find_project(name_or_id: str, *, db_path: str | Path | None = None) -> Project | None:
    """Поиск без автосинхронизации: по id, затем по name_key."""
    value = str(name_or_id or "").strip()
    if not value:
        return None
    storage.ensure_db(db_path)
    with storage.connect(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM projects WHERE id = ?", (value,)
        ).fetchone()
        if row is None:
            row = conn.execute(
                "SELECT * FROM projects WHERE name_key = ?", (name_key(value),)
            ).fetchone()
    return _row_to_project(row) if row else None


def get_project(
    name_or_id: str, *, db_path: str | Path | None = None
) -> Project | None:
    """Проект по id или названию (регистронезависимо); сначала синхронизирует индекс."""
    sync_from_index(db_path=db_path)
    return _find_project(name_or_id, db_path=db_path)


def list_projects(
    *,
    status: str | None = None,
    db_path: str | Path | None = None,
) -> list[Project]:
    """Все проекты: активные → пауза → завершённые → архив, внутри — по названию."""
    sync_from_index(db_path=db_path)
    storage.ensure_db(db_path)
    with storage.connect(db_path) as conn:
        rows = conn.execute("SELECT * FROM projects").fetchall()
    projects = [_row_to_project(row) for row in rows]
    if status is not None and str(status).strip():
        canonical = resolve_status(status)
        if canonical is None:
            return []
        projects = [project for project in projects if project.status == canonical]
    projects.sort(
        key=lambda project: (
            _STATUS_ORDER.get(project.status, 99), project.name.casefold()
        )
    )
    return projects


def update_project(
    name_or_id: str,
    *,
    name: str | None = None,
    description: Any = _UNSET,
    status: str | None = None,
    db_path: str | Path | None = None,
) -> Project | None:
    """Обновляет проект. ValueError — пустое/занятое имя или неизвестный статус."""
    project = get_project(name_or_id, db_path=db_path)
    if project is None:
        return None
    new_name = project.name
    new_key = project.name_key
    if name is not None:
        clean_name = normalize_name(name)
        if not clean_name:
            raise ValueError("Название проекта не может быть пустым.")
        clean_key = clean_name.casefold()
        if clean_key != project.name_key:
            other = _find_project(clean_name, db_path=db_path)
            if other is not None and other.id != project.id:
                raise ValueError(f"Проект «{clean_name}» уже существует.")
            new_name, new_key = clean_name, clean_key
    new_status = project.status
    if status is not None:
        canonical_status = resolve_status(status)
        if canonical_status is None:
            raise ValueError(f"Неизвестный статус проекта: {status!r}")
        new_status = canonical_status
    new_description = project.description
    if description is not _UNSET:
        clean_description = (str(description) if description is not None else "").strip()
        new_description = clean_description or None
    updated_at = _utc_now_iso()
    storage.ensure_db(db_path)
    with storage.connect(db_path) as conn:
        conn.execute(
            "UPDATE projects SET name = ?, name_key = ?, description = ?, status = ?, "
            "updated_at = ? WHERE id = ?",
            (new_name, new_key, new_description, new_status, updated_at, project.id),
        )
    return _find_project(project.id, db_path=db_path)


def set_status(
    name_or_id: str, status: str, *, db_path: str | Path | None = None
) -> Project | None:
    return update_project(name_or_id, status=status, db_path=db_path)


# --- обзор проектов ---

def _knowledge_for_project(
    project: Project, *, db_path: str | Path | None = None
) -> list:
    items = knowledge.list_items(project=project.name, limit=100000, db_path=db_path)
    return [item for item in items if item.status != knowledge.STATUS_ARCHIVED]


def _build_overview(
    project: Project, *, db_path: str | Path | None = None
) -> ProjectOverview:
    all_tasks = task_search.search_tasks(
        project=project.name,
        include_done=True,
        limit=100000,
        db_path=db_path,
    )
    excluded = {status.casefold() for status in task_search.EXCLUDED_FROM_PLANS}
    active = [
        task for task in all_tasks if (task.status or "").casefold() not in excluded
    ]
    done = [
        task
        for task in all_tasks
        if (task.status or "").casefold() == task_search.STATUS_DONE.casefold()
    ]
    today = config.today_str()
    overdue = [
        task for task in active if task.due_date and task.due_date < today
    ]
    upcoming = [
        task.due_date for task in active if task.due_date and task.due_date >= today
    ]
    knowledge_items = _knowledge_for_project(project, db_path=db_path)
    summary = ProjectSummary(
        project=project,
        active_tasks=len(active),
        total_tasks=len(all_tasks),
        done_tasks=len(done),
        overdue_tasks=len(overdue),
        knowledge_count=len(knowledge_items),
        next_due=min(upcoming) if upcoming else None,
    )
    return ProjectOverview(
        project=project,
        summary=summary,
        tasks=tuple(active),
        knowledge=tuple(knowledge_items),
    )


def get_overview(
    name_or_id: str, *, db_path: str | Path | None = None
) -> ProjectOverview | None:
    """Карточка проекта: активные задачи, знания, сроки. None — если проекта нет."""
    project = get_project(name_or_id, db_path=db_path)
    if project is None:
        return None
    return _build_overview(project, db_path=db_path)


def list_summaries(
    *,
    include_archived: bool = False,
    db_path: str | Path | None = None,
) -> list[ProjectSummary]:
    """Краткий обзор всех проектов (для списка /projects)."""
    summaries: list[ProjectSummary] = []
    for project in list_projects(db_path=db_path):
        if not include_archived and project.status == STATUS_ARCHIVED:
            continue
        summaries.append(_build_overview(project, db_path=db_path).summary)
    return summaries


# --- форматирование для Telegram ---

def format_projects_list(summaries: list[ProjectSummary]) -> str:
    if not summaries:
        return (
            "📁 Проектов пока нет.\n"
            "Создать: /projects add <название>\n"
            "Или укажите проект в задаче/заметке — он появится сам."
        )
    lines = [f"📁 Проекты ({len(summaries)}):"]
    for summary in summaries:
        project = summary.project
        status_label = STATUS_LABELS_RU.get(project.status, project.status)
        tail = (
            f" — активных задач: {summary.active_tasks}, "
            f"знаний: {summary.knowledge_count}"
        )
        if summary.overdue_tasks:
            tail += f", просрочено: {summary.overdue_tasks}"
        if summary.next_due:
            tail += f", ближайший срок: {summary.next_due}"
        lines.append(f"• {project.name} [{status_label}]{tail}")
    lines.append("\nКарточка: /project <название>")
    return "\n".join(lines)


def format_project_card(overview: ProjectOverview) -> str:
    project = overview.project
    summary = overview.summary
    status_label = STATUS_LABELS_RU.get(project.status, project.status)
    lines = [f"📁 {project.name} [{status_label}]"]
    if project.description:
        lines.append(project.description)
    lines.append(
        f"Задачи: активных {summary.active_tasks}, выполнено {summary.done_tasks}, "
        f"всего {summary.total_tasks}"
    )
    if summary.overdue_tasks:
        lines.append(f"⚠️ Просрочено: {summary.overdue_tasks}")
    if summary.next_due:
        lines.append(f"Ближайший срок: {summary.next_due}")
    if overview.tasks:
        lines.append("\n📅 Активные задачи:")
        for index, task in enumerate(overview.tasks[:10], 1):
            due = f" ({task.due_date})" if task.due_date else ""
            lines.append(f"{index}. {task.title}{due}")
        if len(overview.tasks) > 10:
            lines.append(f"… и ещё {len(overview.tasks) - 10}")
    else:
        lines.append("\n📅 Активных задач нет.")
    if overview.knowledge:
        lines.append("\n📚 Знания:")
        for index, item in enumerate(overview.knowledge[:10], 1):
            lines.append(f"{index}. {item.title}")
        if len(overview.knowledge) > 10:
            lines.append(f"… и ещё {len(overview.knowledge) - 10}")
    else:
        lines.append("\n📚 Знаний по проекту нет.")
    return "\n".join(lines)
