"""Дедупликация знаний Version 2 (этап 3.3).

Перед созданием знания ищем похожие среди существующих (`knowledge_items`):
- косинус эмбеддингов (тезис + тело + теги + проект);
- пересечение стемов тезиса;
- общие источники и теги.

Решение:
- `merge` — дубль (совпал тезис, высокое сходство текста, общий источник):
  сливаем в существующее знание и обновляем страницу Notion вместо создания новой;
- `review` — похоже, но не дубль: создаём новое, кандидатов отдаём на обзор (3.6);
- `create` — похожих нет: создаём новое знание.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from pathlib import Path

import config
from core import embeddings, knowledge, textnorm
from core.knowledge import KnowledgeBlock, KnowledgeDraft, KnowledgeItem
from services import notion

logger = logging.getLogger(__name__)

ACTION_CREATE = "create"
ACTION_MERGE = "merge"
ACTION_REVIEW = "review"

# Пороги откалиброваны на локальном HashingEmbedder (см. tests/test_dedup.py).
MERGE_COSINE = 0.55
MERGE_TITLE_JACCARD = 0.75
MERGE_TITLE_COSINE = 0.3
MERGE_SHARED_SOURCE_COSINE = 0.45
REVIEW_COSINE = 0.25
REVIEW_TITLE_JACCARD = 0.5
REVIEW_SHARED_SOURCE_COSINE = 0.15
REVIEW_SHARED_TAGS = 2
REVIEW_SHARED_TAGS_COSINE = 0.2

_WS_RE = re.compile(r"\s+")


@dataclass(frozen=True)
class DuplicateCandidate:
    page_id: str
    title: str
    similarity: float
    title_similarity: float
    shared_tags: tuple[str, ...] = ()
    shared_sources: tuple[str, ...] = ()
    reasons: tuple[str, ...] = ()
    is_duplicate: bool = False
    url: str | None = None


@dataclass(frozen=True)
class DedupDecision:
    action: str
    reason: str
    candidate: DuplicateCandidate | None = None
    candidates: tuple[DuplicateCandidate, ...] = ()


@dataclass(frozen=True)
class MergedKnowledge:
    """Результат слияния черновика с существующим знанием."""

    title: str
    status: str
    tags: tuple[str, ...]
    project: str | None
    sources: tuple[str, ...]
    blocks: tuple[KnowledgeBlock, ...]
    new_blocks: tuple[KnowledgeBlock, ...]


@dataclass(frozen=True)
class SaveResult:
    action: str  # "created" | "merged"
    title: str
    page_id: str | None = None
    url: str | None = None
    merged_into: str | None = None
    similarity: float = 0.0
    candidate_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class DuplicatePair:
    primary_page_id: str
    duplicate_page_id: str
    similarity: float
    title_similarity: float
    reasons: tuple[str, ...] = ()


# --- сходство ---

def _normalize_title(title: str) -> str:
    return _WS_RE.sub(" ", str(title or "").strip().casefold())


def _title_stems(title: str) -> set[str]:
    return {stem for stem in textnorm.stems(str(title or "")) if stem}


def _jaccard(left: set[str], right: set[str]) -> float:
    if not left or not right:
        return 0.0
    union = left | right
    if not union:
        return 0.0
    return len(left & right) / len(union)


def _item_text(item: KnowledgeItem) -> str:
    parts = [item.title, item.body, " ".join(item.tags)]
    if item.project:
        parts.append(item.project)
    return " ".join(part for part in parts if part)


def _draft_text(draft: KnowledgeDraft) -> str:
    parts = [draft.title, draft.body, " ".join(draft.tags)]
    if draft.project:
        parts.append(draft.project)
    return " ".join(part for part in parts if part)


def _shared_values(left, right) -> tuple[str, ...]:
    other = {str(value).casefold() for value in right}
    result: list[str] = []
    for value in left:
        if str(value).casefold() in other and value not in result:
            result.append(value)
    return tuple(result)


def _build_candidate(
    draft: KnowledgeDraft,
    draft_vec: list[float],
    item: KnowledgeItem,
    embedder,
) -> DuplicateCandidate | None:
    cosine = max(0.0, embeddings.cosine(draft_vec, embedder.embed_text(_item_text(item))))
    draft_stems = _title_stems(draft.title)
    item_stems = _title_stems(item.title)
    title_similarity = _jaccard(draft_stems, item_stems)
    exact_title = _normalize_title(draft.title) == _normalize_title(item.title) and bool(
        _normalize_title(draft.title)
    )
    if draft_stems and item_stems and draft_stems == item_stems:
        exact_title = True

    shared_tags = _shared_values(draft.tags, item.tags)
    shared_sources = _shared_values(draft.sources, item.sources)

    reasons: list[str] = []
    if exact_title:
        reasons.append("совпадает тезис")
    elif title_similarity >= MERGE_TITLE_JACCARD:
        reasons.append(f"похожий тезис ({title_similarity:.2f})")
    if cosine >= MERGE_COSINE:
        reasons.append(f"высокое сходство текста ({cosine:.2f})")
    if shared_sources:
        reasons.append(f"общие источники ({len(shared_sources)})")
    if shared_tags:
        reasons.append("общие теги: " + ", ".join(shared_tags))

    is_duplicate = bool(
        exact_title
        or (title_similarity >= MERGE_TITLE_JACCARD and cosine >= MERGE_TITLE_COSINE)
        or cosine >= MERGE_COSINE
        or (shared_sources and cosine >= MERGE_SHARED_SOURCE_COSINE)
    )
    is_review = bool(
        is_duplicate
        or cosine >= REVIEW_COSINE
        or title_similarity >= REVIEW_TITLE_JACCARD
        or (shared_sources and cosine >= REVIEW_SHARED_SOURCE_COSINE)
        or (len(shared_tags) >= REVIEW_SHARED_TAGS and cosine >= REVIEW_SHARED_TAGS_COSINE)
    )
    if not is_review:
        return None
    if not reasons:
        reasons.append(f"похожий текст ({cosine:.2f})")
    return DuplicateCandidate(
        page_id=item.page_id,
        title=item.title,
        similarity=round(cosine, 4),
        title_similarity=round(title_similarity, 4),
        shared_tags=shared_tags,
        shared_sources=shared_sources,
        reasons=tuple(reasons),
        is_duplicate=is_duplicate,
        url=item.url,
    )


def find_duplicates(
    draft: KnowledgeDraft,
    *,
    items: list[KnowledgeItem] | None = None,
    limit: int = 5,
    db_path: str | Path | None = None,
) -> DedupDecision:
    """Ищет похожие существующие знания и выносит решение create / merge / review."""
    if limit <= 0:
        return DedupDecision(action=ACTION_CREATE, reason="лимит кандидатов 0")
    if items is None:
        items = knowledge.list_items(limit=1000, db_path=db_path)
    candidates_pool = [
        item
        for item in items
        if item.status != knowledge.STATUS_ARCHIVED and item.page_id
    ]
    if not candidates_pool:
        return DedupDecision(action=ACTION_CREATE, reason="похожих знаний нет")

    embedder = embeddings.get_embedder()
    draft_vec = embedder.embed_text(_draft_text(draft))
    candidates: list[DuplicateCandidate] = []
    for item in candidates_pool:
        candidate = _build_candidate(draft, draft_vec, item, embedder)
        if candidate is not None:
            candidates.append(candidate)
    if not candidates:
        return DedupDecision(action=ACTION_CREATE, reason="похожих знаний нет")

    candidates.sort(
        key=lambda c: (c.is_duplicate, c.similarity, c.title_similarity),
        reverse=True,
    )
    candidates = candidates[:limit]
    duplicates = [c for c in candidates if c.is_duplicate]
    if duplicates:
        top = duplicates[0]
        return DedupDecision(
            action=ACTION_MERGE,
            reason="дубль: " + "; ".join(top.reasons),
            candidate=top,
            candidates=tuple(candidates),
        )
    top = candidates[0]
    return DedupDecision(
        action=ACTION_REVIEW,
        reason="похоже на существующее: " + "; ".join(top.reasons),
        candidate=top,
        candidates=tuple(candidates),
    )


def find_duplicate_pairs(
    items: list[KnowledgeItem] | None = None,
    *,
    db_path: str | Path | None = None,
) -> list[DuplicatePair]:
    """Пары дублей среди существующих знаний (для очереди обзора, 3.6)."""
    if items is None:
        items = knowledge.list_items(limit=1000, db_path=db_path)
    pool = [
        item
        for item in items
        if item.page_id and item.status != knowledge.STATUS_ARCHIVED
    ]
    if len(pool) < 2:
        return []
    embedder = embeddings.get_embedder()
    vectors = {item.page_id: embedder.embed_text(_item_text(item)) for item in pool}
    stems = {item.page_id: _title_stems(item.title) for item in pool}
    pairs: list[DuplicatePair] = []
    for index, left in enumerate(pool):
        for right in pool[index + 1:]:
            cosine = max(
                0.0, embeddings.cosine(vectors[left.page_id], vectors[right.page_id])
            )
            title_similarity = _jaccard(stems[left.page_id], stems[right.page_id])
            left_title = _normalize_title(left.title)
            exact_title = (
                bool(left_title) and left_title == _normalize_title(right.title)
            ) or (
                bool(stems[left.page_id]) and stems[left.page_id] == stems[right.page_id]
            )
            shared_sources = _shared_values(left.sources, right.sources)
            is_duplicate = bool(
                exact_title
                or (
                    title_similarity >= MERGE_TITLE_JACCARD
                    and cosine >= MERGE_TITLE_COSINE
                )
                or cosine >= MERGE_COSINE
                or (shared_sources and cosine >= MERGE_SHARED_SOURCE_COSINE)
            )
            if not is_duplicate:
                continue
            reasons: list[str] = []
            if exact_title:
                reasons.append("совпадает тезис")
            elif title_similarity >= MERGE_TITLE_JACCARD:
                reasons.append(f"похожий тезис ({title_similarity:.2f})")
            if cosine >= MERGE_COSINE:
                reasons.append(f"высокое сходство текста ({cosine:.2f})")
            elif cosine > 0:
                reasons.append(f"сходство текста ({cosine:.2f})")
            if shared_sources:
                reasons.append(f"общие источники ({len(shared_sources)})")
            left_richness = (len(left.blocks), len(left.sources), len(left.body))
            right_richness = (len(right.blocks), len(right.sources), len(right.body))
            if right_richness > left_richness:
                primary, duplicate = right, left
            else:
                primary, duplicate = left, right
            pairs.append(
                DuplicatePair(
                    primary_page_id=primary.page_id,
                    duplicate_page_id=duplicate.page_id,
                    similarity=round(cosine, 4),
                    title_similarity=round(title_similarity, 4),
                    reasons=tuple(reasons),
                )
            )
    pairs.sort(
        key=lambda pair: (pair.similarity, pair.title_similarity), reverse=True
    )
    return pairs


# --- слияние ---

def merge_draft(existing: KnowledgeItem, draft: KnowledgeDraft) -> MergedKnowledge:
    """Сливает черновик в существующее знание: теги/источники — объединение, новые блоки — в конец."""
    existing_keys = {
        (block.type, _WS_RE.sub(" ", block.text.strip())) for block in existing.blocks
    }
    new_blocks: list[KnowledgeBlock] = []
    for block in draft.blocks:
        key = (block.type, _WS_RE.sub(" ", block.text.strip()))
        if key in existing_keys:
            continue
        existing_keys.add(key)
        new_blocks.append(block)
    merged_blocks = tuple(existing.blocks) + tuple(new_blocks)

    tags: list[str] = []
    for tag in tuple(existing.tags) + tuple(draft.tags):
        normalized = str(tag).strip().casefold()
        if normalized and normalized not in tags:
            tags.append(normalized)
    tags = tags[: knowledge.KNOWLEDGE_TAG_LIMIT]

    sources: list[str] = []
    for source in tuple(existing.sources) + tuple(draft.sources):
        if source and source not in sources:
            sources.append(source)

    title = existing.title
    if not title.strip() or title.strip() == "Без названия":
        title = draft.title
    project = existing.project or draft.project
    status = existing.status
    if status in (knowledge.STATUS_OUTDATED, knowledge.STATUS_ARCHIVED) and (
        draft.status == knowledge.STATUS_ACTUAL
    ):
        status = knowledge.STATUS_ACTUAL
    return MergedKnowledge(
        title=title,
        status=status,
        tags=tuple(tags),
        project=project,
        sources=tuple(sources),
        blocks=merged_blocks,
        new_blocks=tuple(new_blocks),
    )


# --- сохранение с дедупликацией ---

def save_draft(
    draft: KnowledgeDraft,
    *,
    vocabulary=None,
    database_id: str | None = None,
    db_path: str | Path | None = None,
) -> SaveResult:
    """Сохраняет знание: при дубле обновляет/сливает существующее, иначе создаёт новое.

    Notion — витрина (create_knowledge_page / update_knowledge_record),
    SQLite — операционный слой (knowledge.upsert_item / update_item).
    """
    decision = find_duplicates(draft, db_path=db_path)
    candidate_ids = tuple(c.page_id for c in decision.candidates)

    if decision.action == ACTION_MERGE and decision.candidate is not None:
        existing = knowledge.get_item(decision.candidate.page_id, db_path=db_path)
        if existing is not None:
            merged = merge_draft(existing, draft)
            notion.update_knowledge_record(
                existing.page_id,
                title=merged.title,
                status=merged.status,
                tags=list(merged.tags),
                project=merged.project,
                source_ids=list(merged.sources),
                append_blocks=knowledge.blocks_to_dicts(merged.new_blocks),
            )
            knowledge.update_item(
                existing.page_id,
                title=merged.title,
                status=merged.status,
                tags=merged.tags,
                project=merged.project,
                sources=merged.sources,
                blocks=merged.blocks,
                db_path=db_path,
            )
            logger.info(
                "Dedup: черновик «%s» слит в существующее знание %s (%s)",
                draft.title, existing.page_id, decision.reason,
            )
            return SaveResult(
                action="merged",
                title=merged.title,
                page_id=existing.page_id,
                url=existing.url,
                merged_into=existing.page_id,
                similarity=decision.candidate.similarity,
                candidate_ids=candidate_ids,
            )

    page = notion.create_knowledge_page(
        draft.title,
        kind=draft.kind,
        status=draft.status,
        tags=list(draft.tags),
        project=draft.project,
        source_ids=list(draft.sources),
        blocks=knowledge.blocks_to_dicts(draft.blocks),
    )
    page_id = page.get("id")
    url = page.get("url")
    db_id = database_id if database_id is not None else (config.KNOWLEDGE_DB_ID or "")
    if page_id:
        knowledge.upsert_item(
            page_id,
            db_id or "",
            title=draft.title,
            kind=draft.kind,
            status=draft.status,
            tags=draft.tags,
            project=draft.project,
            sources=draft.sources,
            blocks=draft.blocks,
            body=draft.body,
            url=url,
            last_edited_time=str(page.get("last_edited_time") or ""),
            db_path=db_path,
        )
    logger.info(
        "Dedup: создано новое знание «%s» (%s)", draft.title, decision.action
    )
    action = "created"
    return SaveResult(
        action=action,
        title=draft.title,
        page_id=page_id,
        url=url,
        similarity=decision.candidate.similarity if decision.candidate else 0.0,
        candidate_ids=candidate_ids,
    )
