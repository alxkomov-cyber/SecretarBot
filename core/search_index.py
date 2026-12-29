"""Поисковый индекс Version 2 на SQLite FTS5 (BM25).

Этапы 2.1–2.2:
- точный FTS5-индекс (search_fts) по заголовку, телу и свойствам;
- нормализованный FTS5-индекс по стемам (search_fts_norm) — русская морфология;
- эмбеддинги документов (search_embeddings) для векторного ранжирования;
- синхронизация с Notion — core/search_sync.py; гибридный поиск — core/hybrid_search.py.

Таблицы (миграции v4–v5):
- search_documents — документы (страницы Notion): заголовок, тело, мета-текст свойств;
- search_fts — FTS5 по точным формам; search_fts_norm — FTS5 по стемам;
- search_embeddings — векторы документов; search_sync_state — состояние синхронизации.
"""
from __future__ import annotations

import logging
import math
import re
from array import array
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from core import embeddings, storage, textnorm

logger = logging.getLogger(__name__)

_TOKEN_RE = re.compile(r"\w+", re.UNICODE)
DEFAULT_MIN_COSINE = 0.1


@dataclass(frozen=True)
class IndexedDocument:
    page_id: str
    database_id: str
    title: str
    body: str
    meta_text: str
    url: str | None
    last_edited_time: str
    indexed_at: str


@dataclass(frozen=True)
class SearchHit:
    page_id: str
    database_id: str
    title: str
    url: str | None
    last_edited_time: str
    score: float
    snippet: str


@dataclass(frozen=True)
class SyncState:
    database_id: str
    last_sync_at: str
    watermark: str | None
    document_count: int


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _row_to_document(row) -> IndexedDocument:
    return IndexedDocument(
        page_id=row["page_id"],
        database_id=row["database_id"],
        title=row["title"],
        body=row["body"],
        meta_text=row["meta_text"],
        url=row["url"],
        last_edited_time=row["last_edited_time"],
        indexed_at=row["indexed_at"],
    )


def _vector_to_blob(vector: list[float]) -> bytes:
    return array("f", vector).tobytes()


def _blob_to_vector(blob: bytes) -> list[float]:
    arr = array("f")
    arr.frombytes(blob)
    return list(arr)


def get_document(page_id: str, *, db_path: str | Path | None = None) -> IndexedDocument | None:
    storage.ensure_db(db_path)
    with storage.connect(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM search_documents WHERE page_id = ?", (page_id,)
        ).fetchone()
    return _row_to_document(row) if row else None


def count_documents(*, database_id: str | None = None, db_path: str | Path | None = None) -> int:
    storage.ensure_db(db_path)
    with storage.connect(db_path) as conn:
        if database_id is None:
            row = conn.execute("SELECT COUNT(*) AS n FROM search_documents").fetchone()
        else:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM search_documents WHERE database_id = ?",
                (database_id,),
            ).fetchone()
    return int(row["n"])


def _write_derived(
    conn,
    page_id: str,
    database_id: str,
    title: str,
    body: str,
    meta_text: str,
    updated_at: str,
) -> None:
    """Обновляет производные представления документа: стемы и эмбеддинг."""
    combined = " ".join(part for part in (title, meta_text, body) if part)
    stems_text = textnorm.stems_text(combined)

    conn.execute("DELETE FROM search_fts_norm WHERE page_id = ?", (page_id,))
    conn.execute(
        "INSERT INTO search_fts_norm (page_id, database_id, stems) VALUES (?, ?, ?)",
        (page_id, database_id, stems_text),
    )

    embedder = embeddings.get_embedder()
    vector = embedder.embed_text(combined)
    conn.execute(
        "INSERT INTO search_embeddings (page_id, model, dim, vector, updated_at) "
        "VALUES (?, ?, ?, ?, ?) "
        "ON CONFLICT(page_id) DO UPDATE SET model = excluded.model, dim = excluded.dim, "
        "vector = excluded.vector, updated_at = excluded.updated_at",
        (page_id, embedder.name, len(vector), _vector_to_blob(vector), updated_at),
    )


