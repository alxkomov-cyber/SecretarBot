"""Схема «Знания» Version 2 (этап 3.1).

Знание — типизированная запись базы знаний:
- тезис в заголовке (title);
- тип (Статья / Заметка / Идея / Ссылка / Сводка);
- статус (Черновик / Актуально / Устарело / Архив);
- тело блоками (заголовки, абзацы, списки, цитаты, код);
- теги из словаря (core.vocabulary);
- проект;
- источник (исходные страницы — relation);
- двусторонние связи (таблица knowledge_relations: поиск в обе стороны).

Notion — витрина для глаз; SQLite — операционный слой
(knowledge_items, knowledge_relations, миграция v7).
"""
from __future__ import annotations

import json
import logging
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from core import storage
from core.vocabulary import DEFAULT_RELATION_TYPES, Vocabulary

logger = logging.getLogger(__name__)

# --- типы знания ---
KIND_ARTICLE = "Статья"
KIND_NOTE = "Заметка"
KIND_IDEA = "Идея"
KIND_LINK = "Ссылка"
KIND_SUMMARY = "Сводка"
KNOWLEDGE_KINDS = (KIND_ARTICLE, KIND_NOTE, KIND_IDEA, KIND_LINK, KIND_SUMMARY)
DEFAULT_KIND = KIND_ARTICLE

# --- статусы ---
STATUS_DRAFT = "Черновик"
STATUS_ACTUAL = "Актуально"
STATUS_OUTDATED = "Устарело"
STATUS_ARCHIVED = "Архив"
KNOWLEDGE_STATUSES = (STATUS_DRAFT, STATUS_ACTUAL, STATUS_OUTDATED, STATUS_ARCHIVED)
DEFAULT_STATUS = STATUS_ACTUAL

# --- типы связей (словарь — в core.vocabulary / vocabulary.json, этап 3.2) ---
RELATION_RELATED = "связано"
RELATION_DEVELOPS = "развивает"
RELATION_CLARIFIES = "уточняет"
RELATION_CONTRADICTS = "противоречит"
RELATION_DUPLICATES = "дублирует"
DEFAULT_RELATION_TYPE = RELATION_RELATED

# --- блоки тела ---
BLOCK_PARAGRAPH = "paragraph"
BLOCK_HEADING_1 = "heading_1"
BLOCK_HEADING_2 = "heading_2"
BLOCK_HEADING_3 = "heading_3"
BLOCK_BULLETED = "bulleted_list_item"
BLOCK_NUMBERED = "numbered_list_item"
BLOCK_QUOTE = "quote"
BLOCK_CODE = "code"
KNOWLEDGE_BLOCK_TYPES = frozenset({
    BLOCK_PARAGRAPH, BLOCK_HEADING_1, BLOCK_HEADING_2, BLOCK_HEADING_3,
    BLOCK_BULLETED, BLOCK_NUMBERED, BLOCK_QUOTE, BLOCK_CODE,
})
BLOCK_LABELS_RU = {
    BLOCK_PARAGRAPH: "Абзац",
    BLOCK_HEADING_1: "Заголовок 1",
    BLOCK_HEADING_2: "Заголовок 2",
    BLOCK_HEADING_3: "Заголовок 3",
    BLOCK_BULLETED: "Пункт списка",
    BLOCK_NUMBERED: "Нумерованный пункт",
    BLOCK_QUOTE: "Цитата",
    BLOCK_CODE: "Код",
}

KNOWLEDGE_TAG_LIMIT = 6
_TITLE_LIMIT = 300
_NUMBERED_RE = re.compile(r"^\d+[.)]\s+(.*)$")

