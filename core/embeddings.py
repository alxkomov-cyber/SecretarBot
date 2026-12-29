"""Эмбеддинги Version 2 (этап 2.2).

Локальный детерминированный эмбеддер без внешних зависимостей и сети:
- слова (точная форма), стемы и символьные триграммы слова хешируются в вектор
  фиксированной размерности (feature hashing), вектор нормируется к единичной длине.
Улавливает словоформы, опечатки и частичные совпадения слов; семантическую модель
(например, fastembed/sentence-transformers) можно подставить, реализовав протокол
`Embedder` и заменив `get_embedder()`.
"""
from __future__ import annotations

import hashlib
import logging
import math
from typing import Protocol

import config
from core import textnorm

logger = logging.getLogger(__name__)

MIN_COSINE = 0.1
_TRIGRAM_WEIGHT = 0.4


class Embedder(Protocol):
    name: str

    def embed_text(self, text: str) -> list[float]: ...

    def embed_texts(self, texts: list[str]) -> list[list[float]]: ...


class HashingEmbedder:
    """Детерминированный локальный эмбеддер: хеширование слов, стемов и триграмм."""

    def __init__(self, dim: int | None = None):
        dim = int(dim or config.EMBEDDING_DIM)
        self.dim = dim if dim > 0 else 384
        self.name = f"hash-stem-trigram-v1-{self.dim}"

    def _features(self, text: str):
        for token in textnorm.tokenize(text):
            yield f"w:{token}", 1.0
            stemmed = textnorm.stem(token)
            if stemmed:
                yield f"s:{stemmed}", 1.0
            padded = f"^{token}$"
            if len(padded) >= 3:
                for i in range(len(padded) - 2):
                    yield f"g:{padded[i:i + 3]}", _TRIGRAM_WEIGHT

    def embed_text(self, text: str) -> list[float]:
        vector = [0.0] * self.dim
        for feature, weight in self._features(text):
            digest = hashlib.blake2b(feature.encode("utf-8"), digest_size=8).digest()
            value = int.from_bytes(digest, "little")
            index = value % self.dim
            sign = 1.0 if (value // self.dim) % 2 == 0 else -1.0
            vector[index] += sign * weight
        norm = math.sqrt(sum(component * component for component in vector))
        if norm == 0:
            return vector
        return [component / norm for component in vector]

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        return [self.embed_text(text) for text in texts]


def cosine(a: list[float], b: list[float]) -> float:
    """Косинусное сходство двух векторов (0.0 для нулевых или разной длины)."""
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    norm_a = math.sqrt(sum(x * x for x in a))
    norm_b = math.sqrt(sum(y * y for y in b))
    if norm_a == 0 or norm_b == 0:
        return 0.0
    return dot / (norm_a * norm_b)


_embedder: HashingEmbedder | None = None


def get_embedder() -> HashingEmbedder:
    global _embedder
    if _embedder is None:
        _embedder = HashingEmbedder()
    return _embedder


def reset_embedder() -> None:
    """Сброс кэша эмбеддера (например, после смены EMBEDDING_DIM)."""
    global _embedder
    _embedder = None
