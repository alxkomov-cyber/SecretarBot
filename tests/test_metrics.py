"""Тесты 4.6: метрики качества (доля ответов QA, сироты, дубли), /metrics и CI."""
import json
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

import config
import main
from core import knowledge, metrics, qa, search_index, storage
from scripts import ci_check

ROOT = Path(__file__).resolve().parent.parent


class QaMetricsBase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db_path = Path(tmp.name) / "assistant.db"


class MigrationV12Tests(QaMetricsBase):
    def test_migration_v12_qa_log_table(self):
        storage.init_db(self.db_path)
        with storage.connect(self.db_path) as conn:
            names = {
                row["name"]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
            version = conn.execute("PRAGMA user_version").fetchone()[0]
        self.assertGreaterEqual(version, 12)
        self.assertEqual(version, storage.MIGRATIONS[-1][0])
        self.assertIn("qa_log", names)


class QaMetricsTests(QaMetricsBase):
    def test_log_and_stats(self):
        self.assertEqual(
            metrics.qa_stats(db_path=self.db_path),
            {"total": 0, "answered": 0, "unknown": 0, "answer_rate": 0.0},
        )
        metrics.log_qa_answer(
            "вопрос 1", True, 2, created_at="2026-12-29T10:00:00+00:00",
            db_path=self.db_path,
        )
        metrics.log_qa_answer(
            "вопрос 2", False, created_at="2026-12-29T11:00:00+00:00",
            db_path=self.db_path,
        )
        metrics.log_qa_answer("   ", True, db_path=self.db_path)  # пустой не пишется
        stats = metrics.qa_stats(db_path=self.db_path)
        self.assertEqual(stats["total"], 2)
        self.assertEqual(stats["answered"], 1)
        self.assertEqual(stats["unknown"], 1)
        self.assertEqual(stats["answer_rate"], 0.5)

        recent = metrics.qa_stats(
            db_path=self.db_path, since="2026-12-29T10:30:00+00:00"
        )
        self.assertEqual(recent, {"total": 1, "answered": 0, "unknown": 1, "answer_rate": 0.0})

    def test_qa_answer_question_logs_answer_rate(self):
        search_index.index_document(
            "p1", "knowledge", title="Отель в Сочи",
            body="Мы бронировали отель «Море» в Сочи, 12000 рублей за ночь.",
            url="https://notion.so/p1", db_path=self.db_path,
        )
        answer = qa.answer_question(
            "в каком отеле мы жили", db_path=self.db_path,
            answer_fn=lambda q, c: "Отель «Море» [1].",
        )
        self.assertTrue(answer.found)
        stats = metrics.qa_stats(db_path=self.db_path)
        self.assertEqual(stats["total"], 1)
        self.assertEqual(stats["answered"], 1)
        self.assertEqual(stats["answer_rate"], 1.0)

        unknown = qa.answer_question(
            "курс биткоина на марс", db_path=self.db_path,
            answer_fn=lambda q, c: "не должно вызываться",
        )
        self.assertFalse(unknown.found)

        def boom(q, c):
            raise RuntimeError("llm down")

        failed = qa.answer_question("отель", db_path=self.db_path, answer_fn=boom)
        self.assertFalse(failed.found)
        # Пустой запрос не пишется в журнал метрик.
        qa.answer_question("   ", db_path=self.db_path)
        stats = metrics.qa_stats(db_path=self.db_path)
        self.assertEqual(stats["total"], 3)
        self.assertEqual(stats["answered"], 1)
        self.assertEqual(stats["answer_rate"], 0.333)

    def test_metric_logging_failure_does_not_break_qa(self):
        search_index.index_document(
            "p1", "knowledge", title="Отель в Сочи",
            body="Отель «Море» в Сочи.", db_path=self.db_path,
        )
        with mock.patch.object(
            qa.metrics, "log_qa_answer", side_effect=RuntimeError("db down")
        ):
            answer = qa.answer_question(
                "отель", db_path=self.db_path, answer_fn=lambda q, c: "Ответ [1]."
            )
        self.assertTrue(answer.found)


class KnowledgeHealthTests(QaMetricsBase):
    def _add(self, page_id, title, *, body="", status=knowledge.STATUS_ACTUAL):
        knowledge.upsert_item(
            page_id, "kb-db", title=title, status=status,
            blocks=[{"type": "paragraph", "text": body}] if body else [],
            body=body, db_path=self.db_path,
        )

    def test_knowledge_health_counts(self):
        self._add("k1", "Отчёт по налогам")
        self._add("k2", "Рецепт борща")
        knowledge.add_relation("k1", "k2", "связано", db_path=self.db_path)
        self._add("k3", "Старое правило", status=knowledge.STATUS_OUTDATED)
        self._add("k4", "Правила парковки")
        self._add("k5", "Отчёты в 1С сдаются до 25 числа",
                  body="Отчеты в 1С сдаются до 25 числа")
        self._add("k6", "Отчетность в 1С: сроки сдачи отчетов",
                  body="Отчеты в 1С сдаются до 25 числа")

        health = metrics.knowledge_health(db_path=self.db_path)
        self.assertEqual(health["total"], 6)
        self.assertEqual(health["duplicates"], 1)
        self.assertEqual(health["orphans"], 1)   # k4
        self.assertEqual(health["outdated"], 1)  # k3
        self.assertEqual(health["links"], 1)
        self.assertEqual(health["orphan_rate"], round(1 / 6, 3))
        self.assertEqual(health["duplicate_rate"], round(1 / 6, 3))

    def test_collect_and_format_empty(self):
        data = metrics.collect_metrics(db_path=self.db_path)
        self.assertEqual(data["qa"]["total"], 0)
        self.assertEqual(data["knowledge"]["total"], 0)
        text = metrics.format_metrics(data)
        self.assertIn("📈 Метрики качества", text)
        self.assertIn("доля ответов 0.0%", text)
        self.assertIn("сирот: 0", text)
        self.assertIn("дублей: 0", text)
        self.assertEqual(
            metrics.build_metrics_text(db_path=self.db_path), text
        )


class MetricsFlowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db_path = Path(tmp.name) / "assistant.db"
        for patcher in (
            mock.patch.object(config, "DB_PATH", self.db_path),
            mock.patch.object(config, "ALLOWED_USER_ID", "123"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.context = types.SimpleNamespace(
            bot=types.SimpleNamespace(send_message=mock.AsyncMock()),
            args=[],
        )
        self.client = main.app.test_client()

    def _update(self, user_id=123):
        return types.SimpleNamespace(
            effective_user=types.SimpleNamespace(id=user_id),
            effective_chat=types.SimpleNamespace(id=user_id),
        )

    async def test_cmd_metrics_and_denied(self):
        await main.cmd_metrics(self._update(), self.context)
        text = self.context.bot.send_message.await_args.kwargs["text"]
        self.assertIn("📈 Метрики качества", text)
        self.assertIn("доля ответов", text)

        self.context.bot.send_message.reset_mock()
        await main.cmd_metrics(self._update(user_id=999), self.context)
        self.context.bot.send_message.assert_not_awaited()

    def test_metrics_route_json_and_token(self):
        metrics.log_qa_answer("отель", True, 1, db_path=self.db_path)
        with mock.patch.object(config, "DASHBOARD_TOKEN", None):
            response = self.client.get("/metrics")
        self.assertEqual(response.status_code, 200)
        data = json.loads(response.get_data(as_text=True))
        self.assertEqual(data["qa"]["total"], 1)
        self.assertEqual(data["qa"]["answer_rate"], 1.0)
        self.assertIn("knowledge", data)

        with mock.patch.object(config, "DASHBOARD_TOKEN", "secret"):
            self.assertEqual(self.client.get("/metrics").status_code, 403)
            ok = self.client.get("/metrics?token=secret")
        self.assertEqual(ok.status_code, 200)


class CiTests(unittest.TestCase):
    def test_ci_sources_compile(self):
        sources = ci_check.find_sources()
        names = {path.relative_to(ROOT).as_posix() for path in sources}
        self.assertIn("core/metrics.py", names)
        self.assertIn("tests/test_metrics.py", names)
        self.assertIn("scripts/ci_check.py", names)
        self.assertFalse(any("__pycache__" in name for name in names))
        self.assertEqual(ci_check.compile_sources(), [])

    def test_ci_workflow_and_script_exist(self):
        script = ROOT / "scripts" / "ci_check.py"
        workflow = ROOT / ".github" / "workflows" / "ci.yml"
        self.assertTrue(script.exists())
        self.assertTrue(workflow.exists())
        script_text = script.read_text(encoding="utf-8")
        self.assertIn("unittest", script_text)
        self.assertIn("compile_sources", script_text)
        workflow_text = workflow.read_text(encoding="utf-8")
        self.assertIn("scripts/ci_check.py", workflow_text)
        self.assertIn("working-directory: Version2", workflow_text)


if __name__ == "__main__":
    unittest.main()
