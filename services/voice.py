"""Голосовой ввод: скачивание и расшифровка голосового сообщения."""
from __future__ import annotations

import asyncio
import logging
import os
import tempfile
from typing import Any

from groq import Groq

import config

logger = logging.getLogger(__name__)

_client: Groq | None = None


def _get_client() -> Groq:
    global _client
    if _client is None:
        if not config.GROQ_API_KEY:
            raise RuntimeError("GROQ_API_KEY не задан")
        _client = Groq(api_key=config.GROQ_API_KEY)
    return _client


def _transcribe_sync(audio_data: bytes) -> str:
    """Синхронный вызов Groq — запускается в соседнем потоке."""
    transcription = _get_client().audio.transcriptions.create(
        file=("voice.ogg", audio_data),
        model=config.TRANSCRIBE_MODEL,
        response_format="json",
        language="ru",
    )
    return transcription.text


async def transcribe_voice(update: Any, context: Any) -> str | None:
    """Скачивает и расшифровывает голосовое сообщение. Возвращает текст или None."""
    temp_path: str | None = None
    try:
        file_id = update.message.voice.file_id
        new_file = await context.bot.get_file(file_id)
        fd, temp_path = tempfile.mkstemp(prefix="voice_", suffix=".ogg")
        os.close(fd)
        await new_file.download_to_drive(temp_path)
        with open(temp_path, "rb") as file:
            audio_data = file.read()
        return await asyncio.to_thread(_transcribe_sync, audio_data)
    except Exception:  # noqa: BLE001 — возвращаем управляемую ошибку
        logger.exception("Voice: не удалось расшифровать голосовое сообщение")
        return None
    finally:
        if temp_path and os.path.exists(temp_path):
            try:
                os.remove(temp_path)
            except OSError:
                logger.warning("Voice: не удалось удалить временный файл %s", temp_path)