_KIND_SYNONYMS = {
    "статья": KIND_ARTICLE, "article": KIND_ARTICLE,
    "заметка": KIND_NOTE, "note": KIND_NOTE,
    "идея": KIND_IDEA, "idea": KIND_IDEA,
    "ссылка": KIND_LINK, "link": KIND_LINK,
    "сводка": KIND_SUMMARY, "summary": KIND_SUMMARY,
}
_STATUS_SYNONYMS = {
    "черновик": STATUS_DRAFT, "draft": STATUS_DRAFT,
    "актуально": STATUS_ACTUAL, "актуальный": STATUS_ACTUAL, "actual": STATUS_ACTUAL,
    "устарело": STATUS_OUTDATED, "устаревший": STATUS_OUTDATED, "outdated": STATUS_OUTDATED,
    "архив": STATUS_ARCHIVED, "архивный": STATUS_ARCHIVED, "archived": STATUS_ARCHIVED,
}
_RELATION_SYNONYMS = {
    "связано": RELATION_RELATED, "связь": RELATION_RELATED, "related": RELATION_RELATED,
    "развивает": RELATION_DEVELOPS, "develops": RELATION_DEVELOPS,
    "уточняет": RELATION_CLARIFIES, "clarifies": RELATION_CLARIFIES,
    "противоречит": RELATION_CONTRADICTS, "contradicts": RELATION_CONTRADICTS,
    "дублирует": RELATION_DUPLICATES, "duplicates": RELATION_DUPLICATES,
}
_BLOCK_ALIASES = {
    "paragraph": BLOCK_PARAGRAPH, "text": BLOCK_PARAGRAPH, "абзац": BLOCK_PARAGRAPH,
    "heading_1": BLOCK_HEADING_1, "h1": BLOCK_HEADING_1,
    "heading_2": BLOCK_HEADING_2, "h2": BLOCK_HEADING_2,
    "heading_3": BLOCK_HEADING_3, "h3": BLOCK_HEADING_3,
    "bulleted_list_item": BLOCK_BULLETED, "bulleted": BLOCK_BULLETED,
    "bullet": BLOCK_BULLETED, "список": BLOCK_BULLETED,
    "numbered_list_item": BLOCK_NUMBERED, "numbered": BLOCK_NUMBERED,
    "нумерованный": BLOCK_NUMBERED,
    "quote": BLOCK_QUOTE, "цитата": BLOCK_QUOTE,
    "code": BLOCK_CODE, "код": BLOCK_CODE,
}
_NOTION_TO_BLOCK = {
    "paragraph": BLOCK_PARAGRAPH,
    "heading_1": BLOCK_HEADING_1,
    "heading_2": BLOCK_HEADING_2,
    "heading_3": BLOCK_HEADING_3,
    "bulleted_list_item": BLOCK_BULLETED,
    "numbered_list_item": BLOCK_NUMBERED,
    "quote": BLOCK_QUOTE,
    "code": BLOCK_CODE,
    "callout": BLOCK_PARAGRAPH,
    "toggle": BLOCK_PARAGRAPH,
    "to_do": BLOCK_BULLETED,
}


@dataclass(frozen=True)
class KnowledgeBlock:
    """Блок тела знания."""

    type: str
    text: str = ""

    def to_dict(self) -> dict[str, str]:
        return {"type": self.type, "text": self.text}


@dataclass(frozen=True)
class KnowledgeDraft:
    """Провалидированная заявка на знание (до записи в Notion)."""

    title: str
    kind: str
    status: str
    tags: tuple[str, ...]
    project: str | None
    sources: tuple[str, ...]
    blocks: tuple[KnowledgeBlock, ...]
    body: str


@dataclass(frozen=True)
class KnowledgeItem:
    """Знание в операционном слое SQLite."""

    page_id: str
    database_id: str
    title: str
    kind: str
    status: str
    tags: tuple[str, ...]
    project: str | None
    sources: tuple[str, ...]
    body: str
    blocks: tuple[KnowledgeBlock, ...]
    url: str | None
    last_edited_time: str
    indexed_at: str


@dataclass(frozen=True)
class KnowledgeRelation:
    """Типизированная связь между двумя знаниями (хранится один раз, читается в обе стороны)."""

    source_page_id: str
    target_page_id: str
    relation_type: str
    created_at: str


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# --- блоки: разбор, рендер, преобразования ---

def normalize_block_type(value: Any) -> str:
    text = str(value).strip().casefold() if value is not None else ""
    return _BLOCK_ALIASES.get(text, BLOCK_PARAGRAPH)


