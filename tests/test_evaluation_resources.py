"""SQLite handles must be closed before temporary fixtures are deleted on Windows."""
import sqlite3
import sys
from contextlib import closing
import tempfile
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent / 'fixtures'))
from unittest.mock import patch

from ecommerce import build_demo_database


class ResourceTests(unittest.TestCase):
    def test_test_fixture_builder_immediately_releases_sqlite_handle(self):
        self.check_closed(build_demo_database)

    def check_closed(self, operation, prepare=False):
        real_connect = sqlite3.connect
        connections = []
        def capture(*args, **kwargs):
            conn = real_connect(*args, **kwargs)
            connections.append(conn)
            return conn
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "fixture.db"
            if prepare:
                build_demo_database(path)
            try:
                with patch("ecommerce.sqlite3.connect", side_effect=capture):
                    operation(path)
                self.assertTrue(connections)
                for conn in connections:
                    with self.assertRaisesRegex(sqlite3.ProgrammingError, "closed"):
                        conn.execute("SELECT 1")
            finally:
                for conn in connections:
                    conn.close()


class DiagnosticTests(unittest.TestCase):
    def test_provider_http_error_contains_safe_status_not_credentials(self):
        import asyncio
        import httpx
        from sql_agent.evaluation import evaluate_case, reference_result
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "fixture.db"
            with closing(sqlite3.connect(db)) as conn:
                conn.execute("CREATE TABLE metrics(amount INTEGER)")
                conn.execute("INSERT INTO metrics VALUES (1)")
            sql = "SELECT SUM(amount) FROM metrics"
            case = {"id": "safe", "question": "总金额", "reference_sql": sql,
                    "expected_result": reference_result(db, sql), "answer_format": "scalar"}
            async def broken(question):
                request = httpx.Request("POST", "http://localhost/private?key=secret-123")
                response = httpx.Response(429, request=request, text="private-token")
                response.raise_for_status()
            result = asyncio.run(evaluate_case(case, db, broken))
            self.assertEqual(result["status"], "error")
            self.assertIn("429", result.get("error_hint", ""))
            self.assertNotIn("secret-123", str(result))
            self.assertNotIn("private-token", str(result))

    def test_failed_safety_includes_stage_and_permission_hint(self):
        import time
        from sql_agent.evaluation.jobs import EvaluationJobs
        with tempfile.TemporaryDirectory() as tmp:
            async def broken(db):
                raise PermissionError("private-path")
            jobs = EvaluationJobs(Path(tmp) / "reports", None, broken)
            jobs.start("safety", [], [])
            deadline = time.monotonic() + 6
            while time.monotonic() < deadline:
                result = jobs.snapshot()
                if result["status"] == "failed":
                    break
                time.sleep(.02)
            self.assertEqual(result["status"], "failed")
            self.assertIn("安全回归", result["error"])
            self.assertIn("文件", result["error"])
            self.assertNotIn("private-path", result["error"])
