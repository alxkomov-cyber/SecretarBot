"""Классификация и генерация ответов (LLM через Groq)."""
from __future__ import annotations

import json
import logging
from typing import Any

from groq import Groq

import config
import prompts

logger = logging.getLogger(__name__)

_client: Groq | None = None


def _get_client() -> Groq:
    global _client
    if _client is None:
        if not config.GROQ_API_KEY:
            raise RuntimeError("GROQ_API_KEY не задан")
        _client = Groq(api_key=config.GROQ_API_KEY)
    return _client


def analyze_text(text: str) -> dict[str, Any]:
    """Классифицирует намерение и извлекает данные.

    При ошибке возвращает {"intent": "error", ...} — не бросает исключение наружу.
    """
    try:
        system_msg = prompts.get_system_prompt()
        completion = _get_client().chat.completions.create(
            messages=[
                {"role": "system", "content": system_msg},
                {"role": "user", "content": text},
            ],
            model=config.LLM_MODEL,
            response_format={"type": "json_object"},
        )
        return json.loads(completion.choices[0].message.content)
    except Exception as exc:  # noqa: BLE001 — намеренно возвращаем контролируемую ошибку
        logger.exception("LLM: не удалось классифицировать запрос")
        return {"intent": "error", "error": str(exc)}


def summarize_answer(query: str, context_text: str, title: str) -> str:
    """Генерирует ответ на вопрос по найденному тексту (RAG)."""
    try:
        ans_prompt = f"""
Пользователь задал вопрос: {query}
Вот текст найденной заметки '{title}':
{context_text[:5000]}

Твоя задача: Ответь на вопрос пользователя, используя только информацию из этой заметки. 
Сформулируй ответ в виде полного, естественного предложения (как живой собеседник). Не отвечай просто сухими цифрами или обрывками фраз.
"""
        res = _get_client().chat.completions.create(
            messages=[
                {"role": "system", "content": "Ты — вежливый и компетентный ассистент."},
                {"role": "user", "content": ans_prompt},
            ],
            model=config.LLM_MODEL,
            temperature=0.3,
        )
        return res.choices[0].message.content
    except Exception:  # noqa: BLE001
        logger.exception("LLM: не удалось сгенерировать ответ")
        return "Ошибка генерации ответа."


def answer_with_context(query: str, context: str) -> str:
    """Отвечает на вопрос строго по фрагментам контекста, ссылаясь на них [1], [2]."""
    sys_prompt = (
        "Ты — личный ассистент по базе знаний пользователя. "
        "Отвечай ТОЛЬКО по приведённым фрагментам и ссылайся на них в квадратных скобках: [1], [2]. "
        "Если во фрагментах нет ответа на вопрос — ответь ровно «НЕ ЗНАЮ» и больше ничего. "
        "Не выдумывай факты, которых нет во фрагментах."
    )
    user_prompt = f"Вопрос: {query}\n\nФрагменты:\n{context}"
    res = _get_client().chat.completions.create(
        messages=[
            {"role": "system", "content": sys_prompt},
            {"role": "user", "content": user_prompt},
        ],
        model=config.LLM_MODEL,
        temperature=0.2,
    )
    return res.choices[0].message.content


def confirm_knowledge_links(payload: dict[str, Any]) -> dict[str, Any]:
    """Подтверждает связи знания с кандидатами и выбирает тип связи (этап 3.4)."""
    sys_prompt = """Ты — библиотекарь базы знаний. Тебе дают исходное знание и список кандидатов —
других знаний пользователя. Подтверди ТОЛЬКО реально связанные с исходным (общая тема,
проект, люди/компании, дополняют друг друга). Для каждого подтверждённого выбери
relation_type СТРОГО из списка relation_types и уверенность confidence от 0 до 1.
Сомневаешься — не подтверждай (confirm: false).
Входные данные — JSON: relation_types, source, candidates (у каждого id, title, content).
Отвечай СТРОГО JSON:
{"links": [{"target_id": "точный id из candidates", "confirm": true,
  "relation_type": "тип из relation_types", "confidence": 0.8, "reason": "кратко почему"}]}
Если связей нет — {"links": []}."""
    try:
        prompt = json.dumps(payload, ensure_ascii=False)
        res = _get_client().chat.completions.create(
            messages=[
                {"role": "system", "content": sys_prompt},
                {"role": "user", "content": prompt},
            ],
            model=config.LLM_MODEL,
            response_format={"type": "json_object"},
            temperature=0.1,
        )
        data = json.loads(res.choices[0].message.content)
        return data if isinstance(data, dict) else {"links": []}
    except Exception:  # noqa: BLE001
        logger.exception("LLM: не удалось подтвердить связи знаний")
        return {"links": []}


def synthesize_knowledge(ideas_json_str: str) -> dict[str, Any]:
    """Анализирует список идей и объединяет связанные."""
    sys_prompt = """Ты — Аналитик Базы Знаний (Data Scientist).
Твоя задача — найти логические связи между разрозненными заметками и объединить их в общие концепции/статьи.
1. Ищи заметки, которые говорят об одном проекте или смежных темах (например: обе про 1С, отчеты, доработки, путешествия). Даже если связь косвенная — объединяй!
2. ИГНОРИРУЙ заметки, которые ни с чем не связаны (например, бытовые покупки).
3. Для найденной группы напиши емкое Summary (суть объединения).

Входные данные — это JSON. У каждой заметки есть 'id', 'title', 'content'.

Формат ответа СТРОГО JSON:
{
  "clusters":[
    {
       "title": "Синтезированный заголовок",
       "content": "Сводный текст, объединяющий суть...",
       "tags": ["тег1", "тег2"],
       "source_ids":["СЮДА СТРОГО СКОПИРУЙ ТОЧНЫЕ 'id' ИЗ ВХОДНЫХ ДАННЫХ"]
    }
  ]
}
Если связей нет вообще, верни {"clusters":[]}.
"""
    try:
        prompt = f"Проанализируй эти заметки и найди связи:\n{ideas_json_str}"
        res = _get_client().chat.completions.create(
            messages=[
                {"role": "system", "content": sys_prompt},
                {"role": "user", "content": prompt},
            ],
            model=config.LLM_MODEL,
            response_format={"type": "json_object"},
            temperature=0.2,
        )
        return json.loads(res.choices[0].message.content)
    except Exception:  # noqa: BLE001
        logger.exception("LLM: не удалось синтезировать знания")
        return {"clusters": []}
