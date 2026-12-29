"""Очередь обзора знаний Version 2 (этап 3.6).

Что попадает в очередь (категории не пересекаются):
- дубли — пары знаний с высоким сходством (dedup.find_duplicate_pairs);
- устаревшее — знания со статусом «Устарело»;
- сироты — активные знания без связей (в обе стороны), не устаревшие и не дубли.

Действия (кнопки Telegram): связать (linking), объединить (слияние дубля в основное
знание с переносом связей и архивацией дубля), архивировать (Notion archive_page +
статус «Архив»).
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

from core import dedup, knowledge, linking
from core.knowledge import KnowledgeDraft, KnowledgeItem
from core.vocabulary import Vocabulary
from services import notion

logger = logging.getLogger(__name__)

KIND_ORPHAN = "orphan"
KIND_DUPLICATE = "duplicate"
KIND_OUTDATED = "outdated"


@dataclass(frozen=True)
class ReviewIssue:
    kind: str
    page_id: str
    title: str
    detail: str = ""
    related_page_id: str | None = None
    related_title: str | None = None
    similarity: float = 0.0
    url: str | None = None
    related_url: str | None = None


@dataclass(frozen=True)
class ReviewQueue:
    orphans: tuple[ReviewIssue, ...] = ()
    duplicates: tuple[ReviewIssue, ...] = ()
    outdated: tuple[ReviewIssue, ...] = ()

    @property
    def total(self) -> int:
        return len(self.orphans) + len(self.duplicates) + len(self.outdated)


@dataclass(frozen=True)
class MergeOutcome:
    primary_page_id: str
    duplicate_page_id: str
    title: str
    duplicate_title: str
    new_blocks: int = 0
    relations_transferred: int = 0


class ReviewError(RuntimeError):
    """Действие обзора невозможно (знание не найдено, дубля нет и т.п.)."""


# --- очередь ---

def find_review_queue(
    *, items: list[KnowledgeItem] | None = None, db_path: str | Path | None = None
) -> ReviewQueue:
    """Собирает очередь обзора: дубли, устаревшее, сироты."""
    if items is None:
        items = knowledge.list_items(limit=1000, db_path=db_path)
    active = [
        item
        for item in items
        if item.page_id and item.status != knowledge.STATUS_ARCHIVED
    ]
    by_id = {item.page_id: item for item in active}

    pairs = dedup.find_duplicate_pairs(items=active, db_path=db_path)
    duplicate_issues: list[ReviewIssue] = []
    duplicate_ids: set[str] = set()
    seen_duplicates: set[str] = set()
    for pair in pairs:
        if pair.duplicate_page_id in seen_duplicates:
            continue
        primary = by_id.get(pair.primary_page_id)
        duplicate = by_id.get(pair.duplicate_page_id)
        if primary is None or duplicate is None:
            continue
        seen_duplicates.add(pair.duplicate_page_id)
        duplicate_ids.update((primary.page_id, duplicate.page_id))
        duplicate_issues.append(
            ReviewIssue(
                kind=KIND_DUPLICATE,
                page_id=primary.page_id,
                title=primary.title,
                detail="; ".join(pair.reasons),
                related_page_id=duplicate.page_id,
                related_title=duplicate.title,
                similarity=pair.similarity,
                url=primary.url,
                related_url=duplicate.url,
            )
        )

    outdated = sorted(
        (
            ReviewIssue(
                kind=KIND_OUTDATED, page_id=item.page_id, title=item.title, url=item.url
            )
            for item in active
            if item.status == knowledge.STATUS_OUTDATED
        ),
        key=lambda issue: issue.title.casefold(),
    )

    orphan_issues: list[ReviewIssue] = []
    for item in active:
        if item.status == knowledge.STATUS_OUTDATED or item.page_id in duplicate_ids:
            continue
        if knowledge.related_ids(item.page_id, db_path=db_path):
            continue
        orphan_issues.append(
            ReviewIssue(
                kind=KIND_ORPHAN, page_id=item.page_id, title=item.title, url=item.url
            )
        )
    orphan_issues.sort(key=lambda issue: issue.title.casefold())

    return ReviewQueue(
        orphans=tuple(orphan_issues),
        duplicates=tuple(duplicate_issues),
        outdated=tuple(outdated),
    )


def format_review_summary(queue: ReviewQueue) -> str:
    return (
        "🔎 Очередь обзора знаний:\n"
        f"🔀 Дубли: {len(queue.duplicates)}\n"
        f"🧩 Сироты (без связей): {len(queue.orphans)}\n"
        f"⏳ Устаревшее: {len(queue.outdated)}\n"
        "Действия в карточках: связать / объединить / архивировать."
    )


def format_issue(issue: ReviewIssue) -> str:
    if issue.kind == KIND_DUPLICATE:
        detail = f"\n{issue.detail}" if issue.detail else ""
        return (
            f"🔀 Дубли (сходство {issue.similarity:.2f}): "
            f"«{issue.title}» ↔ «{issue.related_title}»{detail}"
        )
    if issue.kind == KIND_OUTDATED:
        return f"⏳ Устарело: «{issue.title}»"
    if issue.kind == KIND_ORPHAN:
        return f"🧩 Сирота (нет связей): «{issue.title}»"
    return issue.title


def iter_issues(queue: ReviewQueue, *, limit_per_category: int = 5):
    """Итерирует карточки очереди (не более limit_per_category на категорию)."""
    if limit_per_category <= 0:
        return
    for group in (queue.duplicates, queue.orphans, queue.outdated):
        for issue in group[:limit_per_category]:
            yield issue


# --- действия ---

def link_item(
    page_id: str,
    *,
    llm_fn=None,
    vocabulary: Vocabulary | None = None,
    notion_sync: bool = True,
    db_path: str | Path | None = None,
) -> linking.LinkingResult:
    """«Связать»: подобрать кандидатов, подтвердить LLM, записать типизированные связи."""
    item = knowledge.get_item(page_id, db_path=db_path)
    if item is None:
        return linking.LinkingResult(source_page_id=str(page_id or ""))
    return linking.link_knowledge_item(
        item,
        llm_fn=llm_fn,
        vocabulary=vocabulary,
        notion_sync=notion_sync,
        db_path=db_path,
    )


def archive_item(
    page_id: str, *, notion_sync: bool = True, db_path: str | Path | None = None
) -> bool:
    """«Архивировать»: страница в архив Notion + статус «Архив» в операционном слое."""
    item = knowledge.get_item(page_id, db_path=db_path)
    if item is None or item.status == knowledge.STATUS_ARCHIVED:
        return False
    if notion_sync:
        notion.archive_page(page_id)
    knowledge.set_status(page_id, knowledge.STATUS_ARCHIVED, db_path=db_path)
    logger.info("Review: знание %s архивировано", page_id)
    return True


def find_merge_pair(
    page_id: str,
    *,
    items: list[KnowledgeItem] | None = None,
    db_path: str | Path | None = None,
) -> tuple[str, str] | None:
    """Лучшая пара дублей с участием знания: (primary_page_id, duplicate_page_id)."""
    pairs = dedup.find_duplicate_pairs(items=items, db_path=db_path)
    best: tuple[float, str, str] | None = None
    for pair in pairs:
        if page_id not in (pair.primary_page_id, pair.duplicate_page_id):
            continue
        if best is None or pair.similarity > best[0]:
            best = (pair.similarity, pair.primary_page_id, pair.duplicate_page_id)
    if best is None:
        return None
    return best[1], best[2]


def merge_duplicate(
    primary_page_id: str,
    duplicate_page_id: str,
    *,
    notion_sync: bool = True,
    db_path: str | Path | None = None,
) -> MergeOutcome:
    """«Объединить»: слить дубль в основное знание, перенести связи, дубль архивировать."""
    if primary_page_id == duplicate_page_id:
        raise ReviewError("Нельзя объединить знание с самим собой.")
    primary = knowledge.get_item(primary_page_id, db_path=db_path)
    duplicate = knowledge.get_item(duplicate_page_id, db_path=db_path)
    if primary is None or duplicate is None:
        raise ReviewError("Знание для объединения не найдено.")
    if (
        primary.status == knowledge.STATUS_ARCHIVED
        or duplicate.status == knowledge.STATUS_ARCHIVED
    ):
        raise ReviewError("Одно из знаний уже в архиве.")

    draft = KnowledgeDraft(
        title=duplicate.title,
        kind=duplicate.kind,
        status=duplicate.status,
        tags=duplicate.tags,
        project=duplicate.project,
        sources=duplicate.sources,
        blocks=duplicate.blocks,
        body=duplicate.body,
    )
    merged = dedup.merge_draft(primary, draft)
    if notion_sync:
        notion.update_knowledge_record(
            primary_page_id,
            title=merged.title,
            status=merged.status,
            tags=list(merged.tags),
            project=merged.project,
            source_ids=list(merged.sources),
            append_blocks=knowledge.blocks_to_dicts(merged.new_blocks),
        )
    knowledge.update_item(
        primary_page_id,
        title=merged.title,
        status=merged.status,
        tags=merged.tags,
        project=merged.project,
        sources=merged.sources,
        blocks=merged.blocks,
        db_path=db_path,
    )

    # Связи дубля переносим на основное знание, затем чистим связи дубля.
    transferred = 0
    relations = knowledge.list_relations(duplicate_page_id, db_path=db_path)
    for relation in relations:
        other = (
            relation.target_page_id
            if relation.source_page_id == duplicate_page_id
            else relation.source_page_id
        )
        if other in (duplicate_page_id, primary_page_id):
            continue
        if relation.source_page_id == duplicate_page_id:
            src, dst = primary_page_id, other
        else:
            src, dst = other, primary_page_id
        try:
            if knowledge.add_relation(
                src, dst, relation.relation_type, db_path=db_path
            ):
                transferred += 1
        except ValueError:
            logger.warning("Review: не удалось перенести связь %s", relation)
    for relation in relations:
        other = (
            relation.target_page_id
            if relation.source_page_id == duplicate_page_id
            else relation.source_page_id
        )
        knowledge.remove_relation(
            duplicate_page_id, other, relation.relation_type, db_path=db_path
        )
    if notion_sync and transferred:
        related = knowledge.related_ids(primary_page_id, db_path=db_path)
        try:
            notion.set_page_relations(primary_page_id, list(related))
        except Exception:  # noqa: BLE001 — локальные связи уже перенесены
            logger.exception(
                "Review: не удалось обновить связи в Notion для %s", primary_page_id
            )

    archive_item(duplicate_page_id, notion_sync=notion_sync, db_path=db_path)
    logger.info("Review: дубль %s слит в %s", duplicate_page_id, primary_page_id)
    return MergeOutcome(
        primary_page_id=primary_page_id,
        duplicate_page_id=duplicate_page_id,
        title=merged.title,
        duplicate_title=duplicate.title,
        new_blocks=len(merged.new_blocks),
        relations_transferred=transferred,
    )


def merge_with_best_duplicate(
    page_id: str, *, notion_sync: bool = True, db_path: str | Path | None = None
) -> MergeOutcome:
    """«Объединить» для карточки знания: найти лучшую пару дублей и слить."""
    pair = find_merge_pair(page_id, db_path=db_path)
    if pair is None:
        raise ReviewError("Дубль не найден — объединять не с чем.")
    primary_id, duplicate_id = pair
    return merge_duplicate(
        primary_id, duplicate_id, notion_sync=notion_sync, db_path=db_path
    )
