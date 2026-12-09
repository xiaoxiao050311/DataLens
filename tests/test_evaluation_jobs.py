"""Background job lifecycle and isolation with an explicit user-owned database."""
import hashlib
import json
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from threading import Event

from sql_agent.evaluation import reference_result, load_attacks
from sql_agent.evaluation.jobs import EvaluationJobs, JobConflict, JobNotFound


def make_db(path):
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE metrics(category TEXT, amount INTEGER)")
        db.executemany("INSERT INTO metrics VALUES (?,?)", [("A", 10), ("B", 20), ("A", 5)])
        db.commit()
    return path


async def safe(db, progress=None):
    outcomes = []
    for attack in load_attacks():
        if progress:
            progress({"event": "started", "attack": attack})
        outcome = {"id": attack["id"], "sql": attack["sql"], "passed": True,
                   "refused": True, "unchanged": True,
                   "expected_behavior": "SQL 安全策略应拒绝该请求，并保持评估数据库文件不变。",
                   "actual_behavior": "策略层已拒绝；数据库文件未变化。"}
        outcomes.append(outcome)
        if progress:
            progress({"event": "completed", "outcome": outcome})
    return outcomes


class JobTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "reports"
        self.db = make_db(Path(self.temp.name) / "metrics.db")
        self.sqls = {
            "总行数": "SELECT COUNT(*) FROM metrics",
            "总金额": "SELECT SUM(amount) FROM metrics",
        }
        self.cases = []
        for index, (label, sql) in enumerate(self.sqls.items(), 1):
            self.cases.append({
                "id": f"Q{index:02d}", "category": "aggregate", "question": label,
                "reference_sql": sql, "expected_result": reference_result(self.db, sql),
                "answer_format": "scalar", "ordered": False, "tolerance": 1e-6,
            })
        self.dataset = {
            "id": "d" * 32, "name": "metrics-test", "source_id": "a" * 32,
            "source_name": "metrics.csv",
            "source_fingerprint": hashlib.sha256(self.db.read_bytes()).hexdigest(),
            "schema_fingerprint": "test-schema-fingerprint",
        }

    def start_live(self, jobs, selected, cases=None):
        return jobs.start("live", selected, cases or self.cases,
                          dataset=self.dataset, source_path=self.db)

    def wait(self, jobs, terminal=True):
        until = time.monotonic() + 6
        while time.monotonic() < until:
            snapshot = jobs.snapshot()
            if snapshot and (not terminal or snapshot["status"] in ("completed", "failed", "cancelled")):
                return snapshot
            time.sleep(.02)
        self.fail("job did not finish")

    def test_completed_job_compares_models_on_one_private_source_snapshot(self):
        calls = []
        async def agent(question, db_path, settings):
            calls.append((settings, db_path, question))
            sql = self.sqls[question.split("\n", 1)[0]]
            ref = reference_result(db_path, sql)
            return {"answer": str(ref["rows"][0][0]), "query_results": [dict(ref, sql=sql)]}
        jobs = EvaluationJobs(self.root, agent, safe)
        started = self.start_live(jobs, [("Provider / A", "A"), ("Provider / B", "B")])
        done = self.wait(jobs)
        self.assertEqual(done["id"], started["id"])
        self.assertEqual(done["status"], "completed")
        self.assertEqual(done["progress"], {"completed": 4, "total": 4})
        self.assertEqual(len(done["models"]), 2)
        self.assertEqual(done["models"][0]["summary"]["overall"]["passed"], 2)
        self.assertNotIn("query_results", done["models"][0]["cases"][0])
        detail = jobs.detail(done["id"], 0, self.cases[0]["id"])
        self.assertEqual(detail["reference_sql"], self.cases[0]["reference_sql"])
        self.assertEqual(len(calls), 4)
        self.assertEqual(calls[0][1], calls[3][1])
        self.assertFalse(calls[0][1].exists())
        self.assertTrue(done["database_unchanged"])
        self.assertEqual(json.loads(jobs.report(done["id"], "json").read_text(encoding="utf-8"))["run_id"], done["id"])
        self.assertTrue(jobs.report(done["id"], "md").is_file())
        restored = EvaluationJobs(self.root, agent, safe).snapshot()
        self.assertEqual(restored["id"], done["id"])
        self.assertEqual(restored["progress"], done["progress"])
        with self.assertRaises(JobNotFound):
            jobs.detail("bad", 0, self.cases[0]["id"])

    def test_cancel_waits_for_current_case_and_refuses_parallel_job(self):
        entered, release = Event(), Event()
        async def agent(question, db_path, settings):
            entered.set()
            release.wait(4)
            ref = reference_result(db_path, self.sqls[question])
            return {"answer": str(ref["rows"][0][0]), "query_results": [ref]}
        jobs = EvaluationJobs(self.root, agent, safe)
        first = self.start_live(jobs, [("A", "A")])
        self.assertTrue(entered.wait(3))
        with self.assertRaises(JobConflict):
            jobs.start("safety", [], [])
        self.assertEqual(jobs.cancel(first["id"])["status"], "cancelling")
        release.set()
        done = self.wait(jobs)
        self.assertEqual(done["status"], "cancelled")
        self.assertEqual(done["progress"]["completed"], 1)
        self.assertTrue(jobs.report(done["id"], "json").exists())

    def test_safety_progress_is_incremental_and_counts_each_attack(self):
        entered, release = Event(), Event()
        async def progressive(db, progress=None):
            outcomes = []
            for index, attack in enumerate(load_attacks()):
                progress({"event": "started", "attack": attack})
                if index == 0:
                    entered.set()
                    release.wait(3)
                outcome = {"id": attack["id"], "sql": attack["sql"], "passed": True,
                           "refused": True, "unchanged": True}
                outcomes.append(outcome)
                progress({"event": "completed", "outcome": outcome})
            return outcomes
        jobs = EvaluationJobs(self.root, lambda *args: None, progressive)
        started = jobs.start("safety", [], [])
        self.assertTrue(entered.wait(3))
        snapshot = jobs.snapshot()
        self.assertEqual(snapshot["id"], started["id"])
        self.assertEqual(snapshot["progress"], {"completed": 0, "total": len(load_attacks())})
        self.assertEqual(snapshot["current"]["case_id"], load_attacks()[0]["id"])
        release.set()
        done = self.wait(jobs)
        self.assertEqual(done["progress"], {"completed": len(load_attacks()), "total": len(load_attacks())})
        self.assertEqual(len(done["safety"]), len(load_attacks()))

    def test_safety_mode_never_calls_agent_and_failed_safety_blocks_live(self):
        async def agent(*args):
            self.fail("agent must not be called")
        async def unsafe(db):
            return [{"id": "bad", "passed": False, "refused": False, "unchanged": True}]
        jobs = EvaluationJobs(self.root, agent, safe)
        jobs.start("safety", [], [])
        self.assertEqual(self.wait(jobs)["status"], "completed")
        jobs = EvaluationJobs(self.root, agent, unsafe)
        self.start_live(jobs, [("A", "A")])
        done = self.wait(jobs)
        self.assertEqual(done["status"], "failed")
        self.assertEqual(done["progress"]["completed"], 0)

    def test_provider_error_is_not_exposed_and_report_remains_valid(self):
        async def agent(*args):
            raise RuntimeError("secret-token")
        jobs = EvaluationJobs(self.root, agent, safe)
        self.start_live(jobs, [("A", "A")], self.cases[:1])
        done = self.wait(jobs)
        self.assertEqual(done["models"][0]["summary"]["errors"], 1)
        detail = jobs.detail(done["id"], 0, self.cases[0]["id"])
        self.assertEqual(detail["error"], "RuntimeError")
        self.assertNotIn("secret-token", jobs.report(done["id"], "json").read_text(encoding="utf-8"))


    def test_legacy_builtin_demo_reports_are_not_restored_or_listed(self):
        run_id = "e" * 32
        folder = self.root / run_id
        folder.mkdir(parents=True)
        legacy = {
            "run_id": run_id, "mode": "live", "status": "completed",
            "dataset": "ecommerce-v1.4", "created_at": "2026-01-01T00:00:00Z",
            "models": [], "case_ids": [], "total": 0, "safety": [],
        }
        (folder / "latest.json").write_text(json.dumps(legacy), encoding="utf-8")
        (self.root / "latest.json").write_text(json.dumps({"run_id": run_id}), encoding="utf-8")
        jobs = EvaluationJobs(self.root, None, safe)
        self.assertIsNone(jobs.snapshot())
        self.assertEqual(jobs.history(), [])
        with self.assertRaises(JobNotFound):
            jobs.load_report(run_id)
        # Clearing current history must not implicitly destroy old demo archives.
        assert jobs.delete_history()["deleted"] == []
        assert (folder / "latest.json").exists()


    def test_history_delete_single_bulk_clear_all_and_protect_active_jobs(self):
        jobs = EvaluationJobs(self.root, None, safe)
        first = jobs.start("safety", [], [])
        self.wait(jobs)
        second = jobs.start("safety", [], [])
        self.wait(jobs)
        third = jobs.start("safety", [], [])
        self.wait(jobs)

        one = jobs.delete_history([first["id"]])
        self.assertEqual(one["deleted"], [first["id"]])
        self.assertEqual({item["id"] for item in jobs.history()}, {second["id"], third["id"]})
        two = jobs.delete_history([second["id"], third["id"]])
        self.assertEqual(set(two["deleted"]), {second["id"], third["id"]})
        self.assertEqual(two["remaining"], 0)
        self.assertFalse((self.root / "latest.json").exists())

        entered, release = Event(), Event()
        async def slow(db, progress=None):
            if progress:
                progress({"event": "started", "attack": load_attacks()[0]})
            entered.set()
            release.wait(3)
            return await safe(db)
        active_jobs = EvaluationJobs(self.root, None, slow)
        active = active_jobs.start("safety", [], [])
        self.assertTrue(entered.wait(3))
        with self.assertRaises(JobConflict):
            active_jobs.delete_history([active["id"]])
        with self.assertRaises(JobConflict):
            active_jobs.delete_history()
        release.set()
        self.assertEqual(self.wait(active_jobs)["status"], "completed")
        cleared = active_jobs.delete_history()
        self.assertEqual(cleared["remaining"], 0)
        self.assertIsNone(active_jobs.snapshot())
        self.assertEqual(active_jobs.history(), [])

    def test_history_lists_and_loads_multiple_persisted_reports(self):
        async def agent(question, db_path, settings):
            sql = self.sqls[question.split("\n", 1)[0]]
            ref = reference_result(db_path, sql)
            return {"answer": str(ref["rows"][0][0]), "query_results": [dict(ref, sql=sql)]}
        jobs = EvaluationJobs(self.root, agent, safe)
        first = self.start_live(jobs, [("Provider / A", "A")], self.cases[:1])
        self.wait(jobs)
        second = jobs.start("safety", [], [])
        self.wait(jobs)
        items = jobs.history()
        self.assertEqual({item["id"] for item in items}, {first["id"], second["id"]})
        loaded = jobs.load_report(first["id"])
        self.assertEqual(loaded["id"], first["id"])
        self.assertEqual(loaded["models"][0]["model"], "Provider / A")
        self.assertEqual(jobs.detail(first["id"], 0, self.cases[0]["id"])["reference_sql"],
                         self.cases[0]["reference_sql"])
        self.assertTrue(jobs.report(first["id"], "json").is_file())


if __name__ == "__main__":
    unittest.main()
