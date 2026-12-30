"""KomovSecretarBot Version 2 — личный голосовой/текстовый помощник.

Точка входа: логирование -> проверка конфигурации -> проверка схемы Notion ->
планировщик -> keep-alive -> polling.
См. Version2/PLAN.md — журнал и чек-лист.
"""
from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime, timedelta
from threading import Thread

import requests
from apscheduler.schedulers.background import BackgroundScheduler
from flask import Flask, jsonify, request
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
    Update,
)
from telegram.error import BadRequest
from telegram.ext import (
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

import config
from agents import analyst, janitor
from core import (
    dashboard,
    digests,
    entities,
    finder,
    inbox,
    metrics,
    operations,
    projects,
    qa,
    recent,
    recurrences,
    reminders,
    review,
    search_sync,
    task_search,
    triage,
)
from core import vocabulary as vocabulary_module
from services import llm, notion, voice
from services.logging_setup import setup_logging

logger = logging.getLogger(__name__)

# --- СЕРВЕР (keep-alive для бесплатных хостингов) ---
app = Flask(__name__)


@app.route("/")
def home():
    return "I am alive"


@app.route("/dashboard")
def dashboard_view():
    """Админ-дашборд (этап 4.5). Если задан DASHBOARD_TOKEN — нужен ?token=..."""
    token = config.DASHBOARD_TOKEN
    if token and request.args.get("token") != token:
        return "Forbidden", 403
    try:
        return dashboard.build_dashboard_html()
    except Exception:  # noqa: BLE001
        logger.exception("Дашборд: не удалось собрать HTML")
        return "Ошибка дашборда — детали в логах", 500


@app.route("/metrics")
def metrics_view():
    """Метрики качества в JSON (этап 4.6). Тот же DASHBOARD_TOKEN, если задан."""
    token = config.DASHBOARD_TOKEN
    if token and request.args.get("token") != token:
        return jsonify({"error": "forbidden"}), 403
    try:
        return jsonify(metrics.collect_metrics())
    except Exception:  # noqa: BLE001
        logger.exception("Метрики: не удалось собрать JSON")
        return jsonify({"error": "internal"}), 500


def run_http():
    app.run(host="0.0.0.0", port=8080)


def keep_alive():
    Thread(target=run_http, daemon=True).start()


# --- ДОСТУП (fail-closed) ---
def is_allowed(update: Update) -> bool:
    """Пускать только владельца. Если ALLOWED_USER_ID не задан — не пускать никого."""
    if not config.ALLOWED_USER_ID:
        return False
    user = update.effective_user
    return user is not None and str(user.id) == str(config.ALLOWED_USER_ID).strip()


def _is_allowed_or_log(update: Update) -> bool:
    if is_allowed(update):
        return True
    user = update.effective_user
    logger.info(
        "Отклонено сообщение: user=%s (ALLOWED_USER_ID %s)",
        user.id if user else "?",
        "задан" if config.ALLOWED_USER_ID else "не задан",
    )
    return False


# --- ИНТЕРФЕЙС ---
def get_main_keyboard():
    keyboard = [
        [KeyboardButton("🧹 Дворник"), KeyboardButton("🧠 Аналитик")],
        [KeyboardButton("💡 Сироты"), KeyboardButton("📁 Проекты")],
    ]
    return ReplyKeyboardMarkup(keyboard, resize_keyboard=True, is_persistent=True)


async def post_init(application):
    """Меню команд со слэшем при запуске бота."""
    await application.bot.set_my_commands([
        ("clean", "🧹 Запустить Дворника"),
        ("analyze", "🧠 Запустить Аналитика"),
        ("orphans", "💡 Показать идеи-сироты"),
        ("projects", "📁 Обзор проектов"),
        ("project", "📁 Карточка проекта"),
        ("remind", "⏰ Создать напоминание"),
        ("reminders", "⏰ Активные напоминания"),
        ("digest", "☀️ Утренний дайджест"),
        ("week", "📊 Недельный обзор"),
        ("stats", "📊 Статистика"),
        ("entities", "👥 Сущности (люди, компании)"),
        ("entity", "👤 Карточка сущности"),
        ("graph", "🕸 Граф связей"),
        ("dashboard", "📊 Дашборд"),
        ("metrics", "📈 Метрики качества"),
        ("recent", "🕒 Последние события"),
        ("find", "🔍 Поиск по задачам и знаниям"),
        ("review", "🔎 Очередь обзора знаний"),
        ("vocab", "📚 Словарь категорий/тегов/связей"),
        ("undo", "↩️ Отменить последнюю запись"),
    ])


# --- ТИХИЕ УВЕДОМЛЕНИЯ ---
def send_silent_notification(text: str) -> bool:
    """Отправляет сообщение без звука напрямую через Bot API. True — доставлено."""
    if not config.ALLOWED_USER_ID or not config.TELEGRAM_TOKEN:
        logger.warning("Уведомление не отправлено: ALLOWED_USER_ID или TELEGRAM_TOKEN не задан")
        return False
    url = f"https://api.telegram.org/bot{config.TELEGRAM_TOKEN}/sendMessage"
    payload = {
        "chat_id": config.ALLOWED_USER_ID,
        "text": text,
        "parse_mode": "Markdown",
        "disable_notification": True,
    }
    try:
        response = requests.post(url, json=payload, timeout=30)
    except requests.RequestException:
        logger.exception("Telegram sendMessage: сетевая ошибка")
        return False
    if response.status_code == 200:
        return True
    logger.warning("Telegram sendMessage вернул %s: %s", response.status_code, response.text[:300])
    # Повтор без parse_mode: неэкранированный Markdown не должен ронять доставку.
    payload.pop("parse_mode", None)
    try:
        response = requests.post(url, json=payload, timeout=30)
        if response.status_code != 200:
            logger.error(
                "Telegram sendMessage: повтор не удался (%s): %s",
                response.status_code, response.text[:300],
            )
            return False
    except requests.RequestException:
        logger.exception("Telegram sendMessage: повторная сетевая ошибка")
        return False
    return True


def scheduled_janitor_job():
    try:
        res = janitor.run_janitor()
        send_silent_notification(res)
    except Exception:  # noqa: BLE001 — фоновая задача не должна ронять планировщик
        logger.exception("Плановый «Дворник» упал")
        send_silent_notification("⚠️ Дворник не смог отработать — детали в логах.")


def scheduled_analyst_job():
    try:
        res = analyst.run_analyst()
        send_silent_notification(res)
    except Exception:  # noqa: BLE001
        logger.exception("Плановый «Аналитик» упал")
        send_silent_notification("⚠️ Аналитик не смог отработать — детали в логах.")


def scheduled_index_sync_job():
    """Синхронизация поискового индекса с Notion (этап 2.1)."""
    try:
        results = search_sync.sync_all()
    except Exception:  # noqa: BLE001
        logger.exception("Плановая синхронизация поискового индекса упала")
        send_silent_notification(
            "⚠️ Синхронизация поискового индекса не удалась — детали в логах."
        )
        return
    report = search_sync.format_report(results)
    if any(not result.ok for result in results):
        logger.warning("Синхронизация индекса с ошибками: %s", report)
    else:
        logger.info("Синхронизация индекса: %s", report)


def scheduled_reminders_job():
    """Отправка наступивших напоминаний (этап 4.2)."""
    try:
        sent = reminders.run_reminders_job(send_silent_notification)
    except Exception:  # noqa: BLE001
        logger.exception("Плановые напоминания упали")
        return
    if sent:
        logger.info("Напоминания: отправлено %d", len(sent))


def scheduled_morning_digest_job():
    """Утренний дайджест (этап 4.3)."""
    try:
        text = digests.build_morning_digest()
    except Exception:  # noqa: BLE001
        logger.exception("Утренний дайджест упал")
        return
    send_silent_notification(text)


def scheduled_weekly_digest_job():
    """Недельный обзор (этап 4.3)."""
    try:
        text = digests.build_weekly_digest()
    except Exception:  # noqa: BLE001
        logger.exception("Недельный дайджест упал")
        return
    send_silent_notification(text)


def scheduled_recurrences_job():
    """Повторяющиеся задачи: создание очередных копий без бесконечного rollover (4.2)."""
    try:
        report = recurrences.run_recurrence_job()
    except Exception:  # noqa: BLE001
        logger.exception("Планировщик повторов упал")
        send_silent_notification(
            "⚠️ Планировщик повторов не смог отработать — детали в логах."
        )
        return
    if report.created or report.errors:
        logger.info(
            "Повторы: проверено %d, создано %d, пропущено %d, ошибок %d",
            report.checked, report.created, report.skipped, report.errors,
        )


# --- ХЕЛПЕРЫ ОТПРАВКИ ---
async def _send(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    text: str,
    *,
    parse_mode=None,
    reply_markup=None,
):
    try:
        return await context.bot.send_message(
            chat_id=chat_id, text=text, parse_mode=parse_mode, reply_markup=reply_markup
        )
    except BadRequest as exc:
        logger.warning("send_message: ошибка разметки (%s) — повтор обычным текстом", exc)
        return await context.bot.send_message(chat_id=chat_id, text=text, reply_markup=reply_markup)


async def _edit(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    message_id: int,
    text: str,
    *,
    parse_mode="Markdown",
    reply_markup=None,
):
    try:
        await context.bot.edit_message_text(
            chat_id=chat_id,
            message_id=message_id,
            text=text,
            parse_mode=parse_mode,
            reply_markup=reply_markup,
        )
        return
    except BadRequest as exc:
        if "not modified" in str(exc).lower():
            return
        logger.warning("edit_message_text: Markdown не прошёл (%s) — повтор обычным текстом", exc)
    except Exception:  # noqa: BLE001
        logger.exception("edit_message_text: не удалось отредактировать сообщение")
        return
    try:
        await context.bot.edit_message_text(
            chat_id=chat_id, message_id=message_id, text=text, reply_markup=reply_markup
        )
    except Exception:  # noqa: BLE001
        logger.exception("edit_message_text: повторная попытка не удалась")


# --- КАРТОЧКА ОПЕРАЦИИ И ОТМЕНА (1.3) ---
def _short_title(title: str, limit: int = 30) -> str:
    title = (title or "").strip()
    if len(title) <= limit:
        return title
    return title[: limit - 1] + "…"


def _build_card_keyboard(
    open_buttons: list[tuple[str, str]], op_id: str
) -> InlineKeyboardMarkup:
    """Карточка «что создано»: кнопки «Открыть» (URL) и «Отменить» (callback)."""
    rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton(label, url=url)] for label, url in open_buttons if url
    ]
    rows.append([InlineKeyboardButton("↩️ Отменить", callback_data=f"undo:{op_id}")])
    return InlineKeyboardMarkup(rows)