def parse_blocks(text: str | None) -> tuple[KnowledgeBlock, ...]:
    """Markdown-подобный текст -> блоки (заголовки, списки, цитаты, код, абзацы)."""
    if not isinstance(text, str) or not text.strip():
        return ()
    blocks: list[KnowledgeBlock] = []
    paragraph_lines: list[str] = []
    code_lines: list[str] = []
    in_code = False

    def flush_paragraph() -> None:
        if paragraph_lines:
            blocks.append(
                KnowledgeBlock(BLOCK_PARAGRAPH, "\n".join(paragraph_lines).strip())
            )
            paragraph_lines.clear()

    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    for raw_line in normalized.split("\n"):
        line = raw_line.rstrip()
        stripped = line.strip()
        if in_code:
            if stripped.startswith("```"):
                blocks.append(KnowledgeBlock(BLOCK_CODE, "\n".join(code_lines).strip("\n")))
                code_lines.clear()
                in_code = False
            else:
                code_lines.append(line)
            continue
        if stripped.startswith("```"):
            flush_paragraph()
            in_code = True
            continue
        if not stripped:
            flush_paragraph()
            continue
        if stripped.startswith("### "):
            flush_paragraph()
            blocks.append(KnowledgeBlock(BLOCK_HEADING_3, stripped[4:].strip()))
            continue
        if stripped.startswith("## "):
            flush_paragraph()
            blocks.append(KnowledgeBlock(BLOCK_HEADING_2, stripped[3:].strip()))
            continue
        if stripped.startswith("# "):
            flush_paragraph()
            blocks.append(KnowledgeBlock(BLOCK_HEADING_1, stripped[2:].strip()))
            continue
        if stripped.startswith(("- ", "* ", "• ")):
            flush_paragraph()
            blocks.append(KnowledgeBlock(BLOCK_BULLETED, stripped[2:].strip()))
            continue
        numbered = _NUMBERED_RE.match(stripped)
        if numbered:
            flush_paragraph()
            blocks.append(KnowledgeBlock(BLOCK_NUMBERED, numbered.group(1).strip()))
            continue
        if stripped.startswith("> "):
            flush_paragraph()
            blocks.append(KnowledgeBlock(BLOCK_QUOTE, stripped[2:].strip()))
            continue
        paragraph_lines.append(line.strip())
    if in_code and code_lines:
        blocks.append(KnowledgeBlock(BLOCK_CODE, "\n".join(code_lines).strip("\n")))
    flush_paragraph()
    return tuple(block for block in blocks if block.text.strip() or block.type == BLOCK_CODE)


def blocks_to_text(blocks) -> str:
    """Блоки -> текст (для поискового индекса и ответов)."""
    lines: list[str] = []
    numbered_index = 0
    for block in blocks or ():
        btype = block.type
        text = block.text or ""
        if btype == BLOCK_NUMBERED:
            numbered_index += 1
            lines.append(f"{numbered_index}. {text}")
            continue
        numbered_index = 0
        if btype == BLOCK_HEADING_1:
            lines.append(f"# {text}")
        elif btype == BLOCK_HEADING_2:
            lines.append(f"## {text}")
        elif btype == BLOCK_HEADING_3:
            lines.append(f"### {text}")
        elif btype == BLOCK_BULLETED:
            lines.append(f"- {text}")
        elif btype == BLOCK_QUOTE:
            lines.append(f"> {text}")
        elif btype == BLOCK_CODE:
            lines.append(f"```\n{text}\n```")
        else:
            lines.append(text)
    return "\n".join(lines)


def blocks_from_dicts(items) -> tuple[KnowledgeBlock, ...]:
    """Список словарей {type, text} (или KnowledgeBlock) -> кортеж блоков."""
    if not isinstance(items, (list, tuple)):
        return ()
    result: list[KnowledgeBlock] = []
    for raw in items:
        if isinstance(raw, KnowledgeBlock):
            result.append(raw)
            continue
        if not isinstance(raw, dict):
            continue
        btype = normalize_block_type(raw.get("type"))
        text = raw.get("text")
        text = str(text).strip("\n") if text is not None else ""
        if not text.strip() and btype != BLOCK_PARAGRAPH:
            continue
        result.append(KnowledgeBlock(btype, text))
    return tuple(result)


def blocks_to_dicts(blocks) -> list[dict[str, str]]:
    return [block.to_dict() for block in (blocks or ())]


def blocks_from_notion(raw_blocks) -> tuple[KnowledgeBlock, ...]:
    """Блоки Notion API -> блоки знания (callout/toggle -> абзац, to_do -> пункт списка)."""
    if not isinstance(raw_blocks, (list, tuple)):
        return ()
    result: list[KnowledgeBlock] = []
    for raw in raw_blocks:
        if not isinstance(raw, dict):
            continue
        btype = raw.get("type")
        if not isinstance(btype, str) or btype not in _NOTION_TO_BLOCK:
            continue
        payload = raw.get(btype)
        text = ""
        if isinstance(payload, dict):
            text = "".join(
                t.get("plain_text", "") for t in payload.get("rich_text") or []
            ).strip()
        if not text:
            continue
        result.append(KnowledgeBlock(_NOTION_TO_BLOCK[btype], text))
    return tuple(result)


