"""Корневое SQLite-хранилище Version 2: подключение и миграции схемы.

База по умолчанию: Version2/data/assistant.db (переопределяется ASSISTANT_DB_PATH).
Версия схемы хранится в PRAGMA user_version; каждая миграция применяется один раз.
"""
from __future__ import annotations

import logging
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

import config

logger = logging.getLogger(__name__)

MIGRATIONS: list[tuple[int, str]] = [
    (
        1,
        """
        CREATE TABLE IF NOT EXISTS inbox (
            id         TEXT PRIMARY KEY,
            created_at TEXT NOT NULL,
            source     TEXT NOT NULL,
            raw_text   TEXT NOT NULL,
            status     TEXT NOT NULL DEFAULT 'new',
            CHECK (length(trim(raw_text)) > 0)
        );
        CREATE INDEX IF NOT EXISTS ix_inbox_created_at ON inbox (created_at);
        CREATE INDEX IF NOT EXISTS ix_inbox_status ON inbox (status);

        -- Сырьё неизменяемо: запрещаем менять id/метку/источник/текст на уровне БД.
        CREATE TRIGGER IF NOT EXISTS inbox_raw_fields_immutable
        BEFORE UPDATE OF id, created_at, source, raw_text ON inbox
        BEGIN
            SELECT RAISE(ABORT, 'inbox: raw fields are immutable');
        END;
        """,
    ),
    (
        2,
        """
        CREATE TABLE IF NOT EXISTS operations (
            id         TEXT PRIMARY KEY,
            created_at TEXT NOT NULL,
            kind       TEXT NOT NULL,
            payload    TEXT NOT NULL,
            status     TEXT NOT NULL DEFAULT 'done',
            undone_at  TEXT,
            CHECK (status IN ('done', 'undone'))
        );
        CREATE INDEX IF NOT EXISTS ix_operations_created_at ON operations (created_at);
        CREATE INDEX IF NOT EXISTS ix_operations_status ON operations (status);
        """,
    ),
    (
        3,
        """
        CREATE TABLE IF NOT EXISTS pending_triage (
            id            TEXT PRIMARY KEY,
            created_at    TEXT NOT NULL,
            inbox_id      TEXT,
            payload       TEXT NOT NULL,
            status        TEXT NOT NULL DEFAULT 'open',
            resolved_at   TEXT,
            resolved_kind TEXT,
            CHECK (status IN ('open', 'resolved', 'cancelled'))
        );
        CREATE INDEX IF NOT EXISTS ix_pending_triage_status ON pending_triage (status);
        """,
    ),
    (
        4,
        """
        CREATE TABLE IF NOT EXISTS search_documents (
            page_id          TEXT PRIMARY KEY,
            database_id      TEXT NOT NULL,
            title            TEXT NOT NULL DEFAULT '',
            body             TEXT NOT NULL DEFAULT '',
            meta_text        TEXT NOT NULL DEFAULT '',
            url              TEXT,
            last_edited_time TEXT NOT NULL DEFAULT '',
            indexed_at       TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS ix_search_documents_database ON search_documents (database_id);

        CREATE VIRTUAL TABLE IF NOT EXISTS search_fts USING fts5(
            page_id UNINDEXED,
            database_id UNINDEXED,
            title,
            body,
            meta_text,
            tokenize = 'unicode61 remove_diacritics 2'
        );

        CREATE TABLE IF NOT EXISTS search_sync_state (
            database_id    TEXT PRIMARY KEY,
            last_sync_at   TEXT NOT NULL,
            watermark      TEXT,
            document_count INTEGER NOT NULL DEFAULT 0
        );
        """,
    ),
    (
        5,
        """
        CREATE VIRTUAL TABLE IF NOT EXISTS search_fts_norm USING fts5(
            page_id UNINDEXED,
            database_id UNINDEXED,
            stems,
            tokenize = 'unicode61 remove_diacritics 2'
        );

        CREATE TABLE IF NOT EXISTS search_embeddings (
            page_id    TEXT PRIMARY KEY,
            model      TEXT NOT NULL,
            dim        INTEGER NOT NULL,
            vector     BLOB NOT NULL,
            updated_at TEXT NOT NULL
        );
        """,
    ),
    (
        6,
        """
        CREATE TABLE IF NOT EXISTS task_index (
            page_id          TEXT PRIMARY KEY,
            database_id      TEXT NOT NULL,
            title            TEXT NOT NULL DEFAULT '',
            status           TEXT,
            category         TEXT,
            tags_json        TEXT NOT NULL DEFAULT '[]',
            project          TEXT,
            due_date         TEXT,
            url              TEXT,
            last_edited_time TEXT NOT NULL DEFAULT '',
            indexed_at       TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS ix_task_index_status ON task_index (status);
        CREATE INDEX IF NOT EXISTS ix_task_index_due ON task_index (due_date);
        """,
    ),
    (
        7,
        """
        CREATE TABLE IF NOT EXISTS knowledge_items (
            page_id          TEXT PRIMARY KEY,
            database_id      TEXT NOT NULL,
            title            TEXT NOT NULL DEFAULT '',
            kind             TEXT NOT NULL DEFAULT 'Статья',
            status           TEXT NOT NULL DEFAULT 'Актуально',
            tags_json        TEXT NOT NULL DEFAULT '[]',
            project          TEXT,
            sources_json     TEXT NOT NULL DEFAULT '[]',
            body             TEXT NOT NULL DEFAULT '',
            blocks_json      TEXT NOT NULL DEFAULT '[]',
            url              TEXT,
            last_edited_time TEXT NOT NULL DEFAULT '',
            indexed_at       TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS ix_knowledge_items_status ON knowledge_items (status);
        CREATE INDEX IF NOT EXISTS ix_knowledge_items_kind ON knowledge_items (kind);
        CREATE INDEX IF NOT EXISTS ix_knowledge_items_project ON knowledge_items (project);

        CREATE TABLE IF NOT EXISTS knowledge_relations (
            source_page_id TEXT NOT NULL,
            target_page_id TEXT NOT NULL,
            relation_type  TEXT NOT NULL DEFAULT 'связано',
            created_at     TEXT NOT NULL,
            PRIMARY KEY (source_page_id, target_page_id, relation_type),
            CHECK (source_page_id <> target_page_id)
        );
        CREATE INDEX IF NOT EXISTS ix_knowledge_relations_target
            ON knowledge_relations (target_page_id);
        CREATE INDEX IF NOT EXISTS ix_knowledge_relations_type
            ON knowledge_relations (relation_type);
        """,
    ),
    (
        8,
        """
        CREATE TABLE IF NOT EXISTS analyst_runs (
            id               TEXT PRIMARY KEY,
            started_at       TEXT NOT NULL,
            finished_at      TEXT NOT NULL,
            status           TEXT NOT NULL DEFAULT 'done',
            notes_seen       INTEGER NOT NULL DEFAULT 0,
            notes_processed  INTEGER NOT NULL DEFAULT 0,
            articles_created INTEGER NOT NULL DEFAULT 0,
            articles_merged  INTEGER NOT NULL DEFAULT 0,
            links_added      INTEGER NOT NULL DEFAULT 0,
            details          TEXT NOT NULL DEFAULT '{}'
        );
        CREATE INDEX IF NOT EXISTS ix_analyst_runs_started_at ON analyst_runs (started_at);
        """,
    ),
    (
        9,
        """
        CREATE TABLE IF NOT EXISTS projects (
            id          TEXT PRIMARY KEY,
            name        TEXT NOT NULL,
            name_key    TEXT NOT NULL UNIQUE,
            description TEXT,
            status      TEXT NOT NULL DEFAULT 'active',
            created_at  TEXT NOT NULL,
            updated_at  TEXT NOT NULL,
            CHECK (status IN ('active', 'paused', 'done', 'archived'))
        );
        CREATE INDEX IF NOT EXISTS ix_projects_status ON projects (status);
        """,
    ),
    (
        10,
        """
        CREATE TABLE IF NOT EXISTS reminders (
            id         TEXT PRIMARY KEY,
            created_at TEXT NOT NULL,
            remind_at  TEXT NOT NULL,
            text       TEXT NOT NULL,
            page_id    TEXT,
            status     TEXT NOT NULL DEFAULT 'pending',
            sent_at    TEXT,
            CHECK (status IN ('pending', 'sent', 'cancelled')),
            CHECK (length(trim(text)) > 0)
        );
        CREATE INDEX IF NOT EXISTS ix_reminders_status_at ON reminders (status, remind_at);

        CREATE TABLE IF NOT EXISTS task_recurrences (
            id             TEXT PRIMARY KEY,
            created_at     TEXT NOT NULL,
            updated_at     TEXT NOT NULL,
            title          TEXT NOT NULL,
            details        TEXT NOT NULL DEFAULT '',
            category       TEXT NOT NULL DEFAULT 'Входящие',
            tags_json      TEXT NOT NULL DEFAULT '[]',
            project        TEXT,
            rule           TEXT NOT NULL,
            next_date      TEXT NOT NULL,
            source_page_id TEXT,
            last_page_id   TEXT,
            last_fired_at  TEXT,
            enabled        INTEGER NOT NULL DEFAULT 1
        );
        CREATE INDEX IF NOT EXISTS ix_task_recurrences_next_date
            ON task_recurrences (enabled, next_date);

        CREATE TABLE IF NOT EXISTS task_rollovers (
            page_id         TEXT PRIMARY KEY,
            rollover_count  INTEGER NOT NULL DEFAULT 0,
            last_rolled_on  TEXT,
            first_rolled_on TEXT,
            updated_at      TEXT NOT NULL
        );
        """,
    ),
    (
        11,
        """
        CREATE TABLE IF NOT EXISTS entities (
            id         TEXT PRIMARY KEY,
            name       TEXT NOT NULL,
            name_key   TEXT NOT NULL,
            kind       TEXT NOT NULL DEFAULT 'person',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE (name_key, kind),
            CHECK (kind IN ('person', 'company'))
        );
        CREATE INDEX IF NOT EXISTS ix_entities_kind ON entities (kind);

        CREATE TABLE IF NOT EXISTS entity_links (
            entity_id   TEXT NOT NULL,
            target_type TEXT NOT NULL,
            target_id   TEXT NOT NULL,
            created_at  TEXT NOT NULL,
            PRIMARY KEY (entity_id, target_type, target_id),
            CHECK (target_type IN ('task', 'knowledge'))
        );
        CREATE INDEX IF NOT EXISTS ix_entity_links_target
            ON entity_links (target_type, target_id);
        """,
    ),
    (
        12,
        """
        CREATE TABLE IF NOT EXISTS qa_log (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at    TEXT NOT NULL,
            query         TEXT NOT NULL,
            found         INTEGER NOT NULL DEFAULT 0,
            sources_count INTEGER NOT NULL DEFAULT 0,
            CHECK (found IN (0, 1))
        );
        CREATE INDEX IF NOT EXISTS ix_qa_log_created_at ON qa_log (created_at);
        """,
    ),
]

