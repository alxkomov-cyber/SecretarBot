"""«Аналитик» знаний Version 2 (этап 3.5): идемпотентная обработка всех необработанных заметок.

Поток запуска:
1. Все необработанные заметки из базы задач (без окна 7 дней).
2. LLM предлагает кластеры-статьи (llm.synthesize_knowledge).
3. Каждый кластер валидируется по схеме «Знания» и сохраняется через дедупликацию:
   дубль сливается в существующую статью, а не плодит новую.
4. Заметки, не попавшие ни в один кластер, сохраняются как отдельные «Заметки» —
   необработанных заметок не остаётся.
5. Новые/обновлённые знания связываются типизированными связями (linking, 3.4).
6. Обработанные заметки помечаются «Обработано ИИ».
7. Каждый запуск пишется в журнал analyst_runs (core/analyst_journal.py, миграция v8).
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone

import config
from core import analyst_journal as journal
from core import dedup, knowledge, linking
from core.vocabulary import load_vocabulary
from services import llm, notion

logger = logging.getLogger(__name__)

MAX_CONTENT_CHARS = 2000


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _save_draft(draft, vocabulary, stats: dict, details: dict) -> str | None:
    """Сохраняет черновик через дедупликацию и связывает. Возвращает подпись статьи или None."""
    try:
        save_result = dedup.save_draft(
            draft, vocabulary=vocabulary, database_id=config.KNOWLEDGE_DB_ID
        )
    except notion.NotionAPIError:
        logger.exception("Аналитик: не удалось сохранить статью %r", draft.title)
        return None
    if save_result.action == "merged":
        stats["articles_merged"] += 1
    else:
        stats["articles_created"] += 1
    details["articles"].append(
        {
            "action": save_result.action,
            "page_id": save_result.page_id,
            "title": save_result.title,
            "url": save_result.url,
        }
    )
    if save_result.page_id:
        item = knowledge.get_item(save_result.page_id)
        if item is not None:
            try:
                link_result = linking.link_knowledge_item(item, vocabulary=vocabulary)
                stats["links_added"] += len(link_result.added)
            except Exception:  # noqa: BLE001 — связывание не должно ронять запуск
                logger.exception("Аналитик: не удалось связать статью %s", save_result.page_id)
    if save_result.url:
        return f"[{save_result.title}]({save_result.url})"
    return save_result.title


def _run(started_at: str) -> str:
    stats = {
        "notes_seen": 0,
        "notes_processed": 0,
        "articles_created": 0,
        "articles_merged": 0,
        "links_added": 0,
    }
    details: dict = {"articles": [], "processed_note_ids": []}

    notes = notion.get_unprocessed_ideas(days_limit=None)
    notes = [note for note in notes if isinstance(note, dict) and note.get("id")]
    stats["notes_seen"] = len(notes)
    if not notes:
        journal.record_run(
            started_at=started_at, status=journal.STATUS_EMPTY, **stats, details=details
        )
        return "🧠 Аналитик: необработанных заметок нет."

    content_by_id: dict[str, str] = {}
    ideas_for_ai = []
    for note in notes:
        note_id = str(note["id"])
        content = ""
        try:
            content = notion.get_page_content(note_id) or ""
        except Exception:  # noqa: BLE001 — без текста заметку всё равно обработаем
            logger.exception("Аналитик: не удалось прочитать заметку %s", note_id)
        content_by_id[note_id] = content
        ideas_for_ai.append(
            {
                "id": note_id,
                "title": note.get("title") or "Без названия",
                "content": content[:MAX_CONTENT_CHARS],
            }
        )

    analysis = llm.synthesize_knowledge(json.dumps(ideas_for_ai, ensure_ascii=False))
    clusters = analysis.get("clusters") if isinstance(analysis, dict) else []
    if not isinstance(clusters, list):
        clusters = []

    raw_ids = set(content_by_id)
    vocabulary = load_vocabulary()
    saved_titles: list[str] = []
    processed_ids: set[str] = set()

    for cluster in clusters:
        if not isinstance(cluster, dict):
            continue
        raw_sources = cluster.get("source_ids")
        if not isinstance(raw_sources, list):
            continue
        valid_ids: list[str] = []
        for sid in raw_sources:
            sid_text = str(sid)
            if sid_text in raw_ids and sid_text not in valid_ids:
                valid_ids.append(sid_text)
        if not valid_ids:
            continue
        default_kind = (
            knowledge.KIND_ARTICLE if len(valid_ids) >= 2 else knowledge.KIND_NOTE
        )
        draft = knowledge.validate_knowledge(
            {
                "title": cluster.get("title"),
                "type": cluster.get("type") or default_kind,
                "status": cluster.get("status") or knowledge.STATUS_ACTUAL,
                "tags": cluster.get("tags"),
                "project": cluster.get("project"),
                "sources": valid_ids,
                "content": cluster.get("content") or "",
            },
            vocabulary,
        )
        if draft is None:
            continue
        label = _save_draft(draft, vocabulary, stats, details)
        if label is None:
            continue
        saved_titles.append(label)
        processed_ids.update(valid_ids)

    # Заметки, не попавшие ни в один кластер: сохраняем отдельными «Заметками».
    for note in notes:
        note_id = str(note["id"])
        if note_id in processed_ids:
            continue
        content = content_by_id.get(note_id, "")
        draft = knowledge.validate_knowledge(
            {
                "title": note.get("title") or (content[:60].strip() or "Без названия"),
                "type": knowledge.KIND_NOTE,
                "status": knowledge.STATUS_ACTUAL,
                "sources": [note_id],
                "content": content,
            },
            vocabulary,
        )
        if draft is None:
            continue
        label = _save_draft(draft, vocabulary, stats, details)
        if label is None:
            continue
        saved_titles.append(label)
        processed_ids.add(note_id)

    for note_id in sorted(processed_ids):
        try:
            notion.mark_as_processed(note_id)
        except notion.NotionAPIError:
            logger.exception(
                "Аналитик: не удалось пометить заметку %s обработанной", note_id
            )
            continue
        stats["notes_processed"] += 1
        details["processed_note_ids"].append(note_id)

    status = (
        journal.STATUS_DONE if (saved_titles or processed_ids) else journal.STATUS_EMPTY
    )
    journal.record_run(started_at=started_at, status=status, **stats, details=details)

    if saved_titles:
        msg = "🧠 **Аналитик обновил базу знаний:**\n"
        for index, title in enumerate(saved_titles, 1):
            msg += f"{index}. {title}\n"
        if stats["links_added"]:
            msg += f"🔗 Новых связей: {stats['links_added']}\n"
        return msg
    return "🧠 Аналитик отработал: новых статей нет."


def run_analyst() -> str:
    started_at = _utc_now_iso()
    if not config.KNOWLEDGE_DB_ID:
        logger.warning("Аналитик: KNOWLEDGE_DB_ID не задан — статьи не будут сохранены")
        journal.record_run(
            started_at=started_at,
            status=journal.STATUS_SKIPPED,
            details={"reason": "KNOWLEDGE_DB_ID не задан"},
        )
        return "🧠 Аналитик: база знаний не настроена (KNOWLEDGE_DB_ID)."
    try:
        return _run(started_at)
    except Exception as exc:  # noqa: BLE001 — фиксируем ошибку в журнале и отдаём наверх
        logger.exception("Аналитик: запуск завершился ошибкой")
        journal.record_run(
            started_at=started_at,
            status=journal.STATUS_ERROR,
            details={"error": str(exc)[:500]},
        )
        raise
