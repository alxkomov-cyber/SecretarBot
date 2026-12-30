"""Конфигурация Version 2."""
from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

load_dotenv()

PROJECT_DIR = Path(__file__).resolve().parent
DB_PATH = Path(os.getenv("ASSISTANT_DB_PATH") or (PROJECT_DIR / "data" / "assistant.db"))
VOCABULARY_PATH = Path(os.getenv("VOCABULARY_PATH") or (PROJECT_DIR / "vocabulary.json"))

try:
    TRIAGE_CONFIDENCE_THRESHOLD = float(os.getenv("TRIAGE_CONFIDENCE_THRESHOLD", "0.6"))
except ValueError:
    TRIAGE_CONFIDENCE_THRESHOLD = 0.6

try:
    EMBEDDING_DIM = int(os.getenv("EMBEDDING_DIM", "384"))
except ValueError:
    EMBEDDING_DIM = 384
if EMBEDDING_DIM <= 0:
    EMBEDDING_DIM = 384

TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN")
ALLOWED_USER_ID = os.getenv("ALLOWED_USER_ID")
GROQ_API_KEY = os.getenv("GROQ_API_KEY")
NOTION_TOKEN = os.getenv("NOTION_TOKEN")
NOTION_DB_ID = os.getenv("NOTION_DATABASE_ID")
KNOWLEDGE_DB_ID = os.getenv("KNOWLEDGE_DB_ID") or None
DASHBOARD_TOKEN = os.getenv("DASHBOARD_TOKEN") or None

TIMEZONE_NAME = os.getenv("TIMEZONE", "Europe/Moscow")
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()

DEFAULT_LLM_MODEL = "openai/gpt-oss-120b"
# Выведенные Groq модели: 16.08.2026 отключены для Free/Developer-планов.
DEPRECATED_LLM_MODELS = {
    "llama-3.3-70b-versatile": "openai/gpt-oss-120b",
    "llama-3.1-8b-instant": "openai/gpt-oss-20b",
}


def resolve_llm_model(name: str | None) -> tuple[str, str | None]:
    """Возвращает (рабочая модель, заменённая устаревшая модель или None)."""
    raw = (name or "").strip() or DEFAULT_LLM_MODEL
    replacement = DEPRECATED_LLM_MODELS.get(raw)
    if replacement:
        return replacement, raw
    return raw, None


LLM_MODEL, LLM_MODEL_REPLACED_FROM = resolve_llm_model(os.getenv("LLM_MODEL"))
TRANSCRIBE_MODEL = os.getenv("TRANSCRIBE_MODEL", "whisper-large-v3")


def _load_timezone(name: str) -> ZoneInfo:
    """Загружает часовой пояс; при ошибке падает с понятным сообщением."""
    try:
        return ZoneInfo(name)
    except Exception as exc:  # noqa: BLE001 — показываем понятную ошибку конфигурации
        raise ValueError(
            f"Неизвестный часовой пояс TIMEZONE={name!r}. Проверьте значение в .env."
        ) from exc


TIMEZONE = _load_timezone(TIMEZONE_NAME)


def now() -> datetime:
    """Текущее время в часовом поясе пользователя."""
    return datetime.now(TIMEZONE)


def today_str() -> str:
    """Сегодняшняя дата (YYYY-MM-DD) в часовом поясе пользователя."""
    return now().strftime("%Y-%m-%d")


def validate_config() -> list[str]:
    """Возвращает список проблем конфигурации (пустой — всё в порядке)."""
    problems: list[str] = []
    if not TELEGRAM_TOKEN:
        problems.append("TELEGRAM_TOKEN пустой — нужен токен бота от @BotFather")
    if not GROQ_API_KEY:
        problems.append("GROQ_API_KEY пустой — нужен ключ Groq (LLM и транскрибация)")
    if not NOTION_TOKEN:
        problems.append("NOTION_TOKEN пустой — нужен токен интеграции Notion")
    if not NOTION_DB_ID:
        problems.append("NOTION_DATABASE_ID пустой — нужен ID базы задач Notion")
    if not ALLOWED_USER_ID:
        problems.append(
            "ALLOWED_USER_ID пустой — без него бот никого не обслуживает (fail-closed). "
            "Укажите свой Telegram user id"
        )
    elif not str(ALLOWED_USER_ID).strip().isdigit():
        problems.append("ALLOWED_USER_ID должен быть числом (ID Telegram-пользователя)")
    return problems
