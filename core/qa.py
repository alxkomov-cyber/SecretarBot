"""Ответы по базе Version 2 (этап 2.3): гибридный поиск → контекст → LLM с цитатами.

Если в базе ничего подходящего нет — честный ответ «не знаю» без выдумок.
Фрагменты нумеруются [1], [2], …; источники со ссылками отдаются отдельно.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from core import hybrid_search as hybrid_module
from core import metrics, search_index
from services import llm

logger = logging.getLogger(__name__)

UNKNOWN_ANSWER = "Не знаю — в базе нет подходящих записей."
UNKNOWN_MARKER = "НЕ ЗНАЮ"
MAX_DOCS = 5
MAX_DOC_CHARS = 2000
MAX_CONTEXT_CHARS = 6000


@dataclass(frozen=True)
class Source:
    page_id: str
    title: str
    url: str | None


@dataclass(frozen=True)
class Answer:
    text: str
    sources: tuple[Source, ...] = ()
    found: bool = False


def build_context(
    hits,
    *,
    db_path: str | Path | None = None,
    max_docs: int = MAX_DOCS,
    max_doc_chars: int = MAX_DOC_CHARS,
    max_chars: int = MAX_CONTEXT_CHARS,
) -> tuple[str, list[Source]]:
    """Собирает нумерованные фрагменты документов и список источников."""
    blocks: list[str] = []
    sources: list[Source] = []
    used = 0
    for number, hit in enumerate(hits[:max_docs], start=1):
        doc = search_index.get_document(hit.page_id, db_path=db_path)
        body = (doc.body if doc else "") or hit.snippet or hit.title
        body = " ".join(body.split())
        fragment = body[:max_doc_chars]
        block = f"[{number}] {hit.title}\n{fragment}".strip()
        if blocks and used + len(block) > max_chars:
            break
        blocks.append(block)
        used += len(block)
        sources.append(Source(page_id=hit.page_id, title=hit.title, url=hit.url))
    return "\n\n".join(blocks), sources


def answer_question(
    query: str,
    *,
    limit: int = MAX_DOCS,
    database_id: str | None = None,
    db_path: str | Path | None = None,
    answer_fn: Callable[[str, str], str] | None = None,
) -> Answer:
    """Отвечает на вопрос по базе: гибридный поиск → фрагменты → LLM; иначе «не знаю»."""
    query = (query or "").strip()
    if not query:
        return Answer(text=UNKNOWN_ANSWER, found=False)

    def _record(found: bool, sources_count: int = 0) -> None:
        """Метрика доли ответов по базе (этап 4.6); ошибка записи не роняет QA."""
        try:
            metrics.log_qa_answer(
                query, found, sources_count, db_path=db_path
            )
        except Exception:  # noqa: BLE001
            logger.exception("QA: не удалось записать метрику ответа")

    hits = hybrid_module.hybrid_search(
        query, limit=limit, database_id=database_id, db_path=db_path
    )
    if not hits:
        _record(False)
        return Answer(text=UNKNOWN_ANSWER, found=False)

    context, sources = build_context(hits, db_path=db_path, max_docs=limit)
    if not context:
        _record(False)
        return Answer(text=UNKNOWN_ANSWER, found=False)

    call = answer_fn or llm.answer_with_context
    try:
        raw = call(query, context)
    except Exception:  # noqa: BLE001 — ошибка LLM не должна ронять хендлер
        logger.exception("QA: LLM не смог ответить по контексту")
        _record(False)
        return Answer(text="⚠️ Не удалось сгенерировать ответ — детали в логах.", found=False)

    text = (raw or "").strip()
    if not text or text.upper().startswith(UNKNOWN_MARKER):
        _record(False)
        return Answer(text=UNKNOWN_ANSWER, found=False)
    _record(True, len(sources))
    return Answer(text=text, sources=tuple(sources), found=True)


def format_answer(answer: Answer) -> str:
    """Текст для Telegram: ответ + нумерованные источники со ссылками."""
    if not answer.found:
        return answer.text
    parts = [answer.text]
    if answer.sources:
        lines = ["", "Источники:"]
        for number, source in enumerate(answer.sources, start=1):
            if source.url:
                lines.append(f"{number}. [{source.title}]({source.url})")
            else:
                lines.append(f"{number}. {source.title}")
        parts.append("\n".join(lines))
    return "\n".join(parts)
