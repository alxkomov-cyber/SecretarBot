"""Синхронизация поискового индекса с Notion (этап 2.1).

Инкрементально по last_edited_time: страницы базы опрашиваются через
notion.query_database; тело страницы (notion.get_page_content) читается только
для новых или изменённых страниц; исчезнувшие из выдачи и архивные страницы
удаляются из индекса.

Запуск вручную (из папки Version2): `python -m core.search_sync`.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

import config
from core import entities, knowledge, projects, search_index, task_search
from services import notion

logger = logging.getLogger(__name__)


@dataclass
class SyncResult:
    database_id: str
    scanned: int = 0
    indexed: int = 0
    skipped: int = 0
    removed: int = 0
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.error is None

    def summary(self) -> str:
        if self.error:
            return f"{self.database_id}: ошибка — {self.error}"
        return (
            f"{self.database_id}: просмотрено {self.scanned}, "
            f"проиндексировано {self.indexed}, без изменений {self.skipped}, "
            f"удалено {self.removed}"
        )


def _databases() -> list[str]:
    databases: list[str] = []
    if config.NOTION_DB_ID:
        databases.append(config.NOTION_DB_ID)
    if config.KNOWLEDGE_DB_ID and config.KNOWLEDGE_DB_ID not in databases:
        databases.append(config.KNOWLEDGE_DB_ID)
    return databases


def _error_text(exc: Exception) -> str:
    message = getattr(exc, "message", None)
    return str(message) if message else str(exc)


def sync_database(database_id: str, *, db_path: str | Path | None = None) -> SyncResult:
    """Синхронизирует одну базу Notion с поисковым индексом."""
    result = SyncResult(database_id=database_id)
    try:
        pages = notion.query_database(database_id, {})
    except Exception as exc:  # noqa: BLE001 — ошибка одной базы не роняет остальные
        logger.exception(
            "Search sync: не удалось получить список страниц базы %s", database_id
        )
        result.error = _error_text(exc)
        return result

    seen: set[str] = set()
    watermark: str | None = None
    knowledge_bodies: dict[str, str] = {}
    for page in pages:
        page_id = page.get("id")
        if not page_id:
            continue
        if page.get("archived") or page.get("in_trash"):
            continue
        seen.add(page_id)
        result.scanned += 1

        last_edited = page.get("last_edited_time") or ""
        if last_edited and (watermark is None or last_edited > watermark):
            watermark = last_edited

        existing = search_index.get_document(page_id, db_path=db_path)
        if (
            existing is not None
            and existing.database_id == database_id
            and existing.last_edited_time == last_edited
        ):
            result.skipped += 1
            continue

        try:
            body = notion.get_page_content(page_id)
        except Exception:  # noqa: BLE001 — старую версию документа не удаляем
            logger.exception("Search sync: не удалось прочитать тело страницы %s", page_id)
            result.error = f"не удалось прочитать тело страницы {page_id}"
            continue

        search_index.index_document(
            page_id,
            database_id,
            title=notion.extract_page_title(page),
            body=body,
            meta_text=notion.extract_properties_text(page),
            url=page.get("url"),
            last_edited_time=last_edited,
            db_path=db_path,
        )
        if database_id == config.KNOWLEDGE_DB_ID:
            knowledge_bodies[page_id] = body
        result.indexed += 1

    if database_id == config.NOTION_DB_ID:
        try:
            task_search.refresh_from_pages(pages, database_id, db_path=db_path)
        except Exception:  # noqa: BLE001 — индекс задач не должен ронять синхронизацию
            logger.exception("Search sync: не удалось обновить индекс задач")
            if result.error is None:
                result.error = "не удалось обновить индекс задач"

    if database_id == config.KNOWLEDGE_DB_ID:
        try:
            knowledge.refresh_from_pages(pages, database_id, db_path=db_path)
            for page_id, body in knowledge_bodies.items():
                knowledge.update_body(page_id, body, db_path=db_path)
        except Exception:  # noqa: BLE001 — индекс знаний не должен ронять синхронизацию
            logger.exception("Search sync: не удалось обновить индекс знаний")
            if result.error is None:
                result.error = "не удалось обновить индекс знаний"

    try:
        projects.sync_from_index(db_path=db_path)
    except Exception:  # noqa: BLE001 — список проектов не должен ронять синхронизацию
        logger.exception("Search sync: не удалось обновить проекты")

    try:
        entities.sync_from_index(db_path=db_path)
    except Exception:  # noqa: BLE001 — упоминания сущностей не должны ронять синхронизацию
        logger.exception("Search sync: не удалось обновить сущности")

    result.removed = search_index.remove_missing(database_id, seen, db_path=db_path)
    search_index.set_sync_state(
        database_id,
        watermark=watermark,
        document_count=search_index.count_documents(database_id=database_id, db_path=db_path),
        db_path=db_path,
    )
    logger.info("Search sync: %s", result.summary())
    return result


def sync_all(*, db_path: str | Path | None = None) -> list[SyncResult]:
    """Синхронизирует все настроенные базы (задачи + знания, если задана)."""
    results: list[SyncResult] = []
    databases = _databases()
    if not databases:
        logger.warning("Search sync: не заданы ID баз Notion — синхронизировать нечего")
        return results
    for database_id in databases:
        results.append(sync_database(database_id, db_path=db_path))
    return results


def format_report(results: list[SyncResult]) -> str:
    if not results:
        return "Синхронизировать нечего: ID баз Notion не заданы."
    return "\n".join(result.summary() for result in results)


if __name__ == "__main__":
    from services.logging_setup import setup_logging

    setup_logging(config.LOG_LEVEL)
    print(format_report(sync_all()))
