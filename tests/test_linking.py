"""Тесты 3.4: связывание знаний — кандидаты, подтверждение LLM, типизированные связи."""
import json
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from core import knowledge, linking, textnorm
from core.vocabulary import Vocabulary
from services import llm

VOCAB = Vocabulary(
    categories=("Работа", "Личное", "Входящие"),
    tags=("работа", "отчеты", "1с", "дом"),
    relation_types=("связано", "развивает", "уточняет", "противоречит", "дублирует", "основано"),
)


class LinkingTestsBase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db_path = Path(tmp.name) / "assistant.db"

    def _add(
        self,
        page_id,
        title,
        *,
        body="",
        tags=(),
        project=None,
        sources=(),
        status=knowledge.STATUS_ACTUAL,
    ):
        return knowledge.upsert_item(
            page_id,
            "kb-db",
            title=title,
            kind=knowledge.KIND_ARTICLE,
            status=status,
            tags=tags,
            project=project,
            sources=sources,
            blocks=[{"type": "paragraph", "text": body}] if body else [],
            body=body,
            db_path=self.db_path,
        )

    def _sample_items(self):
        self._add(
            "k1",
            "Отчёты в 1С сдаются до 25 числа",
            body="Отчетность в 1С: сроки сдачи до 25 числа. Ответственный Андрей.",
            tags=("работа", "отчеты"),
            project="1С",
            sources=("s1",),
        )
        self._add(
            "k2",
            "Отчётность в 1С: сроки сдачи",
            body="Отчеты в 1С сдаются до 25 числа, Андрей отвечает за сдачу.",
            tags=("работа", "отчеты"),
            project="1С",
            sources=("s1",),
        )
        self._add("k3", "Рецепт борща", body="Свекла, капуста, картофель.", tags=("дом",))
        self._add(
            "k4",
            "Отчёты в 1С сдаются до 25 числа (архив)",
            body="Старая версия про отчеты.",
            tags=("работа",),
            status=knowledge.STATUS_ARCHIVED,
        )


class ExtractEntitiesTests(unittest.TestCase):
    def test_extracts_capitalized_words_and_excludes_stopwords(self):
        entities = linking.extract_entities("Отчеты сдаёт Андрей из компании Ромашка. Это важно.")
        self.assertIn(textnorm.stem("Андрей"), entities)
        self.assertIn(textnorm.stem("Ромашка"), entities)
        self.assertNotIn(textnorm.stem("Это"), entities)
        self.assertNotIn(textnorm.stem("Отчеты"), entities)

    def test_empty_text_gives_no_entities(self):
        self.assertEqual(linking.extract_entities(""), set())
        self.assertEqual(linking.extract_entities(None), set())


class LinkCandidatesTests(LinkingTestsBase):
    def test_finds_similar_and_skips_unrelated_self_and_archived(self):
        self._sample_items()
        item = knowledge.get_item("k1", db_path=self.db_path)
        candidates = linking.find_link_candidates(item, db_path=self.db_path)
        ids = [candidate.page_id for candidate in candidates]
        self.assertEqual(ids, ["k2"])
        candidate = candidates[0]
        self.assertGreaterEqual(candidate.score, linking.MIN_CANDIDATE_SCORE)
        self.assertIn("работа", candidate.shared_tags)
        self.assertEqual(candidate.shared_sources, ("s1",))
        self.assertIn(textnorm.stem("Андрей"), candidate.shared_entities)
        reasons_text = " ".join(candidate.reasons)
        self.assertIn("текст похож", reasons_text)
        self.assertIn("общие теги", reasons_text)
        self.assertIn("общие сущности", reasons_text)
        self.assertIn("общие источники", reasons_text)
        self.assertIn("Андрей", candidate.preview)

    def test_excludes_already_related_and_can_include_back(self):
        self._sample_items()
        knowledge.add_relation("k1", "k2", db_path=self.db_path)
        item = knowledge.get_item("k1", db_path=self.db_path)
        self.assertEqual(linking.find_link_candidates(item, db_path=self.db_path), [])
        again = linking.find_link_candidates(
            item, exclude_related=False, db_path=self.db_path
        )
        self.assertEqual([c.page_id for c in again], ["k2"])

    def test_limit_and_empty_item(self):
        self._sample_items()
        item = knowledge.get_item("k1", db_path=self.db_path)
        self.assertEqual(linking.find_link_candidates(item, limit=0, db_path=self.db_path), [])
        self.assertEqual(linking.find_link_candidates(item, limit=1, db_path=self.db_path)[0].page_id, "k2")