def index_document(
    page_id: str,
    database_id: str,
    *,
    title: str = "",
    body: str = "",
    meta_text: str = "",
    url: str | None = None,
    last_edited_time: str = "",
    db_path: str | Path | None = None,
) -> IndexedDocument:
    """Добавляет или обновляет документ в индексе (идемпотентно по page_id)."""
    indexed_at = _utc_now_iso()
    storage.ensure_db(db_path)
    with storage.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO search_documents "
            "(page_id, database_id, title, body, meta_text, url, last_edited_time, indexed_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(page_id) DO UPDATE SET "
            "database_id = excluded.database_id, title = excluded.title, body = excluded.body, "
            "meta_text = excluded.meta_text, url = excluded.url, "
            "last_edited_time = excluded.last_edited_time, indexed_at = excluded.indexed_at",
            (page_id, database_id, title, body, meta_text, url, last_edited_time, indexed_at),
        )
        conn.execute("DELETE FROM search_fts WHERE page_id = ?", (page_id,))
        conn.execute(
            "INSERT INTO search_fts (page_id, database_id, title, body, meta_text) "
            "VALUES (?, ?, ?, ?, ?)",
            (page_id, database_id, title, body, meta_text),
        )
        _write_derived(conn, page_id, database_id, title, body, meta_text, indexed_at)
    logger.info("Search index: проиндексировано %s (%s)", page_id, database_id)
    return IndexedDocument(
        page_id=page_id,
        database_id=database_id,
        title=title,
        body=body,
        meta_text=meta_text,
        url=url,
        last_edited_time=last_edited_time,
        indexed_at=indexed_at,
    )


def remove_document(page_id: str, *, db_path: str | Path | None = None) -> bool:
    storage.ensure_db(db_path)
    with storage.connect(db_path) as conn:
        cursor = conn.execute("DELETE FROM search_documents WHERE page_id = ?", (page_id,))
        conn.execute("DELETE FROM search_fts WHERE page_id = ?", (page_id,))
        conn.execute("DELETE FROM search_fts_norm WHERE page_id = ?", (page_id,))
        conn.execute("DELETE FROM search_embeddings WHERE page_id = ?", (page_id,))
        return cursor.rowcount > 0


def remove_missing(
    database_id: str, keep_page_ids: set[str], *, db_path: str | Path | None = None
) -> int:
    """Удаляет из индекса документы базы, которых больше нет в Notion."""
    storage.ensure_db(db_path)
    stale: list[str] = []
    with storage.connect(db_path) as conn:
        rows = conn.execute(
            "SELECT page_id FROM search_documents WHERE database_id = ?", (database_id,)
        ).fetchall()
        for row in rows:
            page_id = row["page_id"]
            if page_id in keep_page_ids:
                continue
            conn.execute("DELETE FROM search_documents WHERE page_id = ?", (page_id,))
            conn.execute("DELETE FROM search_fts WHERE page_id = ?", (page_id,))
            conn.execute("DELETE FROM search_fts_norm WHERE page_id = ?", (page_id,))
            conn.execute("DELETE FROM search_embeddings WHERE page_id = ?", (page_id,))
            stale.append(page_id)
    if stale:
        logger.info(
            "Search index: удалено устаревших документов %d (%s)", len(stale), database_id
        )
    return len(stale)


