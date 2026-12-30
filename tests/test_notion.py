"""Тесты Notion-клиента: ретраи, ошибки, пагинация, блоки, фильтр поиска."""
import json
import unittest
from unittest import mock

from services import notion


class FakeResponse:
    def __init__(self, status_code=200, payload=None, text=None, headers=None):
        self.status_code = status_code
        self.headers = headers or {}
        if payload is not None:
            self.text = json.dumps(payload)
        else:
            self.text = text or ""
        self.content = self.text.encode("utf-8")

    def json(self):
        return json.loads(self.text)


class RequestLayerTests(unittest.TestCase):
    def setUp(self):
        for patcher in (
            mock.patch.object(notion.config, "NOTION_TOKEN", "test-token"),
            mock.patch.object(notion.config, "NOTION_DB_ID", "db-id"),
            mock.patch.object(notion.config, "KNOWLEDGE_DB_ID", "kb-id"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_raises_notion_api_error_on_400(self):
        response = FakeResponse(400, {"message": "validation_error: bad filter"})
        with mock.patch.object(notion, "_raw_request", return_value=response):
            with self.assertRaises(notion.NotionAPIError) as ctx:
                notion._request("POST", "/databases/x/query", payload={})
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertIn("validation_error", str(ctx.exception))

    def test_retries_429_and_returns_result(self):
        first = FakeResponse(429, {"message": "rate limited"}, headers={"Retry-After": "0"})
        second = FakeResponse(200, {"ok": True})
        with mock.patch.object(notion, "_raw_request", side_effect=[first, second]) as raw, \
             mock.patch.object(notion.time, "sleep") as sleep:
            data = notion._request("GET", "/users/me")
        self.assertEqual(data, {"ok": True})
        self.assertEqual(raw.call_count, 2)
        self.assertTrue(sleep.called)

    def test_does_not_retry_non_retryable_error(self):
        response = FakeResponse(400, {"message": "bad"})
        with mock.patch.object(notion, "_raw_request", return_value=response) as raw, \
             mock.patch.object(notion.time, "sleep") as sleep:
            with self.assertRaises(notion.NotionAPIError):
                notion._request("GET", "/users/me")
        self.assertEqual(raw.call_count, 1)
        sleep.assert_not_called()

    def test_network_error_becomes_notion_api_error(self):
        import requests

        with mock.patch.object(notion, "_raw_request", side_effect=requests.ConnectionError("boom")), \
             mock.patch.object(notion.time, "sleep"):
            with self.assertRaises(notion.NotionAPIError) as ctx:
                notion._request("GET", "/users/me")
        self.assertIsNone(ctx.exception.status_code)

    def test_requires_notion_token(self):
        with mock.patch.object(notion.config, "NOTION_TOKEN", None):
            with self.assertRaises(notion.NotionConfigError):
                notion._request("GET", "/users/me")


class QueryDatabaseTests(unittest.TestCase):
    def test_follows_pagination(self):
        page1 = {"results": [{"id": "1"}], "has_more": True, "next_cursor": "cursor-1"}
        page2 = {"results": [{"id": "2"}], "has_more": False}
        with mock.patch.object(notion, "_request", side_effect=[page1, page2]) as req:
            results = notion.query_database("db-id", {"filter": {}})
        self.assertEqual([r["id"] for r in results], ["1", "2"])
        first_payload = req.call_args_list[0].kwargs["payload"]
        second_payload = req.call_args_list[1].kwargs["payload"]
        self.assertNotIn("start_cursor", first_payload)
        self.assertEqual(second_payload["start_cursor"], "cursor-1")

    def test_single_page(self):
        page = {"results": [{"id": "1"}], "has_more": False}
        with mock.patch.object(notion, "_request", return_value=page):
            results = notion.query_database("db-id")
        self.assertEqual(len(results), 1)

    def test_requires_database_id(self):
        with self.assertRaises(notion.NotionConfigError):
            notion.query_database("", {})


class PageContentTests(unittest.TestCase):
    def test_collects_text_and_nested_blocks(self):
        blocks = {
            "page": [
                {"id": "b1", "type": "heading_1", "has_children": False,
                 "heading_1": {"rich_text": [{"plain_text": "Заголовок"}]}},
                {"id": "b2", "type": "bulleted_list_item", "has_children": True,
                 "bulleted_list_item": {"rich_text": [{"plain_text": "Пункт"}]}},
                {"id": "b3", "type": "image", "has_children": False},
            ],
            "b2": [
                {"id": "b4", "type": "paragraph", "has_children": False,
                 "paragraph": {"rich_text": [{"plain_text": "Вложенный текст"}]}},
            ],
        }

        def fake_request(method, path, payload=None, params=None):
            if path == "/blocks/page/children":
                return {"results": blocks["page"], "has_more": False}
            if path == "/blocks/b2/children":
                return {"results": blocks["b2"], "has_more": False}
            raise AssertionError(f"unexpected path: {path}")

        with mock.patch.object(notion, "_request", side_effect=fake_request):
            text = notion.get_page_content("page")
        self.assertEqual(text, "Заголовок\nПункт\nВложенный текст")

    def test_block_list_paginates(self):
        first = {"results": [{"id": "a"}], "has_more": True, "next_cursor": "c1"}
        second = {"results": [{"id": "b"}], "has_more": False}
        with mock.patch.object(notion, "_request", side_effect=[first, second]) as req:
            blocks = notion._list_block_children("page-id")
        self.assertEqual([b["id"] for b in blocks], ["a", "b"])
        self.assertEqual(req.call_args_list[1].kwargs["params"]["start_cursor"], "c1")


class TextBlocksTests(unittest.TestCase):
    def test_long_text_is_split_without_loss(self):
        text = "а" * 4500
        blocks = notion.text_to_paragraph_blocks(text)
        self.assertEqual(len(blocks), 3)
        contents = [b["paragraph"]["rich_text"][0]["text"]["content"] for b in blocks]
        self.assertEqual("".join(contents), text)
        self.assertTrue(all(len(c) <= notion.TEXT_LIMIT for c in contents))

    def test_newlines_become_separate_paragraphs(self):
        blocks = notion.text_to_paragraph_blocks("Первая\n\nВторая")
        self.assertEqual(len(blocks), 3)
        self.assertEqual(blocks[0]["paragraph"]["rich_text"][0]["text"]["content"], "Первая")
        self.assertEqual(blocks[1]["paragraph"]["rich_text"], [])
        self.assertEqual(blocks[2]["paragraph"]["rich_text"][0]["text"]["content"], "Вторая")


class SearchTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(notion.config, "NOTION_DB_ID", "db-id")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_text_search_uses_title_filter(self):
        captured = {}

        def fake_request(method, path, payload=None, params=None):
            captured["payload"] = payload
            return {"results": [], "has_more": False}

        with mock.patch.object(notion, "_request", side_effect=fake_request):
            notion.search_advanced(text_query="отчет")
        text_filter = captured["payload"]["filter"]["and"][0]
        self.assertEqual(text_filter["property"], "Задача")
        self.assertIn("title", text_filter)
        self.assertNotIn("rich_text", text_filter)

    def test_search_returns_formatted_rows(self):
        page = {
            "id": "p1",
            "url": "https://notion.so/p1",
            "properties": {
                "Задача": {"type": "title", "title": [{"plain_text": "Сдать отчет"}]},
                "Статус": {"type": "status", "status": {"name": "Done"}},
                "Дата": {"type": "date", "date": {"start": "2026-12-30"}},
            },
        }
        with mock.patch.object(notion, "_request", return_value={"results": [page], "has_more": False}):
            rows = notion.search_advanced(due_after="2026-12-01")
        self.assertEqual(rows[0]["title"], "Сдать отчет")
        self.assertEqual(rows[0]["status"], "Done")
        self.assertEqual(rows[0]["date"], "2026-12-30")
        self.assertEqual(rows[0]["url"], "https://notion.so/p1")


class CreateTaskTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(notion.config, "NOTION_DB_ID", "db-id")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_create_task_sends_fields_and_full_text_blocks(self):
        calls = []

        def fake_request(method, path, payload=None, params=None):
            calls.append((method, path, payload))
            return {"id": "new-page", "url": "https://notion.so/new-page"}

        long_text = "строка\n" * 500  # 501 абзац -> больше одного батча
        with mock.patch.object(notion, "_request", side_effect=fake_request):
            page = notion.create_task(
                "Купить хлеб", "Покупки", "2026-12-30", long_text, ["дом"], is_isolated=False
            )

        self.assertEqual(page["id"], "new-page")
        method, path, payload = calls[0]
        self.assertEqual(method, "POST")
        self.assertEqual(path, "/pages")
        props = payload["properties"]
        self.assertEqual(props["Задача"]["title"][0]["text"]["content"], "Купить хлеб")
        self.assertEqual(props["Категория"]["select"]["name"], "Покупки")
        self.assertEqual(props["Дата"]["date"]["start"], "2026-12-30")
        self.assertFalse(props["Изолированно"]["checkbox"])
        self.assertEqual(props["Теги"]["multi_select"], [{"name": "дом"}])
        self.assertEqual(len(payload["children"]), notion.BLOCKS_PER_REQUEST)
        self.assertGreater(len(calls), 1)
        self.assertEqual(calls[1][0], "PATCH")
        self.assertIn("/blocks/new-page/children", calls[1][1])

    def test_create_task_retries_without_project_if_property_missing(self):
        calls = []
        error = notion.NotionAPIError("POST", "/pages", 400, "Проект is not a property that exists.")

        def fake_request(method, path, payload=None, params=None):
            calls.append((method, path, payload))
            if method == "POST" and path == "/pages" and "Проект" in payload["properties"]:
                raise error
            return {"id": "new-page", "url": "https://notion.so/new-page"}

        with mock.patch.object(notion, "_request", side_effect=fake_request):
            page = notion.create_task("Идея отчёта", "Работа", project="Вайп-отчетинг")

        self.assertEqual(page["id"], "new-page")
        self.assertEqual(len(calls), 2)
        self.assertIn("Проект", calls[0][2]["properties"])
        self.assertNotIn("Проект", calls[1][2]["properties"])
        self.assertEqual(
            calls[1][2]["properties"]["Задача"]["title"][0]["text"]["content"],
            "Идея отчёта",
        )

    def test_create_task_reraises_other_notion_errors(self):
        error = notion.NotionAPIError("POST", "/pages", 400, "Категория is not a property that exists.")
        with mock.patch.object(notion, "_request", side_effect=error):
            with self.assertRaises(notion.NotionAPIError):
                notion.create_task("Идея отчёта", project="Вайп-отчетинг")

    def test_create_knowledge_record_requires_db(self):
        with mock.patch.object(notion.config, "KNOWLEDGE_DB_ID", None):
            with self.assertRaises(notion.NotionConfigError):
                notion.create_knowledge_record("t", "c", [], [])


if __name__ == "__main__":
    unittest.main()
