"""Triage-контракт Version 2: типизация, валидация и уточнение записей из Inbox.

LLM предлагает структуру записи, код её валидирует:
- kind: task | note | idea | link | event;
- title, details, date (YYYY-MM-DD), category, tags (из словаря), project, links, confidence.
Низкая уверенность -> запись уходит в pending_triage, бот задаёт вопрос кнопками.
"""
from __future__ import annotations

import json
import logging
import re
import uuid
from dataclasses import asdict, dataclass
from datetime import date as date_cls, datetime, timezone
from pathlib import Path
from typing import Any

import config
from core import recurrences, storage
from core.vocabulary import Vocabulary

logger = logging.getLogger(__name__)

KIND_TASK = "task"
KIND_NOTE = "note"
KIND_IDEA = "idea"
KIND_LINK = "link"
KIND_EVENT = "event"
ALL_KINDS = (KIND_TASK, KIND_NOTE, KIND_IDEA, KIND_LINK, KIND_EVENT)
KIND_LABELS_RU = {
    KIND_TASK: "Задача",
    KIND_NOTE: "Заметка",
    KIND_IDEA: "Идея",
    KIND_LINK: "Ссылка",
    KIND_EVENT: "Событие",
}
_KIND_SYNONYMS = {
    "task": KIND_TASK, "задача": KIND_TASK, "дело": KIND_TASK, "todo": KIND_TASK,
    "note": KIND_NOTE, "заметка": KIND_NOTE, "запись": KIND_NOTE,
    "idea": KIND_IDEA, "идея": KIND_IDEA, "мысль": KIND_IDEA,
    "link": KIND_LINK, "ссылка": KIND_LINK, "url": KIND_LINK,
    "event": KIND_EVENT, "событие": KIND_EVENT, "встреча": KIND_EVENT,
}

STATUS_OPEN = "open"
STATUS_RESOLVED = "resolved"
STATUS_CANCELLED = "cancelled"
ALL_STATUSES = frozenset({STATUS_OPEN, STATUS_RESOLVED, STATUS_CANCELLED})

_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


@dataclass(frozen=True)
class TriageItem:
    """Провалидированная запись triage."""

    kind: str
    title: str
    details: str
    date: str | None
    category: str
    tags: tuple[str, ...]
    project: str | None
    links: tuple[str, ...]
    confidence: float
    isolated: bool = False
    remind_at: str | None = None
    recurrence: str | None = None


@dataclass(frozen=True)
class PendingTriage:
    """Вопрос на уточнение типа записи (ожидает нажатия кнопки)."""

    id: str
    created_at: str
    inbox_id: str | None
    item: dict[str, Any]
    raw_text: str
    status: str = STATUS_OPEN
    resolved_at: str | None = None
    resolved_kind: str | None = None


# --- валидация ---

def _clean_str(value, limit: int = 200) -> str:
    if value is None:
        return ""
    return str(value).strip()[:limit]


def _valid_date(value) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not _ISO_DATE_RE.match(value):
        return None
    try:
        date_cls.fromisoformat(value)
    except ValueError:
        return None
    return value


def _parse_confidence(value, default: float = 0.5) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    if number != number:  # NaN
        return default
    return max(0.0, min(1.0, number))


def _normalize_kind(value) -> str | None:
    if not isinstance(value, str):
        return None
    return _KIND_SYNONYMS.get(value.strip().casefold())


def _clean_links(value, limit: int = 5) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)):
        return ()
    result: list[str] = []
    for entry in value:
        text = str(entry).strip()[:200]
        if text and text not in result:
            result.append(text)
        if len(result) >= limit:
            break
    return tuple(result)


def _clean_project(value) -> str | None:
    text = _clean_str(value, limit=100)
    return text or None


_REMIND_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _valid_remind_at(value) -> str | None:
    """Локальное дата-время напоминания «YYYY-MM-DDTHH:MM» (или None)."""
    if not isinstance(value, str):
        return None
    text = value.strip().replace(" ", "T")
    if not text:
        return None
    if _REMIND_DATE_ONLY_RE.match(text):
        text = text + "T09:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.strftime("%Y-%m-%dT%H:%M")
    return parsed.isoformat(timespec="minutes")


def _valid_recurrence(value) -> str | None:
    """Правило повтора из словаря recurrences (или None)."""
    return recurrences.normalize_rule(value)


