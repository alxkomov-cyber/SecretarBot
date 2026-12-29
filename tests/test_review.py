"""Тесты 3.6: очередь обзора /review — дубли, сироты, устаревшее; действия и кнопки."""
import json
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

import config
import main
from core import knowledge, linking, review
from core.vocabulary import Vocabulary

VOCAB = Vocabulary(
    categories=("Работа", "Личное", "Входящие"),
    tags=("работа", "отчеты", "дом"),
    relation_types=("связано", "развивает", "уточняет"),
)


class ReviewBase(unittest.TestCase):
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
        sources=(),
        status=knowledge.STATUS_ACTUAL,
        blocks=None,
    ):
        return knowledge.upsert_item(
            page_id,
            "kb-db",
            title=title,
            status=status,
            tags=tags,
            sources=sources,
            blocks=blocks or ([{"type": "paragraph", "text": body}] if body else []),
            body=body,
            url=f"https://notion.so/{page_id}",
            db_path=self.db_path,
        )

    def _seed_queue(self):
        self._add(
            "dup1",
            "Отчёты в 1С сдаются до 25 числа",
            body="Отчеты в 1С сдаются до 25 числа",
            tags=("работа", "отчеты"),
            blocks=[
                {"type": "heading_2", "text": "Сроки"},
                {"type": "paragraph", "text": "Отчеты в 1С сдаются до 25 числа"},
            ],
        )
        self._add(
            "dup2",
            "Отчетность в 1С: сроки сдачи отчетов",
            body="Отчеты в 1С сдаются до 25 числа",
            tags=("работа", "отчеты"),
        )
        self._add("orphan1", "Рецепт борща", body="Свекла, капуста, картофель", tags=("дом",))
        self._add("old1", "Старый адрес офиса", body="Бывший офис на Тверской",
                  status=knowledge.STATUS_OUTDATED)
        self._add("arch1", "Архивная заметка", body="Старое",
                  status=knowledge.STATUS_ARCHIVED)
        self._add("rel1", "Правила парковки у офиса", body="Парковка во дворе")
        self._add("rel2", "Встреча с поставщиком во вторник", body="Обсудили поставки")
        knowledge.add_relation("rel1", "rel2", "связано", db_path=self.db_path)


class ReviewQueueTests(ReviewBase):
    def test_queue_categories_are_disjoint_and_complete(self):
        self._seed_queue()
        queue = review.find_review_queue(db_path=self.db_path)
        self.assertEqual(queue.total, 3)

        self.assertEqual(len(queue.duplicates), 1)
        duplicate = queue.duplicates[0]
        self.assertEqual(duplicate.kind, review.KIND_DUPLICATE)
        self.assertEqual(duplicate.page_id, "dup1")  # основное — более полное
        self.assertEqual(duplicate.related_page_id, "dup2")
        self.assertGreater(duplicate.similarity, 0.0)
        self.assertIn("Дубли", review.format_issue(duplicate))
        self.assertIn("Дубли: 1", review.format_review_summary(queue))

        self.assertEqual([i.page_id for i in queue.orphans], ["orphan1"])
        self.assertEqual(queue.orphans[0].kind, review.KIND_ORPHAN)
        self.assertEqual([i.page_id for i in queue.outdated], ["old1"])
        self.assertEqual(queue.outdated[0].kind, review.KIND_OUTDATED)

    def test_empty_queue(self):
        queue = review.find_review_queue(db_path=self.db_path)
        self.assertEqual(queue.total, 0)
        self.assertIn("Дубли: 0", review.format_review_summary(queue))

    def test_format_and_iter_issues_limit(self):
        self._seed_queue()
        queue = review.find_review_queue(db_path=self.db_path)
        self.assertIn("Отчёты в 1С сдаются до 25 числа", review.format_issue(queue.duplicates[0]))
        self.assertIn("Отчетность в 1С: сроки сдачи отчетов", review.format_issue(queue.duplicates[0]))
        self.assertIn("Старый адрес офиса", review.format_issue(queue.outdated[0]))
        self.assertIn("Рецепт борща", review.format_issue(queue.orphans[0]))
        self.assertEqual(len(list(review.iter_issues(queue, limit_per_category=5))), 3)
        self.assertEqual(list(review.iter_issues(queue, limit_per_category=0)), [])
        self.assertEqual(len(list(review.iter_issues(queue, limit_per_category=1))), 3)


