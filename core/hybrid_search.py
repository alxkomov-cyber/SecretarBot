"""Гибридный поиск Version 2 (этап 2.2): BM25 + стемы + эмбеддинги.

Три ранжированных списка кандидатов сливаются через Reciprocal Rank Fusion (RRF):
1) точные формы (FTS5 BM25, unicode61);
2) стемы русских словоформ (search_fts_norm, BM25);
3) косинусное сходство эмбеддингов (search_embeddings).

Итоговый счёт: сумма weight_i / (RRF_K + rank_i). Лучшее совпадение — первым.
"""
from __future__ import annotations

import logging
from collections import defaultdict
from pathlib import Path

from core import embeddings, search_index, textnorm

logger = logging.getLogger(__name__)

RRF_K = 60
WEIGHT_RAW_BM25 = 0.35     # точное совпадение форм
WEIGHT_STEM_BM25 = 0.30    # совпадение по стемам (русская морфология)
WEIGHT_VECTOR = 0.35       # эмбеддинги (нечёткое сходство)
CANDIDATES = 30
MIN_VECTOR_SIMILARITY = 0.1


def _rrf(rank: int) -> float:
    return 1.0 / (RRF_K + rank)


def hybrid_search(
    query: str,
    *,
    limit: int = 10,
    database_id: str | None = None,
    db_path: str | Path | None = None,
) -> list[search_index.SearchHit]:
    """Гибридный поиск: RRF-слияние BM25 (точные формы), BM25 по стемам и векторов."""
    if limit <= 0:
        return []
    tokens = textnorm.tokenize(query)
    if not tokens:
        return []
    candidate_limit = max(CANDIDATES, limit * 3)

    search_index.ensure_derived_index(db_path=db_path)

    raw_hits = search_index.search(
        query, limit=candidate_limit, database_id=database_id, db_path=db_path
    )
    stem_query = " ".join(dict.fromkeys(textnorm.stems(query)))
    stem_hits = (
        search_index.search_stemmed(
            stem_query, limit=candidate_limit, database_id=database_id, db_path=db_path
        )
        if stem_query
        else []
    )
    query_vector = embeddings.get_embedder().embed_text(query)
    vector_ranked = search_index.rank_by_embedding(
        query_vector,
        limit=candidate_limit,
        database_id=database_id,
        min_cosine=MIN_VECTOR_SIMILARITY,
        db_path=db_path,
    )

    scores: dict[str, float] = defaultdict(float)
    for rank, hit in enumerate(raw_hits, start=1):
        scores[hit.page_id] += WEIGHT_RAW_BM25 * _rrf(rank)
    for rank, hit in enumerate(stem_hits, start=1):
        scores[hit.page_id] += WEIGHT_STEM_BM25 * _rrf(rank)
    for rank, (page_id, _similarity) in enumerate(vector_ranked, start=1):
        scores[page_id] += WEIGHT_VECTOR * _rrf(rank)

    if not scores:
        return []

    top = sorted(scores.items(), key=lambda item: item[1], reverse=True)[:limit]
    snippet_tokens = list(dict.fromkeys(tokens + textnorm.stems(query)))
    hits: list[search_index.SearchHit] = []
    for page_id, score in top:
        doc = search_index.get_document(page_id, db_path=db_path)
        if doc is None:
            continue
        hits.append(
            search_index.SearchHit(
                page_id=doc.page_id,
                database_id=doc.database_id,
                title=doc.title,
                url=doc.url,
                last_edited_time=doc.last_edited_time,
                score=round(score, 6),
                snippet=search_index.make_snippet(doc.body, snippet_tokens),
            )
        )
    return hits
