"""Метрики качества Version 2 (этап 4.6).

- Доля ответов по базе: таблица qa_log (миграция v12) — каждый вопрос к QA
  записывается с признаком found; qa_stats считает total/answered/unknown/answer_rate.
- Здоровье знаний: сироты, дубли, устаревшее, связи (review.find_review_queue).
- collect_metrics / format_metrics / build_metrics_text — сводка для команды /metrics,
  JSON-эндпоинта /metrics и отчёта CI-скрипта.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from core import knowledge, review, storage

logger = logging.getLogger(__name__)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def log_qa_answer(
    query: str,
    found: bool,
    sources_count: int = 0,
    *,
    created_at: str | None = None,
    db_path: str | Path | None = None,
) -> None:
    """Записывает попытку ответа QA (не роняет вызывающий код при ошибке — см. qa.py)."""
    text = str(query or "").strip()[:500]
    if not text:
        return
    storage.ensure_db(db_path)
    with storage.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO qa_log (created_at, query, found, sources_count) "
            "VALUES (?, ?, ?, ?)",
            (
                created_at or _utc_now_iso(),
                text,
                1 if found else 0,
                max(0, int(sources_count)),
            ),
        )


def qa_stats(
    *, db_path: str | Path | None = None, since: str | None = None
) -> dict[str, Any]:
    """Статистика QA: total, answered, unknown, answer_rate (доля ответов по базе)."""
    storage.ensure_db(db_path)
    params: list = []
    where = ""
    if since:
        where = "WHERE created_at >= ?"
        params.append(str(since))
    with storage.connect(db_path) as conn:
        row = conn.execute(
            f"SELECT COUNT(*) AS total, COALESCE(SUM(found), 0) AS answered "
            f"FROM qa_log {where}",
            params,
        ).fetchone()
    total = int(row["total"])
    answered = int(row["answered"])
    unknown = max(0, total - answered)
    return {
        "total": total,
        "answered": answered,
        "unknown": unknown,
        "answer_rate": round(answered / total, 3) if total else 0.0,
    }


def knowledge_health(*, db_path: str | Path | None = None) -> dict[str, Any]:
    """Здоровье базы знаний: сироты, дубли, устаревшее, связи."""
    items = knowledge.list_items(limit=100000, db_path=db_path)
    active = [item for item in items if item.status != knowledge.STATUS_ARCHIVED]
    queue = review.find_review_queue(items=items, db_path=db_path)
    relations = knowledge.list_relations(db_path=db_path)
    total = len(active)
    orphans = len(queue.orphans)
    duplicates = len(queue.duplicates)
    outdated = len(queue.outdated)
    return {
        "total": total,
        "orphans": orphans,
        "duplicates": duplicates,
        "outdated": outdated,
        "links": len(relations),
        "orphan_rate": round(orphans / total, 3) if total else 0.0,
        "duplicate_rate": round(duplicates / total, 3) if total else 0.0,
    }


def collect_metrics(*, db_path: str | Path | None = None) -> dict[str, Any]:
    return {
        "qa": qa_stats(db_path=db_path),
        "knowledge": knowledge_health(db_path=db_path),
    }


def format_metrics(metrics: dict[str, Any]) -> str:
    qa = metrics.get("qa") or {}
    health = metrics.get("knowledge") or {}
    rate_percent = round(float(qa.get("answer_rate", 0.0)) * 100, 1)
    lines = [
        "📈 Метрики качества",
        "🗣 Ответы по базе (QA):",
        f"  • вопросов: {qa.get('total', 0)}",
        f"  • отвечено по базе: {qa.get('answered', 0)} "
        f"(доля ответов {rate_percent}%)",
        f"  • «не знаю»: {qa.get('unknown', 0)}",
        f"📚 Знания (активных {health.get('total', 0)}):",
        f"  • сирот: {health.get('orphans', 0)} "
        f"(доля {round(float(health.get('orphan_rate', 0.0)) * 100, 1)}%)",
        f"  • дублей: {health.get('duplicates', 0)}",
        f"  • устаревшего: {health.get('outdated', 0)}",
        f"  • связей: {health.get('links', 0)}",
    ]
    return "\n".join(lines)


def build_metrics_text(*, db_path: str | Path | None = None) -> str:
    return format_metrics(collect_metrics(db_path=db_path))