# --- валидация ---

def _clean_str(value, limit: int = 200) -> str:
    if value is None:
        return ""
    return str(value).strip()[:limit]


def normalize_kind(value: Any) -> str:
    text = str(value).strip().casefold() if value is not None else ""
    return _KIND_SYNONYMS.get(text, DEFAULT_KIND)


def normalize_status(value: Any) -> str:
    text = str(value).strip().casefold() if value is not None else ""
    return _STATUS_SYNONYMS.get(text, DEFAULT_STATUS)


def resolve_relation_type(value: Any, vocabulary: Vocabulary | None = None) -> str | None:
    text = str(value).strip().casefold() if value is not None else ""
    if not text:
        return None
    canonical = _RELATION_SYNONYMS.get(text)
    if vocabulary is not None and vocabulary.relation_types:
        allowed = {item.casefold(): item for item in vocabulary.relation_types}
        if canonical is not None:
            return allowed.get(canonical.casefold())
        return allowed.get(text)
    return canonical


def normalize_relation_type(value: Any, vocabulary: Vocabulary | None = None) -> str:
    return resolve_relation_type(value, vocabulary) or DEFAULT_RELATION_TYPE


def _clean_sources(value, limit: int = 20) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)):
        return ()
    result: list[str] = []
    for raw in value:
        text = str(raw).strip()
        if text and text not in result:
            result.append(text)
        if len(result) >= limit:
            break
    return tuple(result)


def _clean_tags(value, limit: int = KNOWLEDGE_TAG_LIMIT) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)):
        return ()
    result: list[str] = []
    for raw in value:
        tag = str(raw).strip().casefold()
        if tag and tag not in result:
            result.append(tag)
        if len(result) >= limit:
            break
    return tuple(result)


def validate_knowledge(raw: Any, vocabulary: Vocabulary | None = None) -> KnowledgeDraft | None:
    """Валидирует предложение LLM/код по схеме «Знания». None — если это не объект."""
    if not isinstance(raw, dict):
        return None
    blocks = blocks_from_dicts(raw.get("blocks"))
    if not blocks:
        content = None
        for key in ("content", "body", "details", "text"):
            if isinstance(raw.get(key), str) and raw[key].strip():
                content = raw[key]
                break
        blocks = parse_blocks(content) if content else ()
    body = blocks_to_text(blocks)
    title = _clean_str(raw.get("title") or raw.get("thesis") or raw.get("summary"), limit=_TITLE_LIMIT)
    if not title:
        title = "Без названия"
    tags_raw = raw.get("tags")
    if vocabulary is not None:
        tags = vocabulary.filter_tags(tags_raw, limit=KNOWLEDGE_TAG_LIMIT)
    else:
        tags = _clean_tags(tags_raw)
    project = _clean_str(raw.get("project"), limit=100) or None
    sources_raw = raw.get("sources") if raw.get("sources") is not None else raw.get("source_ids")
    return KnowledgeDraft(
        title=title,
        kind=normalize_kind(raw.get("type") if raw.get("type") is not None else raw.get("kind")),
        status=normalize_status(raw.get("status")),
        tags=tags,
        project=project,
        sources=_clean_sources(sources_raw),
        blocks=blocks,
        body=body,
    )


# --- разбор страниц Notion ---

def _prop_select(props: dict, name: str) -> str | None:
    prop = props.get(name)
    if not isinstance(prop, dict):
        return None
    ptype = prop.get("type")
    if ptype in ("select", "status"):
        option = prop.get(ptype)
        if isinstance(option, dict):
            value = option.get("name")
            if isinstance(value, str) and value.strip():
                return value.strip()
    if ptype == "rich_text":
        text = "".join(t.get("plain_text", "") for t in prop.get("rich_text") or []).strip()
        return text or None
    return None


def _prop_title(props: dict) -> str:
    for prop in props.values():
        if isinstance(prop, dict) and prop.get("type") == "title":
            text = "".join(t.get("plain_text", "") for t in prop.get("title") or []).strip()
            if text:
                return text
    return "Без названия"


