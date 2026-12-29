"""Тесты 2.2: нормализация русского текста, эмбеддинги, гибридный поиск."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from core import embeddings, hybrid_search, search_index, search_sync, storage, textnorm
from services import notion


class TextNormTests(unittest.TestCase):
    def test_tokenize_lowercases_and_normalizes_yo(self):
        self.assertEqual(
            textnorm.tokenize("Отчёты, молоко! 2026"), ["отчеты", "молоко", "2026"]
        )

    def test_stem_unifies_word_forms(self):
        self.assertEqual(textnorm.stem("отчётами"), textnorm.stem("отчет"))
        self.assertEqual(textnorm.stem("отчеты"), textnorm.stem("отчет"))
        self.assertEqual(textnorm.stem("посылку"), textnorm.stem("посылка"))
        self.assertEqual(textnorm.stem("молока"), textnorm.stem("молоко"))
        self.assertEqual(textnorm.stem("документами"), textnorm.stem("документы"))

    def test_stems_text_is_space_separated_stems(self):
        text = textnorm.stems_text("Отчёты по проекту")
        self.assertEqual(text.split(), textnorm.stems("Отчёты по проекту"))
        self.assertEqual(len(text.split()), 3)
        self.assertIn(textnorm.stem("проект"), text.split())

    def test_stem_handles_empty_and_non_cyrillic(self):
        self.assertEqual(textnorm.stem(""), "")
        self.assertEqual(textnorm.stem("   "), "")
        self.assertIsInstance(textnorm.stem("api"), str)
        self.assertEqual(textnorm.tokenize(None), [])


class EmbeddingsTests(unittest.TestCase):
    def setUp(self):
        self.embedder = embeddings.HashingEmbedder()

    def test_vector_dim_and_unit_norm(self):
        vector = self.embedder.embed_text("Купить молоко и хлеб")
        self.assertEqual(len(vector), self.embedder.dim)
        self.assertAlmostEqual(sum(v * v for v in vector), 1.0, places=5)

    def test_deterministic(self):
        first = self.embedder.embed_text("Отчет по проекту")
        second = embeddings.HashingEmbedder().embed_text("Отчет по проекту")
        self.assertEqual(first, second)

    def test_similar_texts_are_closer_than_unrelated(self):
        query = self.embedder.embed_text("Купить молоко")
        similar = self.embedder.embed_text("Купить молоко и хлеб завтра")
        unrelated = self.embedder.embed_text("Сдать годовой отчет по налогам")
        self.assertGreater(embeddings.cosine(query, similar), 0.3)
        self.assertLess(embeddings.cosine(query, unrelated), 0.1)
        self.assertGreater(
            embeddings.cosine(query, similar), embeddings.cosine(query, unrelated)
        )

    def test_empty_text_gives_zero_vector(self):
        vector = self.embedder.embed_text("   ")
        self.assertEqual(len(vector), self.embedder.dim)
        self.assertTrue(all(component == 0.0 for component in vector))

    def test_cosine_edge_cases(self):
        self.assertEqual(embeddings.cosine([], []), 0.0)
        self.assertEqual(embeddings.cosine([1.0, 0.0], [0.0, 0.0]), 0.0)
        self.assertEqual(embeddings.cosine([1.0], [1.0, 2.0]), 0.0)

    def test_get_embedder_singleton_and_reset(self):
        embeddings.reset_embedder()
        first = embeddings.get_embedder()
        self.assertIs(first, embeddings.get_embedder())
        embeddings.reset_embedder()
        self.assertIsNot(first, embeddings.get_embedder())


class DerivedIndexTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db_path = Path(tmp.name) / "assistant.db"

    def test_schema_has_derived_tables(self):
        storage.init_db(self.db_path)
        with storage.connect(self.db_path) as conn:
            names = {
                row["name"]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type IN ('table', 'view')"
                )
            }
            version = conn.execute("PRAGMA user_version").fetchone()[0]
        self.assertEqual(version, storage.MIGRATIONS[-1][0])
        for table in ("search_fts_norm", "search_embeddings"):
            self.assertIn(table, names)

    def test_index_writes_stems_and_embedding_rows(self):
        search_index.index_document(
            "p1", "tasks", title="Проект", body="Отчеты по проекту", db_path=self.db_path
        )
        with storage.connect(self.db_path) as conn:
            stems_count = conn.execute(
                "SELECT COUNT(*) AS n FROM search_fts_norm WHERE page_id = ?", ("p1",)
            ).fetchone()["n"]
            embedding_row = conn.execute(
                "SELECT model, dim FROM search_embeddings WHERE page_id = ?", ("p1",)
            ).fetchone()
        self.assertEqual(stems_count, 1)
        self.assertIsNotNone(embedding_row)
        self.assertEqual(embedding_row["dim"], embeddings.get_embedder().dim)

    def test_stemmed_search_finds_other_word_forms(self):
        search_index.index_document(
            "p1",
            "tasks",
            title="Проект",
            body="Отчеты по проекту за квартал",
            db_path=self.db_path,
        )
        # Точный поиск по исходной форме слова не находит словоформу «отчеты».
        self.assertEqual(search_index.search("отчет", db_path=self.db_path), [])
        hits = search_index.search_stemmed(textnorm.stems_text("отчет"), db_path=self.db_path)
        self.assertEqual([h.page_id for h in hits], ["p1"])

    def test_rank_by_embedding_orders_by_similarity(self):
        search_index.index_document(
            "p1",
            "tasks",
            title="Отчет по налогам",
            body="Сдать годовой отчет по налогам",
            db_path=self.db_path,
        )
        search_index.index_document(
            "p2", "tasks", title="Покупки", body="Купить молоко и хлеб", db_path=self.db_path
        )
        query_vector = embeddings.get_embedder().embed_text("годовой отчет")
        ranked = search_index.rank_by_embedding(query_vector, db_path=self.db_path)
        self.assertEqual(ranked[0][0], "p1")
        self.assertGreaterEqual(ranked[0][1], 0.1)

    def test_remove_document_cleans_derived_tables(self):
        search_index.index_document(
            "p1", "tasks", title="Заметка", body="Отчет", db_path=self.db_path
        )
        self.assertTrue(search_index.remove_document("p1", db_path=self.db_path))
        with storage.connect(self.db_path) as conn:
            self.assertEqual(
                conn.execute("SELECT COUNT(*) AS n FROM search_fts_norm").fetchone()["n"], 0
            )
            self.assertEqual(
                conn.execute("SELECT COUNT(*) AS n FROM search_embeddings").fetchone()["n"], 0
            )

    def test_ensure_derived_index_rebuilds_legacy_documents(self):
        storage.ensure_db(self.db_path)
        with storage.connect(self.db_path) as conn:
            conn.execute(
                "INSERT INTO search_documents "
                "(page_id, database_id, title, body, meta_text, url, last_edited_time, indexed_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    "legacy", "tasks", "Старая заметка", "Отчеты по проекту", "", None,
                    "", "2026-12-29T10:00:00+00:00",
                ),
            )
            conn.execute(
                "INSERT INTO search_fts (page_id, database_id, title, body, meta_text) "
                "VALUES (?, ?, ?, ?, ?)",
                ("legacy", "tasks", "Старая заметка", "Отчеты по проекту", ""),
            )
        self.assertEqual(search_index.ensure_derived_index(db_path=self.db_path), 1)
        self.assertEqual(search_index.ensure_derived_index(db_path=self.db_path), 0)
        hits = search_index.search_stemmed(textnorm.stems_text("отчет"), db_path=self.db_path)
        self.assertEqual([h.page_id for h in hits], ["legacy"])
        with storage.connect(self.db_path) as conn:
            count = conn.execute(
                "SELECT COUNT(*) AS n FROM search_embeddings WHERE page_id = ?", ("legacy",)
            ).fetchone()["n"]
        self.assertEqual(count, 1)


class HybridSearchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db_path = Path(tmp.name) / "assistant.db"

    def test_hybrid_finds_by_morphology(self):
        search_index.index_document(
            "p1",
            "tasks",
            title="Покупки",
            body="Забрать посылку из пункта выдачи",
            url="https://notion.so/p1",
            db_path=self.db_path,
        )
        hits = hybrid_search.hybrid_search("посылка", db_path=self.db_path)
        self.assertEqual([h.page_id for h in hits], ["p1"])
        self.assertEqual(hits[0].title, "Покупки")
        self.assertEqual(hits[0].url, "https://notion.so/p1")
        self.assertIn("посылк", hits[0].snippet.casefold())

    def test_hybrid_uses_embeddings_for_partial_word_match(self):
        search_index.index_document(
            "p1", "knowledge", title="", body="Отчётность за квартал", db_path=self.db_path
        )
        # Стемы документа не совпадают со стемом «отчет», но векторный канал находит сходство.
        self.assertEqual(
            search_index.search_stemmed(textnorm.stems_text("отчет"), db_path=self.db_path), []
        )
        hits = hybrid_search.hybrid_search("отчет", db_path=self.db_path)
        self.assertEqual([h.page_id for h in hits], ["p1"])

    def test_hybrid_ranks_exact_match_above_fuzzy(self):
        search_index.index_document(
            "exact", "tasks", title="Отчет", body="Сдать отчет", db_path=self.db_path
        )
        search_index.index_document(
            "fuzzy", "tasks", title="Отчетность", body="Отчётность за квартал", db_path=self.db_path
        )
        hits = hybrid_search.hybrid_search("отчет", db_path=self.db_path)
        ids = [h.page_id for h in hits]
        self.assertEqual(ids[0], "exact")
        self.assertIn("fuzzy", ids)
        scores = {h.page_id: h.score for h in hits}
        self.assertGreater(scores["exact"], scores["fuzzy"])
        self.assertGreater(scores["fuzzy"], 0.0)

    def test_hybrid_empty_query_and_limit(self):
        search_index.index_document(
            "p1", "tasks", title="Молоко", body="Купить молоко", db_path=self.db_path
        )
        self.assertEqual(hybrid_search.hybrid_search("   ", db_path=self.db_path), [])
        hits = hybrid_search.hybrid_search("молоко", limit=1, db_path=self.db_path)
        self.assertEqual(len(hits), 1)

    def test_hybrid_filters_by_database(self):
        search_index.index_document(
            "p1", "tasks", title="Отчет по задачам", body="Отчет по задачам", db_path=self.db_path
        )
        search_index.index_document(
            "k1", "knowledge", title="Отчет по знаниям", body="Отчет по знаниям", db_path=self.db_path
        )
        hits = hybrid_search.hybrid_search("отчет", database_id="tasks", db_path=self.db_path)
        self.assertEqual([h.page_id for h in hits], ["p1"])


class SyncDerivedTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db_path = Path(tmp.name) / "assistant.db"

    def test_sync_builds_stems_and_embeddings(self):
        page = {
            "id": "pg1",
            "url": "https://notion.so/pg1",
            "last_edited_time": "2026-12-29T10:00:00.000Z",
            "properties": {
                "Задача": {"type": "title", "title": [{"plain_text": "Проект"}]},
            },
        }
        with mock.patch.object(notion, "query_database", return_value=[page]), \
             mock.patch.object(notion, "get_page_content", return_value="Отчеты по проекту"):
            search_sync.sync_database("tasks-db", db_path=self.db_path)
        with storage.connect(self.db_path) as conn:
            self.assertEqual(
                conn.execute("SELECT COUNT(*) AS n FROM search_embeddings").fetchone()["n"], 1
            )
            self.assertEqual(
                conn.execute("SELECT COUNT(*) AS n FROM search_fts_norm").fetchone()["n"], 1
            )
        hits = hybrid_search.hybrid_search("отчет", db_path=self.db_path)
        self.assertEqual([h.page_id for h in hits], ["pg1"])


if __name__ == "__main__":
    unittest.main()