async def _perform_undo(op) -> tuple[bool, str]:
    """Отменяет операцию из журнала. Возвращает (успех, текст для пользователя)."""
    if op.kind == operations.KIND_CREATE_TASKS:
        page_ids = [
            item.get("page_id")
            for item in op.payload.get("items", [])
            if item.get("page_id")
        ]
        if not page_ids:
            await asyncio.to_thread(operations.mark_undone, op.id)
            return True, "↩️ Отменено (нечего убирать)."
        failed = 0
        for page_id in page_ids:
            try:
                await asyncio.to_thread(notion.archive_page, page_id)
            except notion.NotionAPIError as exc:
                if exc.status_code == 404:
                    # Страницы уже нет — считаем её убранной.
                    continue
                logger.exception("Undo: не удалось архивировать страницу %s", page_id)
                failed += 1
            except Exception:  # noqa: BLE001
                logger.exception("Undo: не удалось архивировать страницу %s", page_id)
                failed += 1
        if failed:
            return (
                False,
                f"⚠️ Не удалось убрать {failed} из {len(page_ids)} записей — попробуйте ещё раз.",
            )
        await asyncio.to_thread(operations.mark_undone, op.id)
        return True, f"↩️ Отменено: убрано записей — {len(page_ids)}."

    if op.kind == operations.KIND_UPDATE_STATUS:
        page_id = op.payload.get("page_id")
        previous = op.payload.get("previous_status")
        if not page_id or not previous or previous == "Unknown":
            return (
                False,
                "⚠️ Не удалось определить предыдущее состояние — поправьте вручную в Notion.",
            )
        try:
            await asyncio.to_thread(notion.update_status, page_id, previous, True)
        except Exception:  # noqa: BLE001
            logger.exception("Undo: не удалось вернуть статус %s", previous)
            return False, "⚠️ Не удалось вернуть статус — попробуйте ещё раз."
        await asyncio.to_thread(operations.mark_undone, op.id)
        return True, f"↩️ Статус возвращён: {previous}."

    return False, "🤷 Неизвестный тип операции — отменить нельзя."