def ensure_derived_index(*, db_path: str | Path | None = None) -> int:
    """Достраивает стемы и эмбеддинги документам, проиндексированным до 2.2."""
    storage.ensure_db(db_path)
    rebuilt = 0
    with storage.connect(db_path) as conn:
        rows = conn.execute(
            "SELECT d.page_id AS page_id, d.database_id AS database_id, d.title AS title, "
            "       d.body AS body, d.meta_text AS meta_text, d.indexed_at AS indexed_at "
            "FROM search_documents AS d "
            "WHERE NOT EXISTS (SELECT 1 FROM search_fts_norm AS n WHERE n.page_id = d.page_id) "
            "   OR NOT EXISTS (SELECT 1 FROM search_embeddings AS e WHERE e.page_id = d.page_id)"
        ).fetchall()
        for row in rows:
            _write_derived(
                conn,
                row["page_id"],
                row["database_id"],
                row["title"],
                row["body"],
                row["meta_text"],
                row["indexed_at"] or _utc_now_iso(),
            )
            rebuilt += 1
    if rebuilt:
        logger.info("Search index: достроены стемы/эмбеддинги для %d документов", rebuilt)
    return rebuilt


# --- состояние синхронизации ---

def set_sync_state(
    database_id: str,
    *,
    watermark: str | None,
    document_count: int,
    db_path: str | Path | None = None,
) -> None:
    storage.ensure_db(db_path)
    with storage.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO search_sync_state (database_id, last_sync_at, watermark, document_count) "
            "VALUES (?, ?, ?, ?) "
            "ON CONFLICT(database_id) DO UPDATE SET "
            "last_sync_at = excluded.last_sync_at, watermark = excluded.watermark, "
            "document_count = excluded.document_count",
            (database_id, _utc_now_iso(), watermark, int(document_count)),
        )


def get_sync_state(
    database_id: str, *, db_path: str | Path | None = None
) -> SyncState | None:
    storage.ensure_db(db_path)
    with storage.connect(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM search_sync_state WHERE database_id = ?", (database_id,)
        ).fetchone()
    if row is None:
        return None
    return SyncState(
        database_id=row["database_id"],
        last_sync_at=row["last_sync_at"],
        watermark=row["watermark"],
        document_count=int(row["document_count"]),
    )


# --- поиск (BM25) ---

def _tokenize(query: str) -> list[str]:
    return _TOKEN_RE.findall(query or "")


def _build_fts_query(tokens: list[str]) -> str | None:
    if not tokens:
        return None
    # Каждый токен — фраза в кавычках; пробел между ними = AND.
    # Такой запрос безопасен для любых символов исходной строки.
    return " ".join('"' + token.replace('"', '""') + '"' for token in tokens)


