"""Автономный «Дворник» (Version 2): перенос просрочки и архивация.

С этапа 4.2 перенос просрочки защищён от бесконечного rollover:
- задачу нельзя перенести дважды в один день;
- не более MAX_ROLLOVERS (3) автоматических переносов на задачу; дальше она
  остаётся просроченной и «Дворник» её пропускает (core/rollover.py).
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

import config
from core import rollover
from services import notion

logger = logging.getLogger(__name__)


def run_janitor() -> str:
    logger.info("Дворник: начинаю обход")

    now_utc = datetime.now(timezone.utc)
    today_str = config.today_str()
    cutoff_date = (now_utc - timedelta(days=7)).isoformat().replace("+00:00", "Z")

    # --- 1. ПЕРЕНОС ПРОСРОЧКИ (с защитой от бесконечного rollover) ---
    overdue_tasks = notion.get_overdue_tasks(today_str)
    overdue_count = 0
    skipped_count = 0
    for task in overdue_tasks:
        page_id = task["id"]
        try:
            allowed, reason = rollover.can_rollover(page_id, today_str)
        except Exception:  # noqa: BLE001 — при сбое БД не рискуем бесконечным переносом
            logger.exception("Дворник: не удалось проверить состояние переноса %s", page_id)
            skipped_count += 1
            continue
        if not allowed:
            skipped_count += 1
            logger.info("Дворник: задача %s не перенесена — %s", page_id, reason)
            continue
        tags = list(task.get("tags") or [])
        if "🔥 Просрочено" not in tags:
            tags.append("🔥 Просрочено")
        if notion.update_task_overdue(page_id, today_str, tags):
            try:
                rollover.record_rollover(page_id, today_str)
            except Exception:  # noqa: BLE001 — перенос уже сделан, фиксируем в логе
                logger.exception("Дворник: не удалось записать перенос %s", page_id)
            overdue_count += 1

    # --- 2. АРХИВАЦИЯ СТАРЫХ ЗАДАЧ ---
    archive_tasks = notion.get_tasks_to_archive(cutoff_date)
    archive_count = 0
    for task in archive_tasks:
        if notion.update_status(task["id"], "Archived", exact_status=True):
            archive_count += 1

    result_msg = (
        "🧹 **Дворник закончил обход:**\n"
        f"🔥 Перенесено на сегодня: {overdue_count}\n"
        f"📦 Отправлено в архив: {archive_count}"
    )
    if skipped_count:
        result_msg += f"\n⏸ Пропущено (уже сегодня / лимит переносов): {skipped_count}"
    logger.info(
        "Дворник завершил обход: перенесено %d, пропущено %d, в архив %d",
        overdue_count, skipped_count, archive_count,
    )
    return result_msg