# --- TRIAGE (1.4): запись и уточняющие вопросы ---
async def _write_triage_item(item: triage.TriageItem) -> dict:
    """Создаёт запись в Notion по провалидированной заявке triage."""
    page = await asyncio.to_thread(
        notion.create_task,
        item.title,
        item.category,
        item.date,
        item.details,
        list(item.tags),
        item.isolated,
        project=item.project,
    )
    if item.project:
        try:
            await asyncio.to_thread(projects.ensure_project, item.project)
        except Exception:  # noqa: BLE001 — проект зарегистрируется при синхронизации
            logger.exception("Проекты: не удалось зарегистрировать проект %r", item.project)
    if item.remind_at:
        try:
            await asyncio.to_thread(
                reminders.add_reminder,
                item.title,
                item.remind_at,
                page_id=page.get("id"),
            )
        except Exception:  # noqa: BLE001 — задача уже создана
            logger.exception("Напоминания: не удалось сохранить для %r", item.title)
    if item.recurrence:
        try:
            await asyncio.to_thread(
                recurrences.create_recurrence,
                item.title,
                item.recurrence,
                start_date=item.date,
                details=item.details,
                category=item.category,
                tags=list(item.tags),
                project=item.project,
                source_page_id=page.get("id"),
            )
        except Exception:  # noqa: BLE001 — задача уже создана
            logger.exception("Повторы: не удалось зарегистрировать повтор для %r", item.title)
    return {
        "page_id": page.get("id"),
        "title": item.title,
        "url": page.get("url"),
    }


def _build_clarify_keyboard(pending_id: str) -> InlineKeyboardMarkup:
    buttons = [
        InlineKeyboardButton(
            triage.KIND_LABELS_RU[kind],
            callback_data=f"triage:{pending_id}:{kind}",
        )
        for kind in triage.ALL_KINDS
    ]
    rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
    return InlineKeyboardMarkup(rows)


async def _send_clarifying_question(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, pending: triage.PendingTriage
) -> None:
    title = pending.item.get("title") or pending.item.get("summary") or ""
    await _send(
        context,
        chat_id,
        f"❓ Не уверен, что это. Как записать?\n«{_short_title(title)}»",
        reply_markup=_build_clarify_keyboard(pending.id),
    )


# --- ОБРАБОТЧИКИ КОМАНД ---
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_allowed_or_log(update):
        return
    await _send(
        context,
        update.effective_chat.id,
        "Бот Version 2 готов к работе!",
        reply_markup=get_main_keyboard(),
    )


