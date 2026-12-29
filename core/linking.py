"""Связывание знаний Version 2 (этап 3.4).

Кандидаты связей для знания (по убыванию score):
- эмбеддинги: косинус текста (тезис + тело + теги + проект);
- сущности: имена собственные (слова с заглавной буквы) и проект;
- общие теги словаря и общие источники;
- пересечение стемов тезиса.

LLM подтверждает кандидатов и выбирает тип связи из словаря типов связей
(core.vocabulary.relation_types). Подтверждённые связи пишутся в SQLite
(knowledge.add_relation) и зеркалятся в Notion (notion.set_page_relations).
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from core import embeddings, knowledge, textnorm
from core.knowledge import KnowledgeItem
from core.vocabulary import DEFAULT_RELATION_TYPES, Vocabulary
from services import llm, notion

logger = logging.getLogger(__name__)

CANDIDATE_LIMIT = 8
MIN_CANDIDATE_SCORE = 0.12
CONFIRM_MIN_CONFIDENCE = 0.5
DEFAULT_LLM_CONFIDENCE = 0.75

WEIGHT_VECTOR = 0.50
WEIGHT_TITLE = 0.15
WEIGHT_TAGS = 0.15
WEIGHT_ENTITIES = 0.10
WEIGHT_SOURCES = 0.10

_ENTITY_RE = re.compile(r"\b[А-ЯЁA-Z][а-яёa-z0-9-]{2,}\b")
_STOP_ENTITIES = (
    "это", "этот", "эта", "эти", "если", "когда", "такой", "такие", "также", "тоже",
    "после", "перед", "через", "среди", "около", "вокруг", "между", "который", "которые",
    "нужно", "можно", "важно", "например", "итого", "итак", "только", "будет", "были",
    "быть", "надо", "затем", "зачем", "для", "что", "как", "где", "или", "при", "под",
    "над", "без", "про", "его", "она", "они", "оно", "все", "всё", "ещё", "еще", "уже",
    "кратко", "главное", "итог", "вывод", "суть",
)
_STOP_ENTITY_STEMS = frozenset(textnorm.stem(word) for word in _STOP_ENTITIES)


@dataclass(frozen=True)
class LinkCandidate:
    page_id: str
    title: str
    score: float
    vector_similarity: float
    title_similarity: float
    shared_entities: tuple[str, ...] = ()
    shared_tags: tuple[str, ...] = ()
    shared_sources: tuple[str, ...] = ()
    reasons: tuple[str, ...] = ()
    url: str | None = None
    preview: str = ""


@dataclass(frozen=True)
class ConfirmedLink:
    source_page_id: str
    target_page_id: str
    relation_type: str
    confidence: float
    reason: str = ""


@dataclass(frozen=True)
class LinkingResult:
    source_page_id: str
    candidates: tuple[LinkCandidate, ...] = ()
    confirmed: tuple[ConfirmedLink, ...] = ()
    added: tuple[ConfirmedLink, ...] = ()


# --- признаки ---

def _is_sentence_start(text: str, start: int) -> bool:
    """Слово стоит в начале строки/предложения — заглавная буква там не признак имени."""
    index = start - 1
    while index >= 0 and text[index] in " \t\"«»'([":
        index -= 1
    if index < 0:
        return True
    return text[index] in ".!?…:\n"


def extract_entities(text: str) -> set[str]:
    """Сущности текста: стемы слов с заглавной буквы (кроме служебных и начала предложений)."""
    entities: set[str] = set()
    source = text or ""
    for match in _ENTITY_RE.finditer(source):
        if _is_sentence_start(source, match.start()):
            continue
        stemmed = textnorm.stem(match.group(0))
        if stemmed and stemmed not in _STOP_ENTITY_STEMS:
            entities.add(stemmed)
    return entities


def _item_entities(item: KnowledgeItem) -> set[str]:
    entities = extract_entities(f"{item.title}\n{item.body}")
    if item.project:
        entities.update(extract_entities(item.project))
        project_stem = textnorm.stem(item.project)
        if project_stem:
            entities.add(project_stem)
    return entities


def _item_text(item: KnowledgeItem) -> str:
    parts = [item.title, item.body, " ".join(item.tags)]
    if item.project:
        parts.append(item.project)
    return " ".join(part for part in parts if part)


def _title_stems(title: str) -> set[str]:
    return {stem for stem in textnorm.stems(title or "") if stem}


def _jaccard(left: set[str], right: set[str]) -> float:
    if not left or not right:
        return 0.0
    union = left | right
    return len(left & right) / len(union) if union else 0.0


def _overlap_ratio(left: set[str], right: set[str]) -> float:
    if not left or not right:
        return 0.0
    return len(left & right) / min(len(left), len(right))


def _shared_values(left, right) -> tuple[str, ...]:
    other = {str(value).casefold() for value in right}
    result: list[str] = []
    for value in left:
        if str(value).casefold() in other and value not in result:
            result.append(value)
    return tuple(result)


def _preview(item: KnowledgeItem, limit: int = 500) -> str:
    text = " ".join((item.body or "").split())
    if not text:
        return ""
    return text[:limit] + ("…" if len(text) > limit else "")


# --- кандидаты ---

def find_link_candidates(
    item: KnowledgeItem,
    *,
    items: list[KnowledgeItem] | None = None,
    limit: int = CANDIDATE_LIMIT,
    exclude_related: bool = True,
    db_path: str | Path | None = None,
) -> list[LinkCandidate]:
    """Кандидаты на связь для знания: эмбеддинги + сущности + теги + источники + тезис."""
    if not item.page_id or limit <= 0:
        return []
    if items is None:
        items = knowledge.list_items(limit=1000, db_path=db_path)

    related: set[str] = set()
    if exclude_related:
        related = set(knowledge.related_ids(item.page_id, db_path=db_path))

    embedder = embeddings.get_embedder()
    item_vec = embedder.embed_text(_item_text(item))
    item_title_stems = _title_stems(item.title)
    item_tags = {str(tag).casefold() for tag in item.tags if str(tag).strip()}
    item_sources = set(item.sources)
    item_entities = _item_entities(item)

    candidates: list[LinkCandidate] = []
    for other in items:
        if other.page_id == item.page_id or other.page_id in related:
            continue
        if other.status == knowledge.STATUS_ARCHIVED:
            continue
        vector_similarity = max(
            0.0, embeddings.cosine(item_vec, embedder.embed_text(_item_text(other)))
        )
        title_similarity = _jaccard(item_title_stems, _title_stems(other.title))
        other_tags = {str(tag).casefold() for tag in other.tags if str(tag).strip()}
        shared_tags = _shared_values(item.tags, other.tags)
        shared_sources = _shared_values(item.sources, other.sources)
        other_entities = _item_entities(other)
        shared_entity_stems = item_entities & other_entities
        tag_similarity = _overlap_ratio(item_tags, other_tags)
        entity_similarity = _overlap_ratio(item_entities, other_entities)
        source_similarity = 1.0 if shared_sources else 0.0
        score = (
            WEIGHT_VECTOR * vector_similarity
            + WEIGHT_TITLE * title_similarity
            + WEIGHT_TAGS * tag_similarity
            + WEIGHT_ENTITIES * entity_similarity
            + WEIGHT_SOURCES * source_similarity
        )
        score = round(min(1.0, score), 4)
        if score < MIN_CANDIDATE_SCORE:
            continue

        reasons: list[str] = []
        if vector_similarity >= 0.2:
            reasons.append(f"текст похож ({vector_similarity:.2f})")
        if title_similarity >= 0.2:
            reasons.append(f"общий тезис ({title_similarity:.2f})")
        if shared_tags:
            reasons.append("общие теги: " + ", ".join(shared_tags))
        if shared_entity_stems:
            reasons.append("общие сущности: " + ", ".join(sorted(shared_entity_stems)))
        if shared_sources:
            reasons.append(f"общие источники ({len(shared_sources)})")
        if not reasons:
            reasons.append(f"общее сходство ({score:.2f})")
        candidates.append(
            LinkCandidate(
                page_id=other.page_id,
                title=other.title,
                score=score,
                vector_similarity=round(vector_similarity, 4),
                title_similarity=round(title_similarity, 4),
                shared_entities=tuple(sorted(shared_entity_stems)),
                shared_tags=shared_tags,
                shared_sources=shared_sources,
                reasons=tuple(reasons),
                url=other.url,
                preview=_preview(other),
            )
        )
    candidates.sort(key=lambda candidate: candidate.score, reverse=True)
    return candidates[:limit]


# --- подтверждение LLM ---

def _relation_types(vocabulary: Vocabulary | None) -> tuple[str, ...]:
    if vocabulary is not None and vocabulary.relation_types:
        return tuple(vocabulary.relation_types)
    return tuple(DEFAULT_RELATION_TYPES)


def build_link_payload(
    source: KnowledgeItem,
    candidates: list[LinkCandidate] | tuple[LinkCandidate, ...],
    vocabulary: Vocabulary | None = None,
) -> dict[str, Any]:
    """Данные для LLM: исходное знание, кандидаты и допустимые типы связей."""
    return {
        "relation_types": list(_relation_types(vocabulary)),
        "source": {
            "id": source.page_id,
            "title": source.title,
            "kind": source.kind,
            "tags": list(source.tags),
            "project": source.project,
            "content": (source.body or "")[:1000],
        },
        "candidates": [
            {
                "id": candidate.page_id,
                "title": candidate.title,
                "score": candidate.score,
                "signals": list(candidate.reasons),
                "content": candidate.preview,
            }
            for candidate in candidates
        ],
    }


def _is_truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().casefold() in ("true", "yes", "1", "да", "верно")
    return False


def _parse_confidence(value: Any) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return DEFAULT_LLM_CONFIDENCE
    if number != number:  # NaN
        return DEFAULT_LLM_CONFIDENCE
    return max(0.0, min(1.0, number))


def parse_link_response(
    response: Any,
    source_page_id: str,
    candidate_ids: set[str],
    vocabulary: Vocabulary | None = None,
) -> list[ConfirmedLink]:
    """Разбирает ответ LLM: только подтверждённые кандидаты с допустимым типом связи."""
    if isinstance(response, dict):
        raw_links = response.get("links")
    elif isinstance(response, list):
        raw_links = response
    else:
        raw_links = None
    if not isinstance(raw_links, list):
        return []

    default_type = knowledge.resolve_relation_type(
        knowledge.DEFAULT_RELATION_TYPE, vocabulary
    )
    result: dict[str, ConfirmedLink] = {}
    for entry in raw_links:
        if not isinstance(entry, dict):
            continue
        target_id = str(entry.get("target_id") or entry.get("id") or "").strip()
        if not target_id or target_id not in candidate_ids or target_id == source_page_id:
            continue
        if "confirm" in entry and not _is_truthy(entry.get("confirm")):
            continue
        raw_type = (
            entry.get("relation_type")
            if entry.get("relation_type") is not None
            else entry.get("type")
        )
        relation_type = knowledge.resolve_relation_type(raw_type, vocabulary)
        if relation_type is None:
            relation_type = default_type
        if relation_type is None:
            continue
        confidence = _parse_confidence(entry.get("confidence"))
        if confidence < CONFIRM_MIN_CONFIDENCE:
            continue
        reason = str(entry.get("reason") or "").strip()[:200]
        link = ConfirmedLink(
            source_page_id=source_page_id,
            target_page_id=target_id,
            relation_type=relation_type,
            confidence=round(confidence, 3),
            reason=reason,
        )
        existing = result.get(target_id)
        if existing is None or link.confidence > existing.confidence:
            result[target_id] = link
    return list(result.values())


def confirm_links(
    source: KnowledgeItem,
    candidates: list[LinkCandidate] | tuple[LinkCandidate, ...],
    *,
    llm_fn: Callable[[dict[str, Any]], Any] | None = None,
    vocabulary: Vocabulary | None = None,
) -> list[ConfirmedLink]:
    """Подтверждает связи через LLM (llm_fn(payload) -> JSON-ответ)."""
    if not candidates:
        return []
    payload = build_link_payload(source, candidates, vocabulary)
    caller = llm_fn if llm_fn is not None else llm.confirm_knowledge_links
    response = caller(payload)
    candidate_ids = {candidate.page_id for candidate in candidates}
    return parse_link_response(response, source.page_id, candidate_ids, vocabulary)


# --- запись связей ---

def apply_links(
    source_page_id: str,
    links: list[ConfirmedLink] | tuple[ConfirmedLink, ...],
    *,
    vocabulary: Vocabulary | None = None,
    notion_sync: bool = True,
    db_path: str | Path | None = None,
) -> list[ConfirmedLink]:
    """Пишет подтверждённые связи в SQLite и зеркалит все связи знания в Notion («Связи»)."""
    added: list[ConfirmedLink] = []
    for link in links:
        try:
            created = knowledge.add_relation(
                source_page_id,
                link.target_page_id,
                link.relation_type,
                vocabulary=vocabulary,
                db_path=db_path,
            )
        except ValueError:
            logger.warning(
                "Linking: пропущена недопустимая связь %s —%s→ %s",
                source_page_id, link.relation_type, link.target_page_id,
            )
            continue
        if created:
            added.append(link)
    if added and notion_sync:
        related = knowledge.related_ids(source_page_id, db_path=db_path)
        try:
            notion.set_page_relations(source_page_id, list(related))
        except Exception:  # noqa: BLE001 — локальная связь уже сохранена
            logger.exception(
                "Linking: не удалось обновить связи в Notion для %s", source_page_id
            )
    return added


def link_knowledge_item(
    item: KnowledgeItem,
    *,
    llm_fn: Callable[[dict[str, Any]], Any] | None = None,
    vocabulary: Vocabulary | None = None,
    limit: int = CANDIDATE_LIMIT,
    notion_sync: bool = True,
    db_path: str | Path | None = None,
) -> LinkingResult:
    """Полный цикл: кандидаты → LLM подтверждает → типизированные связи."""
    if not item.page_id:
        return LinkingResult(source_page_id="")
    candidates = find_link_candidates(item, limit=limit, db_path=db_path)
    if not candidates:
        return LinkingResult(source_page_id=item.page_id)
    confirmed = confirm_links(item, candidates, llm_fn=llm_fn, vocabulary=vocabulary)
    added = apply_links(
        item.page_id,
        confirmed,
        vocabulary=vocabulary,
        notion_sync=notion_sync,
        db_path=db_path,
    )
    if added:
        logger.info(
            "Linking: для знания %s добавлено связей: %d", item.page_id, len(added)
        )
    return LinkingResult(
        source_page_id=item.page_id,
        candidates=tuple(candidates),
        confirmed=tuple(confirmed),
        added=tuple(added),
    )
