"""SQLite handles must be closed before temporary fixtures are deleted on Windows."""
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from sql_agent.ecommerce import build_demo_database, get_dashboard

class ResourceTests(unittest.TestCase):
    def test_demo_builder_immediately_releases_sqlite_handle(self):
        self.check_closed(build_demo_database)

    def test_dashboard_immediately_releases_sqlite_handle(self):
        self.check_closed(get_dashboard, prepare=True)

    def check_closed(self, operation, prepare=False):
        # Retain the real connections so GC cannot hide the ownership bug.
        real_connect = sqlite3.connect
        connections=[]
        def capture(*args, **kwargs):
            conn=real_connect(*args, **kwargs)
            connections.append(conn)
            return conn
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'fixture.db'
            if prepare: build_demo_database(path)
            try:
                with patch('sql_agent.ecommerce.sqlite3.connect',side_effect=capture):
                    operation(path)
                self.assertTrue(connections)
                for conn in connections:
                    with self.assertRaisesRegex(sqlite3.ProgrammingError, 'closed'):
                        conn.execute('SELECT 1')
            finally:
                for conn in connections:
                    conn.close()

class DiagnosticTests(unittest.TestCase):
    def test_provider_http_error_contains_safe_status_not_credentials(self):
        import asyncio
        import httpx
        from sql_agent.evaluation import evaluate_case, load_cases
        with tempfile.TemporaryDirectory() as tmp:
            db = build_demo_database(Path(tmp)/'fixture.db')
            async def broken(question):
                request = httpx.Request('POST','http://localhost/private?key=secret-123')
                response = httpx.Response(429,request=request,text='private-token')
                response.raise_for_status()
            result = asyncio.run(evaluate_case(load_cases()[0],db,broken))
            self.assertEqual(result['status'],'error')
            self.assertIn('429',result.get('error_hint',''))
            self.assertNotIn('secret-123',str(result))
            self.assertNotIn('private-token',str(result))

    def test_failed_safety_includes_stage_and_permission_hint(self):
        import time
        from sql_agent.evaluation.jobs import EvaluationJobs
        with tempfile.TemporaryDirectory() as tmp:
            async def broken(db):
                raise PermissionError('private-path')
            jobs = EvaluationJobs(Path(tmp)/'reports',None,broken)
            jobs.start('safety',[],[])
            deadline=time.monotonic()+6
            while time.monotonic()<deadline:
                result=jobs.snapshot()
                if result['status']=='failed':break
                time.sleep(.02)
            self.assertEqual(result['status'],'failed')
            self.assertIn('安全回归',result['error'])
            self.assertIn('文件',result['error'])
            self.assertNotIn('private-path',result['error'])
