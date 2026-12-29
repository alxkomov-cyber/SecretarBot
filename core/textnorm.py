"""Нормализация русского текста Version 2 (этап 2.2): токены, стемы/леммы.

Использует pymorphy3, если он установлен (леммы), иначе — встроенный лёгкий
стеммер (отсечение типичных русских окончаний). Оба пути дают согласованные
результаты для словоформ одной лексемы: «отчет» / «отчёты» / «отчетами».
"""
from __future__ import annotations

import logging
import re
from functools import lru_cache

logger = logging.getLogger(__name__)

_TOKEN_RE = re.compile(r"\w+", re.UNICODE)
_CYRILLIC_WORD_RE = re.compile(r"^[а-я]+$")

# Окончания для встроенного стеммера (длинные проверяются раньше коротких).
_FALLBACK_ENDINGS: tuple[str, ...] = tuple(
    sorted(
        {
            "иями", "ями", "ами", "ией", "иям", "ием", "иях",
            "его", "ого", "ему", "ому", "ими", "ыми",
            "ей", "ой", "ий", "ый", "ая", "яя", "ое", "ее", "ые", "ие",
            "ам", "ям", "ах", "ях", "ом", "ем", "им", "ым", "ую", "юю",
            "ать", "ять", "ить", "еть", "уть", "ют", "ут", "ат", "ят", "ит", "ет",
            "а", "я", "о", "е", "у", "ю", "ы", "и", "ь", "й",
        },
        key=len,
        reverse=True,
    )
)

_morph = None
_morph_checked = False


def _morph_analyzer():
    """pymorphy3, если установлен; иначе None (используется встроенный стеммер)."""
    global _morph, _morph_checked
    if not _morph_checked:
        _morph_checked = True
        try:
            import pymorphy3  # noqa: PLC0415 — необязательная зависимость

            _morph = pymorphy3.MorphAnalyzer()
            logger.info("textnorm: используется pymorphy3")
        except Exception:  # noqa: BLE001 — библиотеки нет или словарь недоступен
            _morph = None
    return _morph


def tokenize(text: str) -> list[str]:
    """Токены текста: нижний регистр, ё→е, только словесные символы."""
    return [token.replace("ё", "е") for token in _TOKEN_RE.findall((text or "").casefold())]


def _stem_fallback(token: str) -> str:
    if not _CYRILLIC_WORD_RE.match(token):
        return token
    word = token
    changed = True
    while changed and len(word) > 3:
        changed = False
        for ending in _FALLBACK_ENDINGS:
            if len(word) - len(ending) >= 3 and word.endswith(ending):
                word = word[: -len(ending)]
                changed = True
                break
    return word


@lru_cache(maxsize=200_000)
def stem(word: str) -> str:
    """Стемма/лемма слова. pymorphy3 — если доступен, иначе встроенный стеммер."""
    token = (word or "").strip().casefold().replace("ё", "е")
    if not token:
        return ""
    analyzer = _morph_analyzer()
    if analyzer is not None:
        try:
            parsed = analyzer.parse(token)
            if parsed:
                return parsed[0].normal_form.replace("ё", "е")
        except Exception:  # noqa: BLE001 — падать из-за морфологии нельзя
            pass
    return _stem_fallback(token)


def stems(text: str) -> list[str]:
    """Список стемов токенов текста (в порядке появления)."""
    result: list[str] = []
    for token in tokenize(text):
        stemmed = stem(token)
        if stemmed:
            result.append(stemmed)
    return result


def stems_text(text: str) -> str:
    """Текст, нормализованный к стемам через пробел (для FTS-запросов и индекса)."""
    return " ".join(stems(text))