def make_snippet(text: str, tokens: list[str], width: int = 180) -> str:
    text = " ".join((text or "").split())
    if not text:
        return ""
    lower = text.casefold()
    for token in tokens:
        pos = lower.find(token.casefold())
        if pos != -1:
            start = max(0, pos - width // 3)
            end = min(len(text), start + width)
            prefix = "…" if start > 0 else ""
            suffix = "…" if end < len(text) else ""
            return f"{prefix}{text[start:end]}{suffix}"
    return text[:width] + ("…" if len(text) > width else "")


def search(
    query: str,
    *,
    limit: int = 10,
    database_id: str | None = None,
    db_path: str | Path | None = None,
) -> list[SearchHit]:
    """Полнотекстовый поиск по точным формам (FTS5, BM25; лучшее совпадение — первым)."""
    tokens = _tokenize(query)
    fts_query = _build_fts_query(tokens)
    if not fts_query or limit <= 0:
        return []
    storage.ensure_db(db_path)
    sql = (
        "SELECT search_fts.page_id AS page_id, search_fts.database_id AS database_id, "
        "       d.title AS title, d.body AS body, d.url AS url, "
        "       d.last_edited_time AS last_edited_time, "
        "       bm25(search_fts, 0.0, 0.0, 5.0, 1.0, 2.0) AS rank "
        "FROM search_fts "
        "JOIN search_documents AS d ON d.page_id = search_fts.page_id "
        "WHERE search_fts MATCH ?"
    )
    params: list = [fts_query]
    if database_id:
        sql += " AND search_fts.database_id = ?"
        params.append(database_id)
    sql += " ORDER BY rank LIMIT ?"
    params.append(int(limit))
    with storage.connect(db_path) as conn:
        rows = conn.execute(sql, params).fetchall()
    hits: list[SearchHit] = []
    for row in rows:
        rank = row["rank"] if row["rank"] is not None else 0.0
        hits.append(
            SearchHit(
                page_id=row["page_id"],
                database_id=row["database_id"],
                title=row["title"],
                url=row["url"],
                last_edited_time=row["last_edited_time"],
                score=round(-float(rank), 6),
                snippet=make_snippet(row["body"] or "", tokens),
            )
        )
    return hits


def search_stemmed(
    stem_query: str,
    *,
    limit: int = 10,
    database_id: str | None = None,
    db_path: str | Path | None = None,
) -> list[SearchHit]:
    """Поиск по стемам (русская морфология): запрос — уже нормализованные стемы."""
    tokens = [token for token in (stem_query or "").split() if token]
    fts_query = _build_fts_query(tokens)
    if not fts_query or limit <= 0:
        return []
    storage.ensure_db(db_path)
    sql = (
        "SELECT search_fts_norm.page_id AS page_id, search_fts_norm.database_id AS database_id, "
        "       d.title AS title, d.body AS body, d.url AS url, "
        "       d.last_edited_time AS last_edited_time, "
        "       bm25(search_fts_norm, 0.0, 0.0, 1.0) AS rank "
        "FROM search_fts_norm "
        "JOIN search_documents AS d ON d.page_id = search_fts_norm.page_id "
        "WHERE search_fts_norm MATCH ?"
    )
    params: list = [fts_query]
    if database_id:
        sql += " AND search_fts_norm.database_id = ?"
        params.append(database_id)
    sql += " ORDER BY rank LIMIT ?"
    params.append(int(limit))
    with storage.connect(db_path) as conn:
        rows = conn.execute(sql, params).fetchall()
    hits: list[SearchHit] = []
    for row in rows:
        rank = row["rank"] if row["rank"] is not None else 0.0
        hits.append(
            SearchHit(
                page_id=row["page_id"],
                database_id=row["database_id"],
                title=row["title"],
                url=row["url"],
                last_edited_time=row["last_edited_time"],
                score=round(-float(rank), 6),
                snippet=make_snippet(row["body"] or "", tokens),
            )
        )
    return hits


def rank_by_embedding(
    query_vector: list[float],
    *,
    limit: int = 10,
    database_id: str | None = None,
    min_cosine: float = DEFAULT_MIN_COSINE,
    db_path: str | Path | None = None,
) -> list[tuple[str, float]]:
    """Ранжирует документы по косинусному сходству с вектором запроса."""
    if limit <= 0 or not query_vector:
        return []
    query_norm = math.sqrt(sum(value * value for value in query_vector))
    if query_norm == 0:
        return []
    storage.ensure_db(db_path)
    if database_id:
        sql = (
            "SELECT e.page_id AS page_id, e.vector AS vector, e.dim AS dim "
            "FROM search_embeddings AS e "
            "JOIN search_documents AS d ON d.page_id = e.page_id "
            "WHERE d.database_id = ?"
        )
        params: list = [database_id]
    else:
        sql = "SELECT page_id, vector, dim FROM search_embeddings"
        params = []
    with storage.connect(db_path) as conn:
        rows = conn.execute(sql, params).fetchall()
    scored: list[tuple[str, float]] = []
    query_dim = len(query_vector)
    for row in rows:
        if int(row["dim"]) != query_dim:
            continue
        vector = _blob_to_vector(row["vector"])
        if len(vector) != query_dim:
            continue
        vector_norm = math.sqrt(sum(value * value for value in vector))
        if vector_norm == 0:
            continue
        cosine = sum(a * b for a, b in zip(query_vector, vector)) / (query_norm * vector_norm)
        if cosine < min_cosine:
            continue
        scored.append((row["page_id"], round(cosine, 6)))
    scored.sort(key=lambda item: item[1], reverse=True)
    return scored[:limit]