def validate_item(raw: Any, raw_text: str, vocabulary: Vocabulary) -> TriageItem | None:
    """Валидирует одно предложение LLM по схеме triage. None — если это не объект."""
    if not isinstance(raw, dict):
        return None

    details = _clean_str(raw.get("details"), limit=20000)
    if len(details) < 5:
        details = raw_text
    title = _clean_str(raw.get("title") or raw.get("summary"), limit=200)
    if not title:
        title = details[:60].strip() or "Без названия"

    confidence = _parse_confidence(raw.get("confidence"), default=0.5)
    raw_kind = raw.get("kind") if raw.get("kind") is not None else raw.get("type")
    kind = _normalize_kind(raw_kind)
    if kind is None:
        # Тип не распознан: считаем задачей, но уверенность принудительно низкая —
        # бот переспросит кнопками.
        kind = KIND_TASK
        confidence = min(confidence, 0.3)

    return TriageItem(
        kind=kind,
        title=title,
        details=details,
        date=_valid_date(raw.get("date")),
        category=vocabulary.match_category(raw.get("category")),
        tags=vocabulary.filter_tags(raw.get("tags")),
        project=_clean_project(raw.get("project")),
        links=_clean_links(raw.get("links")),
        confidence=confidence,
        isolated=bool(raw.get("isolated", False)),
        remind_at=_valid_remind_at(raw.get("remind_at")),
        recurrence=_valid_recurrence(raw.get("recurrence")),
    )


def validate_items(raw_items: Any, raw_text: str, vocabulary: Vocabulary) -> list[TriageItem]:
    """Валидирует список предложений LLM; неподходящие элементы отбрасываются."""
    if not isinstance(raw_items, list):
        return []
    result: list[TriageItem] = []
    for raw in raw_items:
        item = validate_item(raw, raw_text, vocabulary)
        if item is not None:
            result.append(item)
    return result


def needs_clarification(item: TriageItem, threshold: float | None = None) -> bool:
    """Низкая уверенность -> нужно переспросить тип кнопками."""
    if threshold is None:
        threshold = config.TRIAGE_CONFIDENCE_THRESHOLD
    return item.confidence < threshold


# --- pending_triage (уточнения) ---

def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def item_to_dict(item: TriageItem) -> dict[str, Any]:
    data = asdict(item)
    data["tags"] = list(item.tags)
    data["links"] = list(item.links)
    return data


def _row_to_pending(row) -> PendingTriage:
    payload = json.loads(row["payload"])
    return PendingTriage(
        id=row["id"],
        created_at=row["created_at"],
        inbox_id=row["inbox_id"],
        item=payload.get("item") or {},
        raw_text=payload.get("raw_text") or "",
        status=row["status"],
        resolved_at=row["resolved_at"],
        resolved_kind=row["resolved_kind"],
    )


def create_pending(
    item: TriageItem,
    raw_text: str,
    *,
    inbox_id: str | None = None,
    db_path: str | Path | None = None,
) -> PendingTriage:
    pending_id = uuid.uuid4().hex
    created_at = _utc_now_iso()
    payload = {"item": item_to_dict(item), "raw_text": raw_text}
    storage.ensure_db(db_path)
    with storage.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO pending_triage (id, created_at, inbox_id, payload, status) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                pending_id,
                created_at,
                inbox_id,
                json.dumps(payload, ensure_ascii=False),
                STATUS_OPEN,
            ),
        )
    logger.info("Triage: создан вопрос на уточнение %s", pending_id)
    return PendingTriage(
        id=pending_id,
        created_at=created_at,
        inbox_id=inbox_id,
        item=payload["item"],
        raw_text=raw_text,
        status=STATUS_OPEN,
    )


def get_pending(pending_id: str, *, db_path: str | Path | None = None) -> PendingTriage | None:
    storage.ensure_db(db_path)
    with storage.connect(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM pending_triage WHERE id = ?", (pending_id,)
        ).fetchone()
    return _row_to_pending(row) if row else None


def resolve_pending(pending_id: str, kind: str, *, db_path: str | Path | None = None) -> bool:
    if kind not in ALL_KINDS:
        raise ValueError(f"Triage: неизвестный тип {kind!r}")
    storage.ensure_db(db_path)
    with storage.connect(db_path) as conn:
        cursor = conn.execute(
            "UPDATE pending_triage SET status = ?, resolved_at = ?, resolved_kind = ? "
            "WHERE id = ? AND status = ?",
            (STATUS_RESOLVED, _utc_now_iso(), kind, pending_id, STATUS_OPEN),
        )
        return cursor.rowcount > 0


def apply_kind(
    item_payload: dict[str, Any], kind: str, raw_text: str, vocabulary: Vocabulary
) -> TriageItem:
    """Применяет выбранный пользователем тип к сохранённой заявке."""
    if kind not in ALL_KINDS:
        raise ValueError(f"Triage: неизвестный тип {kind!r}")
    raw = dict(item_payload)
    raw["kind"] = kind
    raw["confidence"] = 1.0
    item = validate_item(raw, raw_text, vocabulary)
    if item is None:  # pragma: no cover — payload всегда dict
        raise ValueError("Triage: некорректная сохранённая заявка")
    return item