class ReviewActionsTests(ReviewBase):
    def test_link_item_uses_linking_with_confirmation(self):
        self._add("k1", "Отчёты в 1С сдаются до 25 числа", body="Сдать до 25 числа", tags=("работа",))
        self._add("k2", "Сроки сдачи отчётности в 1С", body="Отчеты в 1С: сдать до 25 числа", tags=("работа",))
        seen = {}

        def fake_llm(payload):
            seen["candidate_ids"] = [c["id"] for c in payload["candidates"]]
            return {"links": [{"target_id": "k2", "confirm": True,
                               "relation_type": "уточняет", "confidence": 0.8}]}

        result = review.link_item(
            "k1", llm_fn=fake_llm, vocabulary=VOCAB, notion_sync=False, db_path=self.db_path
        )
        self.assertEqual(seen["candidate_ids"], ["k2"])
        self.assertEqual(len(result.added), 1)
        self.assertEqual(knowledge.related_ids("k1", db_path=self.db_path), ("k2",))
        self.assertEqual(
            knowledge.list_relations("k1", db_path=self.db_path)[0].relation_type, "уточняет"
        )

    def test_link_unknown_item_returns_empty(self):
        result = review.link_item("missing", notion_sync=False, db_path=self.db_path)
        self.assertEqual(result.added, ())
        self.assertEqual(result.candidates, ())

    def test_archive_item(self):
        self._add("k1", "Тезис")
        with mock.patch.object(review.notion, "archive_page") as archive_page:
            self.assertTrue(review.archive_item("k1", db_path=self.db_path))
            self.assertFalse(review.archive_item("k1", db_path=self.db_path))
        archive_page.assert_called_once_with("k1")
        self.assertEqual(
            knowledge.get_item("k1", db_path=self.db_path).status, knowledge.STATUS_ARCHIVED
        )
        self.assertFalse(review.archive_item("missing", db_path=self.db_path))

    def test_archive_item_notion_failure_keeps_status(self):
        self._add("k1", "Тезис")
        with mock.patch.object(
            review.notion, "archive_page", side_effect=RuntimeError("notion down")
        ):
            with self.assertRaises(RuntimeError):
                review.archive_item("k1", db_path=self.db_path)
        self.assertEqual(
            knowledge.get_item("k1", db_path=self.db_path).status, knowledge.STATUS_ACTUAL
        )

    def test_merge_without_duplicate_raises(self):
        self._add("k1", "Рецепт борща", body="Свекла, капуста")
        with self.assertRaises(review.ReviewError):
            review.merge_with_best_duplicate("k1", notion_sync=False, db_path=self.db_path)

    def test_merge_duplicate_merges_blocks_relations_and_archives(self):
        self._add(
            "p1",
            "Отчёты в 1С сдаются до 25 числа",
            body="Старый текст",
            tags=("работа",),
            sources=("s1",),
            blocks=[{"type": "paragraph", "text": "Старый текст"}],
        )
        self._add(
            "p2",
            "Отчетность в 1С: сроки",
            body="Старый текст\nНовый текст",
            tags=("работа", "отчеты"),
            sources=("s1", "s2"),
            blocks=[
                {"type": "paragraph", "text": "Старый текст"},
                {"type": "paragraph", "text": "Новый текст"},
            ],
        )
        self._add("p3", "Правила парковки", body="Парковка во дворе")
        knowledge.add_relation("p2", "p3", "уточняет", db_path=self.db_path)

        with mock.patch.object(review.notion, "update_knowledge_record") as update_record, \
             mock.patch.object(review.notion, "set_page_relations") as set_relations, \
             mock.patch.object(review.notion, "archive_page") as archive_page:
            outcome = review.merge_duplicate("p1", "p2", db_path=self.db_path)

        update_record.assert_called_once()
        self.assertEqual(update_record.call_args.args[0], "p1")
        kwargs = update_record.call_args.kwargs
        self.assertEqual(kwargs["tags"], ["работа", "отчеты"])
        self.assertEqual(kwargs["source_ids"], ["s1", "s2"])
        self.assertEqual(
            kwargs["append_blocks"], [{"type": "paragraph", "text": "Новый текст"}]
        )
        self.assertEqual(outcome.primary_page_id, "p1")
        self.assertEqual(outcome.duplicate_page_id, "p2")
        self.assertEqual(outcome.new_blocks, 1)
        self.assertEqual(outcome.relations_transferred, 1)

        primary = knowledge.get_item("p1", db_path=self.db_path)
        self.assertEqual(primary.tags, ("работа", "отчеты"))
        self.assertEqual(primary.sources, ("s1", "s2"))
        self.assertIn("Новый текст", primary.body)
        self.assertEqual(len(primary.blocks), 2)
        self.assertEqual(knowledge.related_ids("p1", db_path=self.db_path), ("p3",))
        self.assertEqual(knowledge.related_ids("p2", db_path=self.db_path), ())
        self.assertEqual(knowledge.related_ids("p3", db_path=self.db_path), ("p1",))
        self.assertEqual(
            knowledge.get_item("p2", db_path=self.db_path).status,
            knowledge.STATUS_ARCHIVED,
        )
        archive_page.assert_called_once_with("p2")
        set_relations.assert_called_once_with("p1", ["p3"])

    def test_merge_with_best_duplicate_finds_pair(self):
        self._seed_queue()
        with mock.patch.object(review.notion, "update_knowledge_record"), \
             mock.patch.object(review.notion, "set_page_relations"), \
             mock.patch.object(review.notion, "archive_page"):
            outcome = review.merge_with_best_duplicate("dup2", db_path=self.db_path)
        self.assertEqual(outcome.primary_page_id, "dup1")
        self.assertEqual(outcome.duplicate_page_id, "dup2")
        queue = review.find_review_queue(db_path=self.db_path)
        self.assertEqual(queue.duplicates, ())


class ReviewFlowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db_path = Path(tmp.name) / "assistant.db"
        self.vocab_path = Path(tmp.name) / "vocabulary.json"
        self.vocab_path.write_text(
            json.dumps(
                {
                    "categories": ["Работа", "Входящие"],
                    "tags": ["работа", "отчеты"],
                    "relation_types": ["связано", "уточняет"],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        for patcher in (
            mock.patch.object(config, "ALLOWED_USER_ID", "123"),
            mock.patch.object(config, "DB_PATH", self.db_path),
            mock.patch.object(config, "VOCABULARY_PATH", self.vocab_path),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.context = types.SimpleNamespace(
            bot=types.SimpleNamespace(send_message=mock.AsyncMock())
        )

    def _update(self, user_id=123):
        return types.SimpleNamespace(
            effective_user=types.SimpleNamespace(id=user_id),
            effective_chat=types.SimpleNamespace(id=user_id),
        )

    def _callback_update(self, data):
        query = types.SimpleNamespace(
            data=data,
            answer=mock.AsyncMock(),
            edit_message_text=mock.AsyncMock(),
            message=types.SimpleNamespace(message_id=7),
        )
        return types.SimpleNamespace(
            effective_user=types.SimpleNamespace(id=123),
            effective_chat=types.SimpleNamespace(id=123),
            callback_query=query,
        )

    @staticmethod
    def _buttons(reply_markup):
        return [button for row in reply_markup.inline_keyboard for button in row]

    async def test_review_empty_queue(self):
        with mock.patch.object(
            main.review, "find_review_queue", return_value=review.ReviewQueue()
        ):
            await main.cmd_review(self._update(), self.context)
        texts = [call.kwargs["text"] for call in self.context.bot.send_message.await_args_list]
        self.assertIn("пуста", texts[-1])

    async def test_review_shows_summary_and_cards_with_buttons(self):
        queue = review.ReviewQueue(
            duplicates=(
                review.ReviewIssue(
                    kind=review.KIND_DUPLICATE,
                    page_id="p1",
                    title="Основное",
                    detail="совпадает тезис",
                    related_page_id="p2",
                    related_title="Дубль",
                    similarity=0.9,
                ),
            ),
            orphans=(
                review.ReviewIssue(kind=review.KIND_ORPHAN, page_id="o1", title="Сирота"),
            ),
            outdated=(
                review.ReviewIssue(kind=review.KIND_OUTDATED, page_id="u1", title="Старое"),
            ),
        )
        with mock.patch.object(main.review, "find_review_queue", return_value=queue):
            await main.cmd_review(self._update(), self.context)

        calls = self.context.bot.send_message.await_args_list
        texts = [call.kwargs["text"] for call in calls]
        self.assertIn("Собираю", texts[0])
        self.assertIn("Дубли: 1", texts[1])
        self.assertEqual(len(calls), 5)  # статус + сводка + 3 карточки

        duplicate_buttons = self._buttons(calls[2].kwargs["reply_markup"])
        self.assertEqual(
            [b.callback_data for b in duplicate_buttons],
            ["review:link:p1", "review:merge:p2", "review:archive:p2"],
        )
        self.assertEqual(
            [b.text for b in duplicate_buttons],
            ["🔗 Связать", "🔀 Объединить", "🗄 Архивировать"],
        )
        orphan_buttons = self._buttons(calls[3].kwargs["reply_markup"])
        self.assertEqual(
            [b.callback_data for b in orphan_buttons],
            ["review:link:o1", "review:merge:o1", "review:archive:o1"],
        )
        self.assertIn("Сирота", texts[3])
        self.assertIn("Старое", texts[4])

    async def test_review_denied_for_other_user(self):
        with mock.patch.object(main.review, "find_review_queue") as find_queue:
            await main.cmd_review(self._update(user_id=999), self.context)
        find_queue.assert_not_called()
        self.context.bot.send_message.assert_not_awaited()

    async def test_link_callback_reports_added_links(self):
        result = linking.LinkingResult(
            source_page_id="p1",
            added=(linking.ConfirmedLink("p1", "p2", "связано", 0.9),),
        )
        update = self._callback_update("review:link:p1")
        with mock.patch.object(main.review, "link_item", return_value=result) as link_item:
            await main.handle_review_callback(update, self.context)
        link_item.assert_called_once()
        self.assertEqual(link_item.call_args.args[0], "p1")
        update.callback_query.answer.assert_awaited_once_with("Связано: 1")
        edit = update.callback_query.edit_message_text.await_args.kwargs["text"]
        self.assertIn("Добавлено связей: 1", edit)

    async def test_link_callback_without_links_shows_alert(self):
        result = linking.LinkingResult(source_page_id="p1")
        update = self._callback_update("review:link:p1")
        with mock.patch.object(main.review, "link_item", return_value=result):
            await main.handle_review_callback(update, self.context)
        self.assertTrue(update.callback_query.answer.await_args.kwargs.get("show_alert"))
        update.callback_query.edit_message_text.assert_not_awaited()

    async def test_merge_callback_success_and_no_duplicate(self):
        outcome = review.MergeOutcome("p1", "p2", "Основное", "Дубль", 1, 0)
        update = self._callback_update("review:merge:p2")
        with mock.patch.object(
            main.review, "merge_with_best_duplicate", return_value=outcome
        ) as merge:
            await main.handle_review_callback(update, self.context)
        merge.assert_called_once_with("p2")
        update.callback_query.answer.assert_awaited_once_with("Объединено")
        edit = update.callback_query.edit_message_text.await_args.kwargs["text"]
        self.assertIn("Объединено", edit)
        self.assertIn("Основное", edit)

        update2 = self._callback_update("review:merge:p2")
        with mock.patch.object(
            main.review,
            "merge_with_best_duplicate",
            side_effect=review.ReviewError("Дубль не найден — объединять не с чем."),
        ):
            await main.handle_review_callback(update2, self.context)
        self.assertIn("Дубль не найден", update2.callback_query.answer.await_args.args[0])
        self.assertTrue(update2.callback_query.answer.await_args.kwargs.get("show_alert"))

    async def test_archive_callback_success_and_missing(self):
        update = self._callback_update("review:archive:p1")
        with mock.patch.object(main.review, "archive_item", return_value=True) as archive:
            await main.handle_review_callback(update, self.context)
        archive.assert_called_once_with("p1")
        update.callback_query.answer.assert_awaited_once_with("Архивировано")
        self.assertIn(
            "архивировано",
            update.callback_query.edit_message_text.await_args.kwargs["text"],
        )

        update2 = self._callback_update("review:archive:missing")
        with mock.patch.object(main.review, "archive_item", return_value=False):
            await main.handle_review_callback(update2, self.context)
        self.assertIn("не найдено", update2.callback_query.answer.await_args.args[0])
        update2.callback_query.edit_message_text.assert_not_awaited()

    async def test_review_callback_denied_and_invalid(self):
        update = types.SimpleNamespace(
            effective_user=types.SimpleNamespace(id=999),
            effective_chat=types.SimpleNamespace(id=999),
            callback_query=types.SimpleNamespace(
                data="review:archive:p1", answer=mock.AsyncMock(),
                edit_message_text=mock.AsyncMock(), message=types.SimpleNamespace(message_id=7),
            ),
        )
        with mock.patch.object(main.review, "archive_item") as archive:
            await main.handle_review_callback(update, self.context)
        archive.assert_not_called()
        update.callback_query.answer.assert_awaited_once()

        bad = self._callback_update("review:bad")
        await main.handle_review_callback(bad, self.context)
        bad.callback_query.answer.assert_awaited_once()
        self.assertTrue(bad.callback_query.answer.await_args.kwargs.get("show_alert"))


if __name__ == "__main__":
    unittest.main()