_initialized_paths: set[str] = set()
_init_lock = threading.Lock()


def resolve_path(db_path: str | Path | None = None) -> Path:
    """Путь к базе: аргумент, иначе config.DB_PATH."""
    return Path(db_path) if db_path is not None else Path(config.DB_PATH)


@contextmanager
def connect(db_path: str | Path | None = None) -> Iterator[sqlite3.Connection]:
    """Новое соединение: коммит при успехе, откат при исключении, закрытие в finally."""
    path = resolve_path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        conn.execute("PRAGMA journal_mode = WAL")
    except sqlite3.DatabaseError:
        logger.warning("SQLite: не удалось включить WAL для %s", path)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db(db_path: str | Path | None = None) -> None:
    """Создаёт/обновляет схему до последней версии (идемпотентно)."""
    path = resolve_path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with connect(path) as conn:
        current = conn.execute("PRAGMA user_version").fetchone()[0]
        for version, sql in MIGRATIONS:
            if version > current:
                conn.executescript(sql)
                conn.execute(f"PRAGMA user_version = {int(version)}")
                current = version
                logger.info("SQLite: применена миграция схемы v%d (%s)", version, path)
    _initialized_paths.add(str(path))


def ensure_db(db_path: str | Path | None = None) -> Path:
    """Гарантирует, что схема инициализирована (с кэшем путей в процессе)."""
    path = resolve_path(db_path)
    key = str(path)
    if key in _initialized_paths and path.exists():
        return path
    with _init_lock:
        if key not in _initialized_paths or not path.exists():
            init_db(path)
    return path