def _prop_multi_select(props: dict, name: str) -> tuple[str, ...]:
    prop = props.get(name)
    if not isinstance(prop, dict) or prop.get("type") != "multi_select":
        return ()
    result: list[str] = []
    for option in prop.get("multi_select") or []:
        if isinstance(option, dict) and option.get("name"):
            value = str(option["name"]).strip().casefold()
            if value and value not in result:
                result.append(value)
    return tuple(result)


def _prop_relation_ids(props: dict, name: str) -> tuple[str, ...]:
    prop = props.get(name)
    if not isinstance(prop, dict) or prop.get("type") != "relation":
        return ()
    result: list[str] = []
    for entry in prop.get("relation") or []:
        if isinstance(entry, dict) and entry.get("id"):
            value = str(entry["id"])
            if value not in result:
                result.append(value)
    return tuple(result)


def parse_notion_page(page: dict) -> dict[str, Any] | None:
    """Достаёт поля знания из страницы Notion. None — архивная или без id."""
    page_id = page.get("id")
    if not page_id or page.get("archived") or page.get("in_trash"):
        return None
    props = page.get("properties") or {}
    kinds = [_prop_select(props, "Тип")]
    statuses = [_prop_select(props, "Статус")]
    return {
        "page_id": page_id,
        "title": _prop_title(props),
        "kind": normalize_kind(kinds[0]),
        "status": normalize_status(statuses[0]),
        "tags": _prop_multi_select(props, "Теги"),
        "project": _prop_select(props, "Проект") or None,
        "sources": _prop_relation_ids(props, "Источник") or _prop_relation_ids(props, "Источники"),
        "relations": _prop_relation_ids(props, "Связи"),
        "url": page.get("url"),
        "last_edited_time": page.get("last_edited_time") or "",
    }


# --- хранилище (SQLite) ---

def _load_json_list(raw: Any) -> list:
    try:
        data = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return []
    return data if isinstance(data, list) else []


def _row_to_item(row: sqlite3.Row) -> KnowledgeItem:
    tags = tuple(str(tag) for tag in _load_json_list(row["tags_json"]))
    sources = tuple(str(source) for source in _load_json_list(row["sources_json"]))
    blocks = blocks_from_dicts(_load_json_list(row["blocks_json"]))
    return KnowledgeItem(
        page_id=row["page_id"],
        database_id=row["database_id"],
        title=row["title"],
        kind=row["kind"],
        status=row["status"],
        tags=tags,
        project=row["project"],
        sources=sources,
        body=row["body"],
        blocks=blocks,
        url=row["url"],
        last_edited_time=row["last_edited_time"],
        indexed_at=row["indexed_at"],
    )


def _row_to_relation(row: sqlite3.Row) -> KnowledgeRelation:
    return KnowledgeRelation(
        source_page_id=row["source_page_id"],
        target_page_id=row["target_page_id"],
        relation_type=row["relation_type"],
        created_at=row["created_at"],
    )


def _insert_relation_row(
    conn: sqlite3.Connection,
    source: str,
    target: str,
    relation_type: str,
    created_at: str,
) -> bool:
    """Вставляет связь, если такой же связи нет в обе стороны (идемпотентно)."""
    if not source or not target or source == target:
        return False
    existing = conn.execute(
        "SELECT 1 FROM knowledge_relations WHERE relation_type = ? AND ("
        "(source_page_id = ? AND target_page_id = ?) OR "
        "(source_page_id = ? AND target_page_id = ?)) LIMIT 1",
        (relation_type, source, target, target, source),
    ).fetchone()
    if existing is not None:
        return False
    cursor = conn.execute(
        "INSERT OR IGNORE INTO knowledge_relations "
        "(source_page_id, target_page_id, relation_type, created_at) VALUES (?, ?, ?, ?)",
        (source, target, relation_type, created_at),
    )
    return cursor.rowcount > 0


