"""Тесты 1.5: проверка схемы Notion на старте."""
import unittest
from unittest import mock

from services import notion

TASK_PROPS = {
    "Задача": {"type": "title"},
    "Категория": {"type": "select"},
    "Теги": {"type": "multi_select"},
    "Дата": {"type": "date"},
    "Статус": {"type": "status"},
    "Изолированно": {"type": "checkbox"},
    "Обработано ИИ": {"type": "checkbox"},
    "Изменено": {"type": "last_edited_time"},
    "Дата создания": {"type": "created_time"},
    "Проект": {"type": "select"},
}


class SchemaValidationTests(unittest.TestCase):
    def test_validate_database_schema_ok(self):
        with mock.patch.object(notion, "_request", return_value={"properties": TASK_PROPS}):
            problems = notion.validate_database_schema("db", notion.TASK_REQUIRED_PROPERTIES)
        self.assertEqual(problems, [])

    def test_missing_property_is_reported(self):
        props = dict(TASK_PROPS)
        del props["Статус"]
        with mock.patch.object(notion, "_request", return_value={"properties": props}):
            problems = notion.validate_database_schema("db", notion.TASK_REQUIRED_PROPERTIES)
        self.assertEqual(len(problems), 1)
        self.assertIn("Статус", problems[0])
        self.assertIn("нет свойства", problems[0])

    def test_wrong_type_is_reported(self):
        props = dict(TASK_PROPS)
        props["Дата"] = {"type": "rich_text"}
        with mock.patch.object(notion, "_request", return_value={"properties": props}):
            problems = notion.validate_database_schema("db", notion.TASK_REQUIRED_PROPERTIES)
        self.assertTrue(any("Дата" in p and "rich_text" in p for p in problems))

    def test_missing_project_property_is_reported(self):
        props = dict(TASK_PROPS)
        del props["Проект"]
        with mock.patch.object(notion, "_request", return_value={"properties": props}):
            problems = notion.validate_database_schema("db", notion.TASK_REQUIRED_PROPERTIES)
        self.assertTrue(any("Проект" in p and "нет свойства" in p for p in problems))

    def test_empty_database_id_reported(self):
        self.assertTrue(notion.validate_database_schema("", notion.TASK_REQUIRED_PROPERTIES))

    def test_check_schemas_ok(self):
        with mock.patch.object(notion, "_request", return_value={"properties": TASK_PROPS}), \
             mock.patch.object(notion.config, "NOTION_DB_ID", "tasks-db"), \
             mock.patch.object(notion.config, "KNOWLEDGE_DB_ID", None):
            self.assertEqual(notion.check_schemas(), [])

    def test_check_schemas_reports_notion_error_without_raising(self):
        err = notion.NotionAPIError("GET", "/databases/tasks-db", 403, "Unauthorized")
        with mock.patch.object(notion, "_request", side_effect=err), \
             mock.patch.object(notion.config, "NOTION_DB_ID", "tasks-db"), \
             mock.patch.object(notion.config, "KNOWLEDGE_DB_ID", None):
            problems = notion.check_schemas()
        self.assertEqual(len(problems), 1)
        self.assertIn("не удалось проверить схему", problems[0])
        self.assertIn("Unauthorized", problems[0])

    def test_check_schemas_checks_knowledge_db_when_set(self):
        knowledge_props = {
            "Тезис": {"type": "title"},
            "Тип": {"type": "select"},
            "Статус": {"type": "select"},
            "Теги": {"type": "multi_select"},
            "Связи": {"type": "relation", "relation": {"type": "dual_property"}},
            "Проект": {"type": "select"},
            # нет «Источник»
        }

        def fake_request(method, path, payload=None, params=None):
            if path == "/databases/tasks-db":
                return {"properties": TASK_PROPS}
            if path == "/databases/kb-db":
                return {"properties": knowledge_props}
            raise AssertionError(path)

        with mock.patch.object(notion, "_request", side_effect=fake_request), \
             mock.patch.object(notion.config, "NOTION_DB_ID", "tasks-db"), \
             mock.patch.object(notion.config, "KNOWLEDGE_DB_ID", "kb-db"):
            problems = notion.check_schemas()
        self.assertTrue(any("База знаний" in p and "Источник" in p for p in problems))

    def test_knowledge_schema_ok_with_dual_relation(self):
        knowledge_props = {
            "Тезис": {"type": "title"},
            "Тип": {"type": "select"},
            "Статус": {"type": "select"},
            "Теги": {"type": "multi_select"},
            "Связи": {"type": "relation", "relation": {"type": "dual_property"}},
            "Проект": {"type": "select"},
            "Источник": {"type": "relation"},
        }
        with mock.patch.object(notion, "_request", return_value={"properties": knowledge_props}):
            problems = notion.validate_database_schema(
                "kb-db",
                notion.KNOWLEDGE_REQUIRED_PROPERTIES,
                dual_relations=notion.KNOWLEDGE_DUAL_RELATION_PROPERTIES,
            )
        self.assertEqual(problems, [])

    def test_knowledge_relation_must_be_dual(self):
        knowledge_props = {
            "Тезис": {"type": "title"},
            "Тип": {"type": "select"},
            "Статус": {"type": "select"},
            "Теги": {"type": "multi_select"},
            "Связи": {"type": "relation", "relation": {"type": "single_property"}},
            "Проект": {"type": "select"},
            "Источник": {"type": "relation"},
        }
        with mock.patch.object(notion, "_request", return_value={"properties": knowledge_props}):
            problems = notion.validate_database_schema(
                "kb-db",
                notion.KNOWLEDGE_REQUIRED_PROPERTIES,
                dual_relations=notion.KNOWLEDGE_DUAL_RELATION_PROPERTIES,
            )
        self.assertTrue(any("Связи" in p and "двусторонн" in p for p in problems))

    def test_check_schemas_without_task_db(self):
        with mock.patch.object(notion.config, "NOTION_DB_ID", None), \
             mock.patch.object(notion.config, "KNOWLEDGE_DB_ID", None):
            problems = notion.check_schemas()
        self.assertTrue(any("NOTION_DATABASE_ID" in p for p in problems))


if __name__ == "__main__":
    unittest.main()