async def cmd_clean(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_allowed_or_log(update):
        return
    chat_id = update.effective_chat.id
    await _send(context, chat_id, "Вызываю Дворника... 🧹")
    try:
        result = await asyncio.to_thread(janitor.run_janitor)
    except Exception as exc:  # noqa: BLE001
        logger.exception("Дворник: ошибка при ручном запуске")
        await _send(context, chat_id, f"⚠️ Дворник упал: {exc}")
        return
    await _send(context, chat_id, result, parse_mode="Markdown")


async def cmd_analyze(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_allowed_or_log(update):
        return
    chat_id = update.effective_chat.id
    await _send(context, chat_id, "Запускаю Аналитика... 🧠")
    try:
        result = await asyncio.to_thread(analyst.run_analyst)
    except Exception as exc:  # noqa: BLE001
        logger.exception("Аналитик: ошибка при ручном запуске")
        await _send(context, chat_id, f"⚠️ Аналитик упал: {exc}")
        return
    await _send(context, chat_id, result, parse_mode="Markdown")


async def cmd_orphans(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_allowed_or_log(update):
        return
    chat_id = update.effective_chat.id
    await _send(context, chat_id, "🔍 Ищу одинокие идеи...")
    try:
        orphans = await asyncio.to_thread(notion.get_orphan_ideas)
    except Exception as exc:  # noqa: BLE001
        logger.exception("Сироты: ошибка чтения из Notion")
        await _send(context, chat_id, f"⚠️ Notion недоступен: {exc}")
        return
    if not orphans:
        await _send(context, chat_id, "Сирот нет. Все идеи пристроены!")
        return
    msg = "💡 **Необработанные идеи-сироты:**\n"
    for i, item in enumerate(orphans, 1):
        msg += f"{i}. [{item['title']}]({item['url']})\n"
    await _send(context, chat_id, msg, parse_mode="Markdown")


# --- МЕТРИКИ (4.6) ---
async def cmd_metrics(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Команда /metrics: доля ответов по базе, сироты, дубли, устаревшее."""
    if not _is_allowed_or_log(update):
        return
    chat_id = update.effective_chat.id
    try:
        text = await asyncio.to_thread(metrics.build_metrics_text)
    except Exception:  # noqa: BLE001
        logger.exception("Метрики: не удалось собрать")
        await _send(context, chat_id, "⚠️ Не удалось собрать метрики — детали в логах.")
        return
    await _send(context, chat_id, text)


# --- АДМИН-ПОВЕРХНОСТЬ (4.5) ---
async def cmd_dashboard(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Команда /dashboard: компактная сводка (веб-версия — Flask /dashboard)."""
    if not _is_allowed_or_log(update):
        return
    chat_id = update.effective_chat.id
    try:
        text = await asyncio.to_thread(dashboard.build_dashboard_text)
    except Exception:  # noqa: BLE001
        logger.exception("Дашборд: не удалось собрать сводку")
        await _send(context, chat_id, "⚠️ Не удалось собрать дашборд — детали в логах.")
        return
    await _send(context, chat_id, text)


async def cmd_recent(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Команда /recent [N]: последние события из всех слоёв."""
    if not _is_allowed_or_log(update):
        return
    chat_id = update.effective_chat.id
    args = list(getattr(context, "args", None) or [])
    limit = 10
    if args:
        try:
            limit = max(1, min(50, int(str(args[0]).strip())))
        except ValueError:
            await _send(context, chat_id, "Использование: /recent [N] (1–50)")
            return
    try:
        entries = await asyncio.to_thread(recent.collect_recent, limit=limit)
    except Exception:  # noqa: BLE001
        logger.exception("Recent: не удалось собрать ленту")
        await _send(
            context, chat_id, "⚠️ Не удалось получить последние события — детали в логах."
        )
        return
    await _send(context, chat_id, recent.format_recent(entries))


async def cmd_find(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Команда /find <запрос>: поиск по задачам и знаниям."""
    if not _is_allowed_or_log(update):
        return
    chat_id = update.effective_chat.id
    args = list(getattr(context, "args", None) or [])
    query = " ".join(str(part) for part in args).strip()
    if not query:
        await _send(context, chat_id, "Использование: /find <запрос>")
        return
    try:
        results = await asyncio.to_thread(finder.find_all, query)
    except Exception:  # noqa: BLE001
        logger.exception("Find: ошибка поиска")
        await _send(context, chat_id, "⚠️ Ошибка поиска — детали в логах.")
        return
    await _send(context, chat_id, finder.format_find_results(query, results))


# --- СУЩНОСТИ И ГРАФ (4.4) ---
async def cmd_entities(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Команда /entities: люди и компании из задач и знаний."""
    if not _is_allowed_or_log(update):
        return
    chat_id = update.effective_chat.id
    try:
        await asyncio.to_thread(entities.sync_from_index)
        items = await asyncio.to_thread(entities.list_entities)
        counts = await asyncio.to_thread(entities.mention_counts)
    except Exception:  # noqa: BLE001
        logger.exception("Сущности: не удалось получить список")
        await _send(context, chat_id, "⚠️ Не удалось получить сущности — детали в логах.")
        return
    await _send(context, chat_id, entities.format_entities_list(items, counts))


async def cmd_entity(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Команда /entity <имя>: карточка сущности с упоминаниями и связями."""
    if not _is_allowed_or_log(update):
        return
    chat_id = update.effective_chat.id
    args = list(getattr(context, "args", None) or [])
    name = " ".join(str(part) for part in args).strip()
    if not name:
        await _send(context, chat_id, "Использование: /entity <имя>")
        return
    try:
        await asyncio.to_thread(entities.sync_from_index)
        entity = await asyncio.to_thread(entities.get_entity, name)
        if entity is None:
            await _send(context, chat_id, f"🤷 Сущность «{name}» не найдена.")
            return
        mentions = await asyncio.to_thread(entities.mentions_for_entity, entity.id)
        co = await asyncio.to_thread(entities.co_mentioned, entity.id)
    except Exception:  # noqa: BLE001
        logger.exception("Сущности: не удалось получить карточку")
        await _send(
            context, chat_id, "⚠️ Не удалось получить карточку сущности — детали в логах."
        )
        return
    await _send(context, chat_id, entities.format_entity_card(entity, mentions, co))


async def cmd_graph(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Команда /graph: сводка графа связей (сущности, задачи, знания)."""
    if not _is_allowed_or_log(update):
        return
    chat_id = update.effective_chat.id
    try:
        await asyncio.to_thread(entities.sync_from_index)
        graph = await asyncio.to_thread(entities.build_graph)
    except Exception:  # noqa: BLE001
        logger.exception("Сущности: не удалось построить граф")
        await _send(context, chat_id, "⚠️ Не удалось построить граф связей — детали в логах.")
        return
    await _send(context, chat_id, entities.format_graph_summary(graph))


# --- ДАЙДЖЕСТЫ И СТАТИСТИКА (4.3) ---
async def cmd_digest(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Команда /digest: утренний дайджест."""
    if not _is_allowed_or_log(update):
        return
    chat_id = update.effective_chat.id
    try:
        text = await asyncio.to_thread(digests.build_morning_digest)
    except Exception:  # noqa: BLE001
        logger.exception("Дайджест: не удалось собрать утренний дайджест")
        await _send(context, chat_id, "⚠️ Не удалось собрать дайджест — детали в логах.")
        return
    await _send(context, chat_id, text)


async def cmd_week(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Команда /week: недельный обзор."""
    if not _is_allowed_or_log(update):
        return
    chat_id = update.effective_chat.id
    try:
        text = await asyncio.to_thread(digests.build_weekly_digest)
    except Exception:  # noqa: BLE001
        logger.exception("Дайджест: не удалось собрать недельный обзор")
        await _send(context, chat_id, "⚠️ Не удалось собрать недельный обзор — детали в логах.")
        return
    await _send(context, chat_id, text)


async def cmd_stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Команда /stats: сводная статистика."""
    if not _is_allowed_or_log(update):
        return
    chat_id = update.effective_chat.id
    try:
        text = await asyncio.to_thread(digests.build_stats)
    except Exception:  # noqa: BLE001
        logger.exception("Статистика: не удалось собрать статистику")
        await _send(context, chat_id, "⚠️ Не удалось собрать статистику — детали в логах.")
        return
    await _send(context, chat_id, text)


# --- НАПОМИНАНИЯ (4.2) ---
_TIME_RE = re.compile(r"^\d{1,2}:\d{2}(:\d{2})?$")


async def cmd_remind(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Команда /remind <дата> <время> <текст> или /remind <датаTвремя> <текст>."""
    if not _is_allowed_or_log(update):
        return
    chat_id = update.effective_chat.id
    args = list(getattr(context, "args", None) or [])
    if len(args) < 2:
        await _send(context, chat_id, reminders.REMIND_HELP)
        return
    if len(args) >= 3 and _TIME_RE.match(str(args[1]).strip()):
        when_raw = f"{args[0]}T{args[1]}"
        text = " ".join(str(part) for part in args[2:]).strip()
    else:
        when_raw = str(args[0])
        text = " ".join(str(part) for part in args[1:]).strip()
    try:
        reminder = await asyncio.to_thread(reminders.add_reminder, text, when_raw)
    except ValueError as exc:
        await _send(context, chat_id, f"⚠️ {exc}\n\n{reminders.REMIND_HELP}")
        return
    except Exception:  # noqa: BLE001
        logger.exception("Напоминания: не удалось создать напоминание")
        await _send(context, chat_id, "⚠️ Не удалось создать напоминание — детали в логах.")
        return
    await _send(
        context,
        chat_id,
        f"⏰ Напоминание создано на {reminders.format_remind_at(reminder.remind_at)}: {reminder.text}",
    )


async def cmd_reminders(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Команда /reminders: активные (pending) напоминания."""
    if not _is_allowed_or_log(update):
        return
    chat_id = update.effective_chat.id
    try:
        pending = await asyncio.to_thread(
            reminders.list_reminders, status=reminders.STATUS_PENDING
        )
    except Exception:  # noqa: BLE001
        logger.exception("Напоминания: не удалось получить список")
        await _send(context, chat_id, "⚠️ Не удалось получить напоминания — детали в логах.")
        return
    await _send(context, chat_id, reminders.format_reminders_list(pending))


# --- ПРОЕКТЫ (4.1) ---
async def cmd_projects(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Команда /projects: обзор проектов; /projects add <название> — создать проект."""
    if not _is_allowed_or_log(update):
        return
    chat_id = update.effective_chat.id
    args = list(getattr(context, "args", None) or [])
    if args and str(args[0]).strip().casefold() in ("add", "добавить", "создать"):
        if len(args) < 2:
            await _send(context, chat_id, "Использование: /projects add <название>")
            return
        name = " ".join(str(part) for part in args[1:]).strip()
        try:
            project = await asyncio.to_thread(projects.create_project, name)
        except ValueError as exc:
            await _send(context, chat_id, f"⚠️ {exc}")
            return
        except Exception:  # noqa: BLE001
            logger.exception("Проекты: не удалось создать проект")
            await _send(context, chat_id, "⚠️ Не удалось создать проект — детали в логах.")
            return
        await _send(context, chat_id, f"✅ Проект создан: {project.name}")
        return
    try:
        summaries = await asyncio.to_thread(projects.list_summaries)
    except Exception:  # noqa: BLE001
        logger.exception("Проекты: не удалось получить обзор")
        await _send(
            context, chat_id, "⚠️ Не удалось получить обзор проектов — детали в логах."
        )
        return
    await _send(context, chat_id, projects.format_projects_list(summaries))


async def cmd_project(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Команда /project <название>: карточка проекта."""
    if not _is_allowed_or_log(update):
        return
    chat_id = update.effective_chat.id
    args = list(getattr(context, "args", None) or [])
    name = " ".join(str(part) for part in args).strip()
    if not name:
        await _send(context, chat_id, "Использование: /project <название>")
        return
    try:
        overview = await asyncio.to_thread(projects.get_overview, name)
    except Exception:  # noqa: BLE001
        logger.exception("Проекты: не удалось получить карточку проекта")
        await _send(
            context, chat_id, "⚠️ Не удалось получить карточку проекта — детали в логах."
        )
        return
    if overview is None:
        await _send(context, chat_id, f"🤷 Проект «{name}» не найден.")
        return
    await _send(context, chat_id, projects.format_project_card(overview))


# --- ОЧЕРЕДЬ ОБЗОРА (3.6) ---
REVIEW_MAX_PER_CATEGORY = 5


def _build_review_keyboard(issue: review.ReviewIssue) -> InlineKeyboardMarkup:
    """Кнопки карточки обзора: связать / объединить / архивировать."""
    if issue.kind == review.KIND_DUPLICATE:
        link_id = issue.page_id
        merge_id = issue.related_page_id or issue.page_id
        archive_id = issue.related_page_id or issue.page_id
    else:
        link_id = merge_id = archive_id = issue.page_id
    row = [
        InlineKeyboardButton("🔗 Связать", callback_data=f"review:link:{link_id}"),
        InlineKeyboardButton("🔀 Объединить", callback_data=f"review:merge:{merge_id}"),
        InlineKeyboardButton("🗄 Архивировать", callback_data=f"review:archive:{archive_id}"),
    ]
    return InlineKeyboardMarkup([row])


async def cmd_review(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Команда /review: очередь обзора — дубли, сироты, устаревшее (этап 3.6)."""
    if not _is_allowed_or_log(update):
        return
    chat_id = update.effective_chat.id
    await _send(context, chat_id, "🔎 Собираю очередь обзора...")
    try:
        queue = await asyncio.to_thread(review.find_review_queue)
    except Exception as exc:  # noqa: BLE001
        logger.exception("Обзор: не удалось собрать очередь")
        await _send(context, chat_id, f"⚠️ Не удалось собрать очередь обзора: {exc}")
        return
    if queue.total == 0:
        await _send(
            context, chat_id, "✅ Очередь обзора пуста: сирот, дублей и устаревшего нет."
        )
        return
    await _send(context, chat_id, review.format_review_summary(queue))
    for issue in review.iter_issues(queue, limit_per_category=REVIEW_MAX_PER_CATEGORY):
        await _send(
            context,
            chat_id,
            review.format_issue(issue),
            parse_mode="Markdown",
            reply_markup=_build_review_keyboard(issue),
        )


async def handle_review_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not _is_allowed_or_log(update):
        try:
            await query.answer()
        except Exception:  # noqa: BLE001
            pass
        return
    parts = (query.data or "").split(":")
    if len(parts) != 3 or parts[0] != "review" or not parts[1] or not parts[2]:
        await query.answer("Некорректная кнопка", show_alert=True)
        return
    _, action, page_id = parts

    async def _replace_card(text: str) -> None:
        if getattr(query, "message", None) is None:
            return
        try:
            await query.edit_message_text(text=text)
        except Exception:  # noqa: BLE001
            logger.exception("Обзор: не удалось обновить карточку")

    if action == "link":
        vocabulary = await asyncio.to_thread(vocabulary_module.load_vocabulary)
        try:
            result = await asyncio.to_thread(
                review.link_item, page_id, vocabulary=vocabulary
            )
        except Exception:  # noqa: BLE001
            logger.exception("Обзор: не удалось связать %s", page_id)
            await query.answer("Не удалось связать — детали в логах", show_alert=True)
            return
        if result.added:
            await query.answer(f"Связано: {len(result.added)}")
            await _replace_card(f"🔗 Добавлено связей: {len(result.added)}")
        else:
            await query.answer(
                "Связи не найдены: нет кандидатов или LLM не подтвердил", show_alert=True
            )
        return

    if action == "merge":
        try:
            outcome = await asyncio.to_thread(review.merge_with_best_duplicate, page_id)
        except review.ReviewError as exc:
            await query.answer(str(exc), show_alert=True)
            return
        except Exception:  # noqa: BLE001
            logger.exception("Обзор: не удалось объединить %s", page_id)
            await query.answer("Не удалось объединить — детали в логах", show_alert=True)
            return
        await query.answer("Объединено")
        await _replace_card(
            f"🔀 Объединено: «{outcome.title}» "
            f"(дубль «{outcome.duplicate_title}» архивирован)"
        )
        return

    if action == "archive":
        try:
            archived = await asyncio.to_thread(review.archive_item, page_id)
        except Exception:  # noqa: BLE001
            logger.exception("Обзор: не удалось архивировать %s", page_id)
            await query.answer(
                "Не удалось архивировать — детали в логах", show_alert=True
            )
            return
        if not archived:
            await query.answer("Знание не найдено или уже в архиве", show_alert=True)
            return
        await query.answer("Архивировано")
        await _replace_card("🗄 Знание архивировано.")
        return

    await query.answer("Неизвестное действие", show_alert=True)


async def cmd_vocab(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Админ-команда /vocab: показать словарь и добавить/удалить значения (этап 3.2)."""
    if not _is_allowed_or_log(update):
        return
    chat_id = update.effective_chat.id
    args = list(getattr(context, "args", None) or [])
    if not args or str(args[0]).strip().casefold() in ("show", "list", "показать"):
        vocabulary = await asyncio.to_thread(vocabulary_module.load_vocabulary)
        await _send(context, chat_id, vocabulary_module.format_vocabulary(vocabulary))
        await _send(context, chat_id, vocabulary_module.VOCAB_HELP)
        return

    action = str(args[0]).strip().casefold()
    add_actions = ("add", "добавить")
    remove_actions = ("remove", "удалить", "убрать", "del", "delete")
    if action in add_actions or action in remove_actions:
        if len(args) < 3:
            await _send(context, chat_id, vocabulary_module.VOCAB_HELP)
            return
        section = args[1]
        value = " ".join(str(part) for part in args[2:]).strip()
        try:
            vocabulary = await asyncio.to_thread(vocabulary_module.load_vocabulary)
            if action in add_actions:
                updated = await asyncio.to_thread(
                    vocabulary_module.add_entry, vocabulary, section, value
                )
                done_text = f"✅ Добавлено в словарь: {value}"
            else:
                updated = await asyncio.to_thread(
                    vocabulary_module.remove_entry, vocabulary, section, value
                )
                done_text = f"🗑 Удалено из словаря: {value}"
            await asyncio.to_thread(vocabulary_module.save_vocabulary, updated)
        except ValueError as exc:
            await _send(context, chat_id, f"⚠️ {exc}")
            return
        except Exception:  # noqa: BLE001
            logger.exception("Словарь: не удалось сохранить изменения")
            await _send(context, chat_id, "⚠️ Не удалось сохранить словарь — детали в логах.")
            return
        await _send(
            context,
            chat_id,
            f"{done_text}\n\n{vocabulary_module.format_vocabulary(updated)}",
        )
        return

    await _send(context, chat_id, vocabulary_module.VOCAB_HELP)


def _operation_title(op) -> str:
    payload = op.payload if isinstance(op.payload, dict) else {}
    items = payload.get("items")
    if isinstance(items, list) and items:
        titles = [
            str(item.get("title") or "").strip()
            for item in items
            if isinstance(item, dict) and str(item.get("title") or "").strip()
        ]
        if titles:
            return ", ".join(titles[:3])
    return str(payload.get("title") or op.kind)


async def cmd_undo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Команда /undo: отменить последнюю операцию; /undo N — N-ю; /undo list — список."""
    if not _is_allowed_or_log(update):
        return
    chat_id = update.effective_chat.id
    args = list(getattr(context, "args", None) or [])
    if args and str(args[0]).strip().casefold() in ("list", "список", "история"):
        ops = await asyncio.to_thread(operations.list_operations, limit=10)
        active = [op for op in ops if op.status == operations.STATUS_DONE]
        if not active:
            await _send(context, chat_id, "↩️ Активных операций нет.")
            return
        lines = ["↩️ Последние операции (отменить: /undo N):"]
        for index, op in enumerate(active[:5], 1):
            lines.append(f"{index}. {op.kind}: {_operation_title(op)} — {op.created_at}")
        await _send(context, chat_id, "\n".join(lines))
        return
    if args:
        try:
            index = int(str(args[0]).strip())
        except ValueError:
            await _send(context, chat_id, "Использование: /undo [N | list]")
            return
        ops = await asyncio.to_thread(operations.list_operations, limit=50)
        active = [op for op in ops if op.status == operations.STATUS_DONE]
        if index < 1 or index > len(active):
            await _send(context, chat_id, f"🤷 Активной операции №{index} нет.")
            return
        op = active[index - 1]
    else:
        op = await asyncio.to_thread(operations.last_active_operation)
        if op is None:
            await _send(context, chat_id, "↩️ Отменять нечего: активных операций нет.")
            return
    _, text = await _perform_undo(op)
    await _send(context, chat_id, text)


async def handle_undo_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not _is_allowed_or_log(update):
        try:
            await query.answer()
        except Exception:  # noqa: BLE001
            pass
        return
    data = query.data or ""
    op_id = data.split(":", 1)[1] if data.startswith("undo:") else ""
    op = await asyncio.to_thread(operations.get_operation, op_id) if op_id else None
    if op is None:
        await query.answer("Операция не найдена", show_alert=True)
        return
    if op.status != operations.STATUS_DONE:
        await query.answer("Уже отменено")
        return
    ok, text = await _perform_undo(op)
    if ok:
        await query.answer("Отменено")
        if getattr(query, "message", None) is not None:
            try:
                await query.edit_message_text(text=text)
            except Exception:  # noqa: BLE001
                logger.exception("Undo: не удалось обновить карточку")
    else:
        await query.answer(text, show_alert=True)


async def handle_triage_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not _is_allowed_or_log(update):
        try:
            await query.answer()
        except Exception:  # noqa: BLE001
            pass
        return
    parts = (query.data or "").split(":")
    if len(parts) != 3 or parts[0] != "triage" or parts[2] not in triage.ALL_KINDS:
        await query.answer("Некорректная кнопка", show_alert=True)
        return
    _, pending_id, kind = parts
    pending = await asyncio.to_thread(triage.get_pending, pending_id)
    if pending is None:
        await query.answer("Запись не найдена", show_alert=True)
        return
    if pending.status != triage.STATUS_OPEN:
        await query.answer("Уже обработано")
        return

    vocabulary = vocabulary_module.load_vocabulary()
    item = triage.apply_kind(pending.item, kind, pending.raw_text, vocabulary)

    try:
        created_entry = await _write_triage_item(item)
    except notion.NotionAPIError as exc:
        logger.exception("Triage: не удалось создать запись")
        await query.answer(f"Notion: {exc.message}", show_alert=True)
        return
    except Exception:  # noqa: BLE001
        logger.exception("Triage: непредвиденная ошибка")
        await query.answer("Не удалось записать — детали в логах", show_alert=True)
        return

    await asyncio.to_thread(triage.resolve_pending, pending.id, kind)

    reply_markup = None
    try:
        op = await asyncio.to_thread(
            operations.log_operation,
            operations.KIND_CREATE_TASKS,
            {"items": [created_entry]},
        )
        open_buttons = [("🔗 Открыть", created_entry["url"])] if created_entry.get("url") else []
        reply_markup = _build_card_keyboard(open_buttons, op.id)
    except Exception:  # noqa: BLE001
        logger.exception("Triage: не удалось записать операцию в журнал")

    await query.answer("Записано")
    if getattr(query, "message", None) is not None:
        try:
            await query.edit_message_text(
                text=f"✅ {item.title} [{item.category}] ({triage.KIND_LABELS_RU[kind]})",
                reply_markup=reply_markup,
            )
        except Exception:  # noqa: BLE001
            logger.exception("Triage: не удалось обновить сообщение")


# --- ОБРАБОТКА ОТВЕТА LLM (общая для голоса и текста) ---
async def _handle_llm_response(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    message_id: int,
    full_text: str,
    resp: dict,
):
    intent = resp.get("intent")
    try:
        if intent == "save":
            raw_items = resp.get("items", []) or []
            vocabulary = vocabulary_module.load_vocabulary()
            triaged = triage.validate_items(raw_items, full_text, vocabulary)

            report = f"📝 **Текст:** {full_text}\n\n"
            if not triaged:
                report += "⚠️ Не удалось извлечь запись из сообщения.\n"
                await _edit(context, chat_id, message_id, report)
                return

            created: list[dict] = []
            pending_items: list[triage.PendingTriage] = []
            for item in triaged:
                if triage.needs_clarification(item):
                    try:
                        pending_items.append(
                            await asyncio.to_thread(triage.create_pending, item, full_text)
                        )
                    except Exception:  # noqa: BLE001
                        logger.exception("Triage: не удалось сохранить уточнение")
                        report += f"⚠️ {item.title}: не удалось задать уточняющий вопрос.\n"
                    continue
                try:
                    created_entry = await _write_triage_item(item)
                except notion.NotionAPIError as exc:
                    logger.exception("Не удалось создать задачу")
                    report += f"⚠️ {item.title}: ошибка записи ({exc.message})\n"
                    continue
                created.append(created_entry)
                iso_str = " 🚫 Изолировано" if item.isolated else ""
                report += f"✅ {item.title} [{item.category}]{iso_str}\n"

            reply_markup = None
            if created:
                open_buttons: list[tuple[str, str]] = []
                for created_item in created:
                    if not created_item.get("url"):
                        continue
                    label = "🔗 Открыть"
                    if len(created) > 1:
                        label = f"🔗 Открыть: {_short_title(created_item.get('title') or '')}"
                    open_buttons.append((label, created_item["url"]))
                try:
                    op = await asyncio.to_thread(
                        operations.log_operation,
                        operations.KIND_CREATE_TASKS,
                        {"items": created},
                    )
                    reply_markup = _build_card_keyboard(open_buttons, op.id)
                except Exception:  # noqa: BLE001
                    logger.exception("Не удалось записать операцию в журнал")

            if pending_items:
                report += (
                    f"\n❓ Нужно уточнить тип записей: {len(pending_items)} — вопросы ниже.\n"
                )

            await _edit(context, chat_id, message_id, report, reply_markup=reply_markup)

            for pending_item in pending_items:
                await _send_clarifying_question(context, chat_id, pending_item)

        elif intent == "search_calendar":
            tasks = await asyncio.to_thread(
                task_search.search_tasks,
                query=resp.get("query_text"),
                status=resp.get("status"),
                tags=resp.get("tags") or None,
                project=resp.get("project"),
                due_after=resp.get("due_after"),
                due_before=resp.get("due_before"),
                limit=20,
            )
            if not tasks:
                await _edit(context, chat_id, message_id, "📅 Планов нет.")
                return
            msg = "📅 **Планы:**\n"
            for task in tasks:
                d_str = (
                    datetime.strptime(task.due_date, "%Y-%m-%d").strftime("%d.%m")
                    if task.due_date
                    else ""
                )
                icon = "🔄" if task.status == task_search.STATUS_IN_PROGRESS else "✅"
                tail = f" ({d_str})" if d_str else ""
                msg += f"{icon} {task.title}{tail}\n"
            await _edit(context, chat_id, message_id, msg)

        elif intent == "search_knowledge":
            query = (resp.get("query_text") or full_text).strip()
            answer = await asyncio.to_thread(qa.answer_question, query)
            await _edit(context, chat_id, message_id, qa.format_answer(answer))

        elif intent == "update_status":
            changed = await asyncio.to_thread(
                notion.change_task_status, resp.get("target_task"), resp.get("new_status")
            )
            if not changed:
                await _edit(
                    context,
                    chat_id,
                    message_id,
                    f"🤷‍♂️ Не нашел задачу '{resp.get('target_task')}'.",
                )
                return
            open_buttons = [("🔗 Открыть", changed["url"])] if changed.get("url") else []
            reply_markup = None
            try:
                op = await asyncio.to_thread(
                    operations.log_operation,
                    operations.KIND_UPDATE_STATUS,
                    {
                        "page_id": changed["page_id"],
                        "previous_status": changed.get("previous_status"),
                        "new_status": changed.get("new_status"),
                    },
                )
                reply_markup = _build_card_keyboard(open_buttons, op.id)
            except Exception:  # noqa: BLE001
                logger.exception("Не удалось записать операцию в журнал")
            await _edit(
                context,
                chat_id,
                message_id,
                f"✅ Задача '**{changed['title']}**' -> {changed['new_status']}.",
                reply_markup=reply_markup,
            )

        elif intent == "error" or not intent:
            logger.error("LLM вернул ошибку: %s", resp.get("error"))
            await _edit(
                context,
                chat_id,
                message_id,
                "⚠️ Не удалось разобрать сообщение (ошибка LLM). Попробуйте переформулировать.",
            )
        else:
            logger.warning("Неизвестный intent от LLM: %r", intent)
            await _edit(
                context,
                chat_id,
                message_id,
                "🤷 Не понял запрос. Попробуйте переформулировать.",
            )

    except notion.NotionAPIError as exc:
        logger.exception("Notion недоступен при обработке запроса")
        await _edit(context, chat_id, message_id, f"⚠️ Notion: {exc.message}")
    except Exception:  # noqa: BLE001 — последний рубеж: статус-сообщение всё равно обновляется
        logger.exception("Необработанная ошибка при обработке запроса")
        await _edit(context, chat_id, message_id, "🔥 Внутренняя ошибка. Детали в логах.")


# --- ОБРАБОТЧИК КНОПОК И ТЕКСТА ---
def _is_forwarded(message) -> bool:
    """Переслано ли сообщение (поддержаны новый и старый форматы Telegram API)."""
    return (
        getattr(message, "forward_origin", None) is not None
        or getattr(message, "forward_date", None) is not None
    )


async def _capture_text(update: Update, context: ContextTypes.DEFAULT_TYPE, text: str, source: str):
    """Сохраняет свободный текст в Inbox и запускает разбор (общий конвейер с голосом)."""
    chat_id = update.effective_chat.id
    if not text or not text.strip():
        await _send(context, chat_id, "Пустое сообщение — сохранять нечего.")
        return None
    try:
        item = await asyncio.to_thread(inbox.add_item, text, source)
    except Exception:  # noqa: BLE001
        logger.exception("Inbox: не удалось сохранить текст")
        await _send(
            context,
            chat_id,
            "⚠️ Не удалось сохранить сообщение во входящие. Детали в логах.",
        )
        return None
    logger.info("Inbox: текст сохранён id=%s source=%s", item.id, source)
    status_msg = await _send(context, chat_id, "📥 Записал во входящие. 🧠 Разбираю...")
    resp = await asyncio.to_thread(llm.analyze_text, text)
    await _handle_llm_response(context, chat_id, status_msg.message_id, text, resp)
    return item


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_allowed_or_log(update):
        return
    message = update.message
    text = message.text
    if text == "🧹 Дворник":
        await cmd_clean(update, context)
    elif text == "🧠 Аналитик":
        await cmd_analyze(update, context)
    elif text == "💡 Сироты":
        await cmd_orphans(update, context)
    elif text == "📁 Проекты":
        await cmd_projects(update, context)
    else:
        source = "forward" if _is_forwarded(message) else "text"
        await _capture_text(update, context, text, source)


# --- ОБРАБОТЧИК ГОЛОСА ---
async def handle_voice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_allowed_or_log(update):
        return
    chat_id = update.effective_chat.id
    status_msg = await context.bot.send_message(chat_id=chat_id, text="🎧...", disable_notification=True)

    full_text = await voice.transcribe_voice(update, context)
    if not full_text:
        await _edit(context, chat_id, status_msg.message_id, "❌ Ошибка голоса.")
        return

    # Этап 1.2: полный транскрипт — в Inbox до любого разбора.
    try:
        await asyncio.to_thread(inbox.add_item, full_text, "voice")
    except Exception:  # noqa: BLE001
        logger.exception("Inbox: не удалось сохранить транскрипт")

    await _edit(context, chat_id, status_msg.message_id, "🧠 Анализ...")
    resp = await asyncio.to_thread(llm.analyze_text, full_text)
    await _handle_llm_response(context, chat_id, status_msg.message_id, full_text, resp)


# --- ПРОВЕРКА СХЕМЫ NOTION (1.5) ---
def _check_notion_schema() -> list[str]:
    """Проверяет схему баз Notion при старте. Не роняет запуск — только предупреждает."""
    try:
        problems = notion.check_schemas()
    except Exception:  # noqa: BLE001
        logger.exception("Проверка схемы Notion не удалась")
        return []
    if not problems:
        logger.info("Notion: схема баз в порядке")
        return []
    for problem in problems:
        logger.warning("Notion схема: %s", problem)
    return problems


def main() -> None:
    setup_logging(config.LOG_LEVEL)
    if config.LLM_MODEL_REPLACED_FROM:
        logger.warning(
            "LLM_MODEL=%s выведена из Groq; использую %s",
            config.LLM_MODEL_REPLACED_FROM,
            config.LLM_MODEL,
        )

    problems = config.validate_config()
    for problem in problems:
        logger.error("Конфигурация: %s", problem)
    if problems:
        raise SystemExit("Исправьте .env (см. .env.example) и перезапустите.")

    schema_problems = _check_notion_schema()
    if schema_problems:
        send_silent_notification("⚠️ Схема Notion: " + "; ".join(schema_problems)[:3500])

    scheduler = BackgroundScheduler(timezone=config.TIMEZONE)
    scheduler.add_job(scheduled_janitor_job, "cron", hour=4, minute=0)
    scheduler.add_job(
        scheduled_recurrences_job, "cron", hour=4, minute=10, misfire_grace_time=3600
    )
    scheduler.add_job(
        scheduled_morning_digest_job, "cron", hour=8, minute=0, misfire_grace_time=3600
    )
    scheduler.add_job(
        scheduled_weekly_digest_job,
        "cron",
        day_of_week="mon",
        hour=8,
        minute=5,
        misfire_grace_time=3600,
    )
    scheduler.add_job(scheduled_analyst_job, "cron", hour=4, minute=30, misfire_grace_time=3600)
    scheduler.add_job(scheduled_index_sync_job, "cron", hour=4, minute=45, misfire_grace_time=3600)
    scheduler.add_job(
        scheduled_reminders_job,
        "interval",
        minutes=1,
        id="reminders",
        max_instances=1,
        coalesce=True,
    )
    # Разовая досинхронизация после старта (инкрементально: читаются только изменения).
    scheduler.add_job(
        scheduled_index_sync_job,
        "date",
        run_date=datetime.now(config.TIMEZONE) + timedelta(seconds=10),
    )
    scheduler.start()

    keep_alive()

    application = ApplicationBuilder().token(config.TELEGRAM_TOKEN).post_init(post_init).build()
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("clean", cmd_clean))
    application.add_handler(CommandHandler("analyze", cmd_analyze))
    application.add_handler(CommandHandler("orphans", cmd_orphans))
    application.add_handler(CommandHandler("projects", cmd_projects))
    application.add_handler(CommandHandler("project", cmd_project))
    application.add_handler(CommandHandler("remind", cmd_remind))
    application.add_handler(CommandHandler("reminders", cmd_reminders))
    application.add_handler(CommandHandler("digest", cmd_digest))
    application.add_handler(CommandHandler("week", cmd_week))
    application.add_handler(CommandHandler("stats", cmd_stats))
    application.add_handler(CommandHandler("entities", cmd_entities))
    application.add_handler(CommandHandler("entity", cmd_entity))
    application.add_handler(CommandHandler("graph", cmd_graph))
    application.add_handler(CommandHandler("dashboard", cmd_dashboard))
    application.add_handler(CommandHandler("metrics", cmd_metrics))
    application.add_handler(CommandHandler("recent", cmd_recent))
    application.add_handler(CommandHandler("find", cmd_find))
    application.add_handler(CommandHandler("review", cmd_review))
    application.add_handler(CommandHandler("vocab", cmd_vocab))
    application.add_handler(CommandHandler("undo", cmd_undo))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
    application.add_handler(MessageHandler(filters.VOICE, handle_voice))
    application.add_handler(CallbackQueryHandler(handle_undo_callback, pattern=r"^undo:"))
    application.add_handler(CallbackQueryHandler(handle_triage_callback, pattern=r"^triage:"))
    application.add_handler(CallbackQueryHandler(handle_review_callback, pattern=r"^review:"))

    logger.info("Бот Version2 запущен")
    application.run_polling()


if __name__ == "__main__":
    main()