def refresh_from_pages(
    pages: list[dict], database_id: str, *, db_path: str | Path | None = None
) -> int:
    """Обновляет knowledge_items по страницам Notion (upsert + удаление исчезнувших).

    Тело (body/blocks) не затирается при обновлении свойств — его обновляет update_body.
    Связи из Notion («Связи») добавляются как «связано», не удаляя типизированные связи.
    """
    parsed: list[dict[str, Any]] = []
    seen: set[str] = set()
    for page in pages:
        meta = parse_notion_page(page)
        if meta is None:
            continue
        seen.add(meta["page_id"])
        parsed.append(meta)

    storage.ensure_db(db_path)
    indexed_at = _utc_now_iso()
    with storage.connect(db_path) as conn:
        for meta in parsed:
            conn.execute(
                "INSERT INTO knowledge_items "
                "(page_id, database_id, title, kind, status, tags_json, project, sources_json, "
                " body, blocks_json, url, last_edited_time, indexed_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, '', '[]', ?, ?, ?) "
                "ON CONFLICT(page_id) DO UPDATE SET database_id = excluded.database_id, "
                "title = excluded.title, kind = excluded.kind, status = excluded.status, "
                "tags_json = excluded.tags_json, project = excluded.project, "
                "sources_json = excluded.sources_json, url = excluded.url, "
                "last_edited_time = excluded.last_edited_time, indexed_at = excluded.indexed_at",
                (
                    meta["page_id"],
                    database_id,
                    meta["title"],
                    meta["kind"],
                    meta["status"],
                    json.dumps(list(meta["tags"]), ensure_ascii=False),
                    meta["project"],
                    json.dumps(list(meta["sources"]), ensure_ascii=False),
                    meta["url"],
                    meta["last_edited_time"],
                    indexed_at,
                ),
            )
            for target_id in meta["relations"]:
                _insert_relation_row(
                    conn, meta["page_id"], str(target_id), DEFAULT_RELATION_TYPE, indexed_at
                )
        rows = conn.execute(
            "SELECT page_id FROM knowledge_items WHERE database_id = ?", (database_id,)
        ).fetchall()
        for row in rows:
            if row["page_id"] not in seen:
                conn.execute("DELETE FROM knowledge_items WHERE page_id = ?", (row["page_id"],))
    return len(parsed)


def update_body(
    page_id: str,
    body: str,
    *,
    blocks=None,
    db_path: str | Path | None = None,
) -> bool:
    """Обновляет тело знания (текст и блоки). False — если такого знания в индексе нет."""
    if blocks is not None:
        block_objs = blocks_from_dicts(blocks)
    else:
        block_objs = parse_blocks(body)
    body_text = body if isinstance(body, str) else blocks_to_text(block_objs)
    storage.ensure_db(db_path)
    with storage.connect(db_path) as conn:
        cursor = conn.execute(
            "UPDATE knowledge_items SET body = ?, blocks_json = ?, indexed_at = ? "
            "WHERE page_id = ?",
            (
                body_text or "",
                json.dumps(blocks_to_dicts(block_objs), ensure_ascii=False),
                _utc_now_iso(),
                page_id,
            ),
        )
        return cursor.rowcount > 0


_UNSET = object()


def upsert_item(
    page_id: str,
    database_id: str,
    *,
    title: str,
    kind: str = DEFAULT_KIND,
    status: str = DEFAULT_STATUS,
    tags=(),
    project: str | None = None,
    sources=(),
    blocks=(),
    body: str | None = None,
    url: str | None = None,
    last_edited_time: str = "",
    db_path: str | Path | None = None,
) -> KnowledgeItem:
    """Создаёт или полностью обновляет знание в операционном слое (после записи в Notion)."""
    block_objs = blocks_from_dicts(blocks)
    body_text = body if body is not None else blocks_to_text(block_objs)
    canonical_kind = normalize_kind(kind)
    canonical_status = normalize_status(status)
    clean_tags = _clean_tags(tags)
    clean_sources = _clean_sources(sources)
    clean_project = _clean_str(project, limit=100) or None
    indexed_at = _utc_now_iso()
    storage.ensure_db(db_path)
    with storage.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO knowledge_items "
            "(page_id, database_id, title, kind, status, tags_json, project, sources_json, "
            " body, blocks_json, url, last_edited_time, indexed_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(page_id) DO UPDATE SET database_id = excluded.database_id, "
            "title = excluded.title, kind = excluded.kind, status = excluded.status, "
            "tags_json = excluded.tags_json, project = excluded.project, "
            "sources_json = excluded.sources_json, body = excluded.body, "
            "blocks_json = excluded.blocks_json, url = excluded.url, "
            "last_edited_time = excluded.last_edited_time, indexed_at = excluded.indexed_at",
            (
                page_id,
                database_id,
                _clean_str(title, limit=_TITLE_LIMIT) or "Без названия",
                canonical_kind,
                canonical_status,
                json.dumps(list(clean_tags), ensure_ascii=False),
                clean_project,
                json.dumps(list(clean_sources), ensure_ascii=False),
                body_text or "",
                json.dumps(blocks_to_dicts(block_objs), ensure_ascii=False),
                url,
                last_edited_time or "",
                indexed_at,
            ),
        )
    logger.info("Knowledge: сохранено знание %s («%s»)", page_id, title)
    item = get_item(page_id, db_path=db_path)
    if item is None:  # pragma: no cover — только что записали
        raise RuntimeError("Knowledge: не удалось прочитать только что сохранённое знание")
    return item


