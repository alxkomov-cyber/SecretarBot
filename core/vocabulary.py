"""Словари Version 2: категории, теги и типы связей — данные, а не строки в промпте.

Загружаются из JSON (config.VOCABULARY_PATH, по умолчанию Version2/vocabulary.json).
Если файла нет или он битый — используются значения по умолчанию.
Админ-команда /vocab (main.py) читает и меняет словарь через add_entry/remove_entry/save_vocabulary.
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
from dataclasses import dataclass, replace
from pathlib import Path

import config

logger = logging.getLogger(__name__)

DEFAULT_CATEGORIES = ("Работа", "Личное", "Идея", "Покупки", "Обучение", "Входящие")
DEFAULT_CATEGORY = "Входящие"
DEFAULT_TAGS = (
    "работа", "личное", "идея", "покупки", "обучение",
    "дом", "семья", "здоровье", "финансы", "документы",
    "встречи", "проекты", "путешествия", "1с", "отчеты",
)
DEFAULT_RELATION_TYPES = (
    "связано", "развивает", "уточняет", "противоречит", "дублирует",
)

SECTION_CATEGORIES = "categories"
SECTION_TAGS = "tags"
SECTION_RELATION_TYPES = "relation_types"
ALL_SECTIONS = (SECTION_CATEGORIES, SECTION_TAGS, SECTION_RELATION_TYPES)
SECTION_TITLES_RU = {
    SECTION_CATEGORIES: "Категории",
    SECTION_TAGS: "Теги",
    SECTION_RELATION_TYPES: "Типы связей",
}
_SECTION_ALIASES = {
    "categories": SECTION_CATEGORIES, "category": SECTION_CATEGORIES,
    "категории": SECTION_CATEGORIES, "категория": SECTION_CATEGORIES,
    "tags": SECTION_TAGS, "tag": SECTION_TAGS,
    "теги": SECTION_TAGS, "тег": SECTION_TAGS,
    "relation_types": SECTION_RELATION_TYPES, "relations": SECTION_RELATION_TYPES,
    "relation": SECTION_RELATION_TYPES, "связи": SECTION_RELATION_TYPES,
    "связь": SECTION_RELATION_TYPES, "типы_связей": SECTION_RELATION_TYPES,
}


@dataclass(frozen=True)
class Vocabulary:
    categories: tuple[str, ...]
    tags: tuple[str, ...]
    relation_types: tuple[str, ...] = DEFAULT_RELATION_TYPES

    def match_category(self, value) -> str:
        """Приводит категорию к значению из словаря; неизвестное -> «Входящие»."""
        text = str(value).strip().casefold() if value is not None else ""
        for category in self.categories:
            if category.casefold() == text:
                return category
        if DEFAULT_CATEGORY in self.categories:
            return DEFAULT_CATEGORY
        return self.categories[0] if self.categories else DEFAULT_CATEGORY

    def filter_tags(self, raw_tags, limit: int = 4) -> tuple[str, ...]:
        """Нормализует теги и оставляет только входящие в словарь (без повторов)."""
        if not isinstance(raw_tags, (list, tuple)):
            return ()
        return _filter_by_vocabulary(raw_tags, self.tags, limit=limit)

    def match_relation_type(self, value) -> str | None:
        """Приводит тип связи к значению из словаря; неизвестное -> None."""
        text = str(value).strip().casefold() if value is not None else ""
        if not text:
            return None
        for relation_type in self.relation_types:
            if relation_type.casefold() == text:
                return relation_type
        return None


def _filter_by_vocabulary(raw_values, allowed_values, *, limit: int) -> tuple[str, ...]:
    allowed = {value.casefold(): value for value in allowed_values}
    result: list[str] = []
    for raw in raw_values:
        normalized = str(raw).strip().casefold()
        if not normalized:
            continue
        if allowed:
            if normalized not in allowed:
                continue
            normalized = allowed[normalized]
        if normalized not in result:
            result.append(normalized)
        if len(result) >= limit:
            break
    return tuple(result)


def _clean_list(values, *, lower: bool = False) -> tuple[str, ...]:
    if not isinstance(values, (list, tuple)):
        return ()
    result: list[str] = []
    for value in values:
        text = str(value).strip()
        if not text:
            continue
        if lower:
            text = text.casefold()
        if text not in result:
            result.append(text)
    return tuple(result)


def load_vocabulary(path: str | Path | None = None) -> Vocabulary:
    """Читает словарь из JSON; при отсутствии/ошибке — значения по умолчанию."""
    file_path = Path(path) if path is not None else Path(config.VOCABULARY_PATH)
    data: dict = {}
    try:
        loaded = json.loads(file_path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            data = loaded
        else:
            logger.warning(
                "Словарь %s: ожидался JSON-объект — использую значения по умолчанию", file_path
            )
    except FileNotFoundError:
        logger.info("Словарь %s не найден — использую значения по умолчанию", file_path)
    except (OSError, ValueError):
        logger.exception("Словарь %s не читается — использую значения по умолчанию", file_path)

    categories = _clean_list(data.get("categories", DEFAULT_CATEGORIES)) or DEFAULT_CATEGORIES
    if "tags" in data:
        tags = _clean_list(data.get("tags"), lower=True)
    else:
        tags = _clean_list(DEFAULT_TAGS, lower=True)
    if "relation_types" in data:
        relation_types = _clean_list(data.get("relation_types"), lower=True)
    else:
        relation_types = _clean_list(DEFAULT_RELATION_TYPES, lower=True)
    return Vocabulary(
        categories=categories, tags=tags, relation_types=relation_types
    )


def save_vocabulary(vocabulary: Vocabulary, path: str | Path | None = None) -> Path:
    """Записывает словарь в JSON атомарно (через временный файл)."""
    file_path = Path(path) if path is not None else Path(config.VOCABULARY_PATH)
    file_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "categories": list(vocabulary.categories),
        "tags": list(vocabulary.tags),
        "relation_types": list(vocabulary.relation_types),
    }
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=file_path.name + ".", suffix=".tmp", dir=str(file_path.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(tmp_name, file_path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    logger.info("Словарь сохранён: %s", file_path)
    return file_path


def resolve_section(raw: str) -> str | None:
    """Алиас раздела словаря -> каноническое имя (или None)."""
    return _SECTION_ALIASES.get(str(raw or "").strip().casefold())


def add_entry(vocabulary: Vocabulary, section: str, value: str) -> Vocabulary:
    """Добавляет значение в раздел словаря. ValueError — неизвестный раздел/дубль/пусто."""
    canonical = resolve_section(section)
    if canonical is None:
        raise ValueError(
            f"Неизвестный раздел «{section}». Доступно: категория, тег, связь."
        )
    text = str(value).strip()
    if not text:
        raise ValueError("Пустое значение.")
    if canonical in (SECTION_TAGS, SECTION_RELATION_TYPES):
        text = text.casefold()
    current = getattr(vocabulary, canonical)
    if any(item.casefold() == text.casefold() for item in current):
        raise ValueError(f"«{text}» уже есть в словаре ({SECTION_TITLES_RU[canonical]}).")
    return replace(vocabulary, **{canonical: current + (text,)})


def remove_entry(vocabulary: Vocabulary, section: str, value: str) -> Vocabulary:
    """Удаляет значение из раздела словаря. ValueError — неизвестный раздел/нет значения."""
    canonical = resolve_section(section)
    if canonical is None:
        raise ValueError(
            f"Неизвестный раздел «{section}». Доступно: категория, тег, связь."
        )
    text = str(value).strip().casefold()
    if not text:
        raise ValueError("Пустое значение.")
    current = getattr(vocabulary, canonical)
    remaining = tuple(item for item in current if item.casefold() != text)
    if len(remaining) == len(current):
        raise ValueError(f"«{value.strip()}» нет в словаре ({SECTION_TITLES_RU[canonical]}).")
    return replace(vocabulary, **{canonical: remaining})


def format_vocabulary(vocabulary: Vocabulary) -> str:
    """Текст для /vocab: разделы словаря и значения."""
    lines = ["📚 Словарь:"]
    for section in ALL_SECTIONS:
        values = getattr(vocabulary, section)
        title = SECTION_TITLES_RU[section]
        if values:
            lines.append(f"\n{title} ({len(values)}): {', '.join(values)}")
        else:
            lines.append(f"\n{title} (0): —")
    return "\n".join(lines)


VOCAB_HELP = (
    "Команды словаря:\n"
    "/vocab — показать словарь\n"
    "/vocab add <категория|тег|связь> <значение> — добавить\n"
    "/vocab remove <категория|тег|связь> <значение> — удалить"
)