class ParseLinkResponseTests(unittest.TestCase):
    def test_parses_and_filters_links(self):
        response = {
            "links": [
                {"target_id": "k2", "confirm": True, "relation_type": "развивает",
                 "confidence": 0.9, "reason": "продолжает тему"},
                {"target_id": "k3", "confirm": False, "relation_type": "связано", "confidence": 0.9},
                {"target_id": "unknown", "confirm": True, "relation_type": "связано",
                 "confidence": 0.9},
                {"target_id": "k4", "confirm": "да", "relation_type": "неизвестный тип",
                 "confidence": 1.5},
                {"target_id": "k5", "confirm": True, "relation_type": "связано", "confidence": 0.2},
                {"target_id": "k6", "confirm": True, "relation_type": "уточняет", "confidence": 0.6},
                {"target_id": "k6", "confirm": True, "relation_type": "связано", "confidence": 0.8},
            ]
        }
        links = linking.parse_link_response(
            response, "k1", {"k2", "k3", "k4", "k5", "k6"}, VOCAB
        )
        by_target = {link.target_page_id: link for link in links}
        self.assertEqual(set(by_target), {"k2", "k4", "k6"})
        self.assertEqual(by_target["k2"].relation_type, "развивает")
        self.assertEqual(by_target["k2"].confidence, 0.9)
        self.assertEqual(by_target["k2"].reason, "продолжает тему")
        # Неизвестный тип заменяется типом по умолчанию из словаря, confidence клампится.
        self.assertEqual(by_target["k4"].relation_type, knowledge.DEFAULT_RELATION_TYPE)
        self.assertEqual(by_target["k4"].confidence, 1.0)
        # Для одного target остаётся связь с большей уверенностью.
        self.assertEqual(by_target["k6"].relation_type, "связано")
        self.assertEqual(by_target["k6"].confidence, 0.8)
        self.assertTrue(all(link.source_page_id == "k1" for link in links))

    def test_garbage_returns_empty_list(self):
        self.assertEqual(linking.parse_link_response(None, "k1", {"k2"}, VOCAB), [])
        self.assertEqual(linking.parse_link_response("строка", "k1", {"k2"}, VOCAB), [])
        self.assertEqual(linking.parse_link_response({"links": "x"}, "k1", {"k2"}, VOCAB), [])
        self.assertEqual(
            linking.parse_link_response([{"target_id": "k2"}], "k1", {"k2"}, VOCAB)[0].relation_type,
            knowledge.DEFAULT_RELATION_TYPE,
        )
        self.assertEqual(linking.parse_link_response([], "k1", {"k2"}, VOCAB), [])

    def test_confirm_links_builds_payload_and_calls_llm(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db_path = Path(tmp.name) / "assistant.db"
        source = knowledge.upsert_item(
            "k1", "kb-db", title="Отчёты в 1С", body="Сдавать до 25 числа",
            tags=("работа",), db_path=db_path,
        )
        knowledge.upsert_item(
            "k2", "kb-db", title="Сроки отчётности 1С", body="Отчеты в 1С до 25 числа",
            tags=("работа",), db_path=db_path,
        )
        candidates = linking.find_link_candidates(source, db_path=db_path)
        seen = {}

        def fake_llm(payload):
            seen["payload"] = payload
            return {"links": [{"target_id": "k2", "confirm": True,
                               "relation_type": "развивает", "confidence": 0.85}]}

        links = linking.confirm_links(source, candidates, llm_fn=fake_llm, vocabulary=VOCAB)
        self.assertEqual(seen["payload"]["source"]["id"], "k1")
        self.assertEqual(seen["payload"]["candidates"][0]["id"], "k2")
        self.assertIn("основано", seen["payload"]["relation_types"])
        self.assertEqual(len(links), 1)
        self.assertEqual(links[0].relation_type, "развивает")
        self.assertEqual(linking.confirm_links(source, [], llm_fn=fake_llm, vocabulary=VOCAB), [])


class ApplyLinksTests(LinkingTestsBase):
    def test_apply_writes_typed_relation_and_mirrors_to_notion(self):
        self._sample_items()
        links = [
            linking.ConfirmedLink("k1", "k2", "развивает", 0.9, "тема"),
            linking.ConfirmedLink("k1", "k3", "связано", 0.7, ""),
        ]
        with mock.patch.object(linking.notion, "set_page_relations") as set_relations:
            added = linking.apply_links("k1", links, vocabulary=VOCAB, db_path=self.db_path)
        self.assertEqual(len(added), 2)
        self.assertEqual(
            [(r["target_page_id"], r["relation_type"]) for r in (
                {"target_page_id": rel.target_page_id, "relation_type": rel.relation_type}
                for rel in knowledge.list_relations("k1", db_path=self.db_path)
            )],
            [("k2", "развивает"), ("k3", "связано")],
        )
        self.assertEqual(set(knowledge.related_ids("k2", db_path=self.db_path)), {"k1"})
        set_relations.assert_called_once()
        args = set_relations.call_args.args
        self.assertEqual(args[0], "k1")
        self.assertEqual(set(args[1]), {"k2", "k3"})

    def test_apply_is_idempotent_and_skips_invalid_type(self):
        self._sample_items()
        link = linking.ConfirmedLink("k1", "k2", "развивает", 0.9, "")
        with mock.patch.object(linking.notion, "set_page_relations") as set_relations:
            first = linking.apply_links("k1", [link], vocabulary=VOCAB, db_path=self.db_path)
            second = linking.apply_links("k1", [link], vocabulary=VOCAB, db_path=self.db_path)
        self.assertEqual(len(first), 1)
        self.assertEqual(second, [])
        set_relations.assert_called_once()

        bad = linking.ConfirmedLink("k1", "k3", "запрещённый", 0.9, "")
        self.assertEqual(
            linking.apply_links("k1", [bad], vocabulary=VOCAB, db_path=self.db_path), []
        )

    def test_notion_failure_does_not_lose_local_links(self):
        self._sample_items()
        link = linking.ConfirmedLink("k1", "k2", "развивает", 0.9, "")
        with mock.patch.object(
            linking.notion, "set_page_relations", side_effect=RuntimeError("notion down")
        ):
            added = linking.apply_links("k1", [link], vocabulary=VOCAB, db_path=self.db_path)
        self.assertEqual(len(added), 1)
        self.assertEqual(knowledge.related_ids("k1", db_path=self.db_path), ("k2",))


class LinkKnowledgeItemTests(LinkingTestsBase):
    def test_full_cycle(self):
        self._sample_items()
        item = knowledge.get_item("k1", db_path=self.db_path)
        seen = {}

        def fake_llm(payload):
            seen["candidate_ids"] = [c["id"] for c in payload["candidates"]]
            return {"links": [
                {"target_id": "k2", "confirm": True, "relation_type": "развивает",
                 "confidence": 0.88, "reason": "продолжение"}
            ]}

        with mock.patch.object(linking.notion, "set_page_relations") as set_relations:
            result = linking.link_knowledge_item(
                item, llm_fn=fake_llm, vocabulary=VOCAB, db_path=self.db_path
            )
        self.assertEqual(seen["candidate_ids"], ["k2"])
        self.assertEqual([c.page_id for c in result.candidates], ["k2"])
        self.assertEqual(len(result.confirmed), 1)
        self.assertEqual(len(result.added), 1)
        self.assertEqual(result.added[0].relation_type, "развивает")
        set_relations.assert_called_once_with("k1", ["k2"])
        self.assertEqual(knowledge.related_ids("k1", db_path=self.db_path), ("k2",))

    def test_no_candidates_does_not_call_llm(self):
        self._add("k1", "Рецепт борща", body="Свекла, капуста.")
        item = knowledge.get_item("k1", db_path=self.db_path)
        calls = []
        result = linking.link_knowledge_item(
            item, llm_fn=lambda payload: calls.append(1), db_path=self.db_path
        )
        self.assertEqual(calls, [])
        self.assertEqual(result.candidates, ())
        self.assertEqual(result.added, ())


class LlmConfirmLinksTests(unittest.TestCase):
    def test_llm_confirms_links_json(self):
        captured = {}

        class FakeCompletions:
            def create(self, **kwargs):
                captured["messages"] = kwargs["messages"]
                return types.SimpleNamespace(
                    choices=[types.SimpleNamespace(
                        message=types.SimpleNamespace(
                            content=json.dumps({"links": [{"target_id": "k2", "confirm": True}]})
                        )
                    )]
                )

        fake_client = types.SimpleNamespace(
            chat=types.SimpleNamespace(completions=FakeCompletions())
        )
        with mock.patch.object(llm, "_get_client", return_value=fake_client):
            result = llm.confirm_knowledge_links(
                {"relation_types": ["связано"], "source": {"id": "k1"}, "candidates": []}
            )
        self.assertEqual(result["links"][0]["target_id"], "k2")
        self.assertIn("relation_types", captured["messages"][0]["content"])

    def test_llm_error_returns_empty_links(self):
        with mock.patch.object(llm, "_get_client", side_effect=RuntimeError("down")):
            result = llm.confirm_knowledge_links({"relation_types": [], "source": {}, "candidates": []})
        self.assertEqual(result, {"links": []})


if __name__ == "__main__":
    unittest.main()