def update_item(
    page_id: str,
    *,
    title: str | None = None,
    kind: str | None = None,
    status: str | None = None,
    tags=None,
    project=_UNSET,
    sources=None,
    blocks=None,
    body: str | None = None,
    db_path: str | Path | None = None,
) -> KnowledgeItem | None:
    """Частично обновляет знание (None — если знания нет)."""
    existing = get_item(page_id, db_path=db_path)
    if existing is None:
        return None
    new_title = existing.title if title is None else (_clean_str(title, limit=_TITLE_LIMIT) or "Без названия")
    new_kind = existing.kind if kind is None else normalize_kind(kind)
    new_status = existing.status if status is None else normalize_status(status)
    new_tags = existing.tags if tags is None else _clean_tags(tags)
    new_project = existing.project if project is _UNSET else (_clean_str(project, limit=100) or None)
    new_sources = existing.sources if sources is None else _clean_sources(sources)
    if blocks is not None:
        new_blocks = blocks_from_dicts(blocks)
        new_body = body if body is not None else blocks_to_text(new_blocks)
    else:
        new_blocks = existing.blocks
        new_body = existing.body if body is None else body
    storage.ensure_db(db_path)
    with storage.connect(db_path) as conn:
        conn.execute(
            "UPDATE knowledge_items SET title = ?, kind = ?, status = ?, tags_json = ?, "
            "project = ?, sources_json = ?, body = ?, blocks_json = ?, indexed_at = ? "
            "WHERE page_id = ?",
            (
                new_title,
                new_kind,
                new_status,
                json.dumps(list(new_tags), ensure_ascii=False),
                new_project,
                json.dumps(list(new_sources), ensure_ascii=False),
                new_body or "",
                json.dumps(blocks_to_dicts(new_blocks), ensure_ascii=False),
                _utc_now_iso(),
                page_id,
            ),
        )
    return get_item(page_id, db_path=db_path)


def get_item(page_id: str, *, db_path: str | Path | None = None) -> KnowledgeItem | None:
    storage.ensure_db(db_path)
    with storage.connect(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM knowledge_items WHERE page_id = ?", (page_id,)
        ).fetchone()
    return _row_to_item(row) if row else None


def _matches_item(
    item: KnowledgeItem,
    kind: str | None,
    status: str | None,
    project: str | None,
    database_id: str | None,
) -> bool:
    """Фильтр на Python: case-insensitive для кириллицы (NOCASE в SQLite её не знает)."""
    if kind is not None and str(kind).strip():
        if item.kind.casefold() != str(kind).strip().casefold():
            return False
    if status is not None and str(status).strip():
        if item.status.casefold() != str(status).strip().casefold():
            return False
    if project is not None and str(project).strip():
        if (item.project or "").casefold() != str(project).strip().casefold():
            return False
    if database_id is not None and str(database_id).strip():
        if item.database_id != str(database_id).strip():
            return False
    return True


def list_items(
    *,
    kind: str | None = None,
    status: str | None = None,
    project: str | None = None,
    database_id: str | None = None,
    limit: int = 100,
    db_path: str | Path | None = None,
) -> list[KnowledgeItem]:
    """Последние записи знаний с фильтрами (сначала новые)."""
    if limit <= 0:
        return []
    storage.ensure_db(db_path)
    with storage.connect(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM knowledge_items ORDER BY indexed_at DESC, rowid DESC"
        ).fetchall()
    result: list[KnowledgeItem] = []
    for row in rows:
        item = _row_to_item(row)
        if not _matches_item(item, kind, status, project, database_id):
            continue
        result.append(item)
        if len(result) >= limit:
            break
    return result


def count_items(
    *,
    kind: str | None = None,
    status: str | None = None,
    project: str | None = None,
    database_id: str | None = None,
    db_path: str | Path | None = None,
) -> int:
    return len(
        list_items(
            kind=kind,
            status=status,
            project=project,
            database_id=database_id,
            limit=10**9,
            db_path=db_path,
        )
    )


def set_status(page_id: str, status: str, *, db_path: str | Path | None = None) -> bool:
    """Меняет статус знания; неизвестный статус -> ValueError."""
    canonical = _STATUS_SYNONYMS.get(str(status or "").strip().casefold())
    if canonical is None:
        raise ValueError(f"Knowledge: неизвестный статус {status!r}")
    storage.ensure_db(db_path)
    with storage.connect(db_path) as conn:
        cursor = conn.execute(
            "UPDATE knowledge_items SET status = ?, indexed_at = ? WHERE page_id = ?",
            (canonical, _utc_now_iso(), page_id),
        )
        return cursor.rowcount > 0


# --- двусторонние связи ---

def add_relation(
    source_page_id: str,
    target_page_id: str,
    relation_type: str = DEFAULT_RELATION_TYPE,
    *,
    vocabulary: Vocabulary | None = None,
    db_path: str | Path | None = None,
) -> bool:
    """Добавляет типизированную связь (идемпотентно; в обе стороны читается одинаково)."""
    source = str(source_page_id or "").strip()
    target = str(target_page_id or "").strip()
    if not source or not target:
        raise ValueError("Knowledge: пустой id связи")
    if source == target:
        raise ValueError("Knowledge: связь знания с самим собой недопустима")
    canonical = resolve_relation_type(relation_type, vocabulary)
    if canonical is None:
        raise ValueError(f"Knowledge: неизвестный тип связи {relation_type!r}")
    storage.ensure_db(db_path)
    with storage.connect(db_path) as conn:
        created = _insert_relation_row(conn, source, target, canonical, _utc_now_iso())
    if created:
        logger.info("Knowledge: связь %s —%s→ %s", source, canonical, target)
    return created


def remove_relation(
    source_page_id: str,
    target_page_id: str,
    relation_type: str | None = None,
    *,
    db_path: str | Path | None = None,
) -> int:
    """Удаляет связь между парой (в любую сторону). Возвращает число удалённых."""
    source = str(source_page_id or "").strip()
    target = str(target_page_id or "").strip()
    if not source or not target:
        return 0
    storage.ensure_db(db_path)
    with storage.connect(db_path) as conn:
        if relation_type is None:
            cursor = conn.execute(
                "DELETE FROM knowledge_relations WHERE "
                "(source_page_id = ? AND target_page_id = ?) OR "
                "(source_page_id = ? AND target_page_id = ?)",
                (source, target, target, source),
            )
        else:
            canonical = resolve_relation_type(relation_type) or str(relation_type).strip().casefold()
            cursor = conn.execute(
                "DELETE FROM knowledge_relations WHERE relation_type = ? AND ("
                "(source_page_id = ? AND target_page_id = ?) OR "
                "(source_page_id = ? AND target_page_id = ?))",
                (canonical, source, target, target, source),
            )
        return cursor.rowcount


def list_relations(
    page_id: str | None = None,
    *,
    relation_type: str | None = None,
    db_path: str | Path | None = None,
) -> list[KnowledgeRelation]:
    """Связи знания в обе стороны (исходящие и входящие)."""
    storage.ensure_db(db_path)
    clauses: list[str] = []
    params: list = []
    if page_id is not None and str(page_id).strip():
        value = str(page_id).strip()
        clauses.append("(source_page_id = ? OR target_page_id = ?)")
        params.extend([value, value])
    if relation_type is not None and str(relation_type).strip():
        canonical = resolve_relation_type(relation_type) or str(relation_type).strip().casefold()
        clauses.append("relation_type = ?")
        params.append(canonical)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    sql = (
        f"SELECT * FROM knowledge_relations {where} "
        "ORDER BY created_at, source_page_id, target_page_id"
    )
    with storage.connect(db_path) as conn:
        rows = conn.execute(sql, params).fetchall()
    return [_row_to_relation(row) for row in rows]


def related_ids(page_id: str, *, db_path: str | Path | None = None) -> tuple[str, ...]:
    """Id знаний, связанных с данным (в обе стороны, без повторов)."""
    value = str(page_id or "").strip()
    if not value:
        return ()
    others: list[str] = []
    for relation in list_relations(value, db_path=db_path):
        other = (
            relation.target_page_id
            if relation.source_page_id == value
            else relation.source_page_id
        )
        if other != value and other not in others:
            others.append(other)
    return tuple(others)
