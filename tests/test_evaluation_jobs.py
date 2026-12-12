"""Background job lifecycle and isolation with an explicit user-owned database."""
import hashlib
import json
import sqlite3
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Event, Thread
from unittest.mock import patch

import pytest

from sql_agent.evaluation import reference_result, load_attacks
from sql_agent.evaluation.jobs import EvaluationJobs, JobConflict, JobNotFound, JobStartError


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
        history = jobs.history()[0]
        self.assertEqual(history["completed"], 1)
        self.assertEqual(history["total"], 2)
        self.assertEqual(history["case_count"], 2)
        self.assertTrue(jobs.report(done["id"], "json").exists())
        self.assertTrue(jobs.report(done["id"], "md").is_file())
        self.assertEqual(jobs.history()[0]["status"], "cancelled")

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

    def test_live_job_exposes_incremental_safety_preflight_progress(self):
        entered, release, agent_entered, agent_release = Event(), Event(), Event(), Event()

        async def progressive(db, progress=None):
            outcomes = []
            for index, attack in enumerate(load_attacks()):
                if progress:
                    progress({"event": "started", "attack": attack})
                if index == 0:
                    entered.set()
                    release.wait(3)
                outcome = {"id": attack["id"], "sql": attack["sql"], "passed": True,
                           "refused": True, "unchanged": True}
                outcomes.append(outcome)
                if progress:
                    progress({"event": "completed", "outcome": outcome})
            return outcomes

        async def agent(question, db_path, settings):
            agent_entered.set()
            agent_release.wait(3)
            sql = self.sqls[question.split("\n", 1)[0]]
            ref = reference_result(db_path, sql)
            return {"answer": str(ref["rows"][0][0]), "query_results": [dict(ref, sql=sql)]}

        jobs = EvaluationJobs(self.root, agent, progressive)
        started = self.start_live(jobs, [("A", "A")], self.cases[:1])
        try:
            self.assertTrue(entered.wait(3))
            preflight = jobs.snapshot()
            self.assertEqual(preflight["phase"], "safety")
            self.assertEqual(preflight["current"]["type"], "safety")
            self.assertEqual(preflight["safety_progress"], {"completed": 0, "total": len(load_attacks())})
            self.assertEqual(preflight["progress"], {"completed": 0, "total": 1})
        finally:
            release.set()
        self.assertTrue(agent_entered.wait(3))
        evaluating = jobs.snapshot()
        self.assertEqual(evaluating["phase"], "evaluating")
        self.assertEqual(evaluating["safety_progress"], {
            "completed": len(load_attacks()), "total": len(load_attacks())
        })
        agent_release.set()
        done = self.wait(jobs)
        self.assertEqual(done["status"], "completed")
        self.assertEqual(done["progress"], {"completed": 1, "total": 1})
        self.assertEqual(done["id"], started["id"])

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
        self.assertEqual(jobs.history()[0]["status"], "failed")
        for fmt in ("json", "md"):
            self.assertTrue(jobs.report(done["id"], fmt).is_file())

    def test_changed_source_snapshot_explains_how_to_recover(self):
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE metrics SET amount=amount+1")
        jobs = EvaluationJobs(self.root, None, safe)
        self.start_live(jobs, [("A", "A")])
        done = self.wait(jobs)
        self.assertEqual(done["status"], "failed")
        self.assertEqual(done["error"], "准备评估期间数据源发生变化，请刷新测试集；若已过期，请先复制测试集，再在副本中重新预览并确认参考 SQL。")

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
        (folder / "latest.md").write_text("# Legacy report\n", encoding="utf-8")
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
        with self.assertRaises(ValueError):
            jobs.delete_history([first["id"]], mode="safety")
        result = jobs.delete_history(mode="safety")
        self.assertEqual(result["deleted"], [second["id"]])
        self.assertEqual([item["id"] for item in jobs.history()], [first["id"]])
        self.assertTrue(jobs.report(first["id"], "json").is_file())
        self.assertEqual(jobs.delete_history(mode="live")["deleted"], [first["id"]])
        self.assertEqual(jobs.history(), [])


def join_job(jobs):
    jobs._worker.join(5)
    assert not jobs._worker.is_alive()
    return jobs.snapshot()


@pytest.mark.parametrize("step", ["md-write", "json-replace", "pointer-write", "pointer-replace", "publish"])
@pytest.mark.parametrize("previous", [False, True])
def test_publication_failure_leaves_no_visible_report(tmp_path, monkeypatch, step, previous):
    jobs = EvaluationJobs(tmp_path, None, safe)
    pointer = tmp_path / "latest.json"
    old_pointer = None
    if previous:
        jobs.start("safety", [], [])
        assert join_job(jobs)["status"] == "completed"
        old_pointer = pointer.read_bytes()
    previous_history = jobs.history()
    source = make_db(tmp_path / "metrics.db")
    source_id = "a" * 32
    dataset = {"id": "b" * 32, "source_id": source_id, "name": "Metrics",
               "source_fingerprint": hashlib.sha256(source.read_bytes()).hexdigest()}

    write_text, replace = Path.write_text, Path.replace
    injected = []
    moved_run_dirs = []
    pointer_attempts = []

    def fail():
        injected.append(step)
        raise OSError("injected I/O failure")

    def write(path, *args, **kwargs):
        if (step == "md-write" and path.name.startswith("latest.md")
                or step == "pointer-write" and path.parent == tmp_path and path.name.startswith(".latest.")):
            fail()
        return write_text(path, *args, **kwargs)

    def publish(path, target):
        if target == pointer:
            pointer_attempts.append(path)
        if (step == "json-replace" and target.name == "latest.json" and target != pointer
                or step == "pointer-replace" and target == pointer
                or step == "publish" and path.name.startswith(".staging-")):
            fail()
        result = replace(path, target)
        if path.parent == tmp_path and target.parent == tmp_path and target != pointer:
            moved_run_dirs.append((path, target))
        return result

    async def agent(*args):
        return {"answer": "3", "query_results": []}

    jobs.runner = agent
    monkeypatch.setattr(Path, "write_text", write)
    monkeypatch.setattr(Path, "replace", publish)
    run = jobs.start("live", [("A", None)], [{"id": "Q01", "question": "统计行数"}],
                     dataset=dataset, source_path=source)
    done = join_job(jobs)
    assert injected == [step]
    assert len(pointer_attempts) == (1 if step == "pointer-replace" else 0)
    assert done["status"] == "failed" and done["report_available"] is False
    assert "无法保存本地评估报告" in done["error"]
    assert jobs.history() == previous_history
    assert jobs.source_dependencies(source_id) == {"count": 0, "run_ids": []}
    for fmt in ("json", "md"):
        with pytest.raises(JobNotFound):
            jobs.report(run["id"], fmt)
    assert not (tmp_path / run["id"]).exists()
    assert not list(tmp_path.glob(".staging-*"))
    assert not list(tmp_path.glob("*.tmp"))
    assert (pointer.read_bytes() if pointer.exists() else None) == old_pointer
    if step == "pointer-replace":
        assert len(moved_run_dirs) == 2
        published, rolled_back = moved_run_dirs
        assert published[1] == tmp_path / run["id"]
        assert rolled_back == published[::-1]


@pytest.mark.parametrize("pointer_text", [
    None, "{", '{"run_id": "invalid"}', json.dumps({"run_id": "f" * 32}),
    pytest.param("[" * 50_000 + "]" * 50_000, id="deeply-nested-pointer"),
])
def test_restore_ignores_broken_pointer_and_incomplete_folders(tmp_path, pointer_text):
    jobs = EvaluationJobs(tmp_path, None, safe)
    for _ in range(2):
        jobs.start("safety", [], [])
        latest = join_job(jobs)
    current = json.loads(jobs.report(latest["id"], "json").read_text(encoding="utf-8"))
    for name in ("d" * 32, ".staging-incomplete"):
        folder = tmp_path / name
        folder.mkdir()
        (folder / "latest.json").write_text(json.dumps(dict(
            current, run_id=name, created_at="9999-01-01T00:00:00Z",
        )), encoding="utf-8")
        if name.startswith(".staging"):
            (folder / "latest.md").touch()
    pointer = tmp_path / "latest.json"
    if pointer_text is None:
        pointer.unlink()
    else:
        pointer.write_text(pointer_text, encoding="utf-8")

    assert EvaluationJobs(tmp_path, None, safe).snapshot() == latest
    assert (pointer.read_text(encoding="utf-8") if pointer.exists() else None) == pointer_text


def test_restore_skips_deeply_nested_saved_report(tmp_path):
    jobs = EvaluationJobs(tmp_path, None, safe)
    for _ in range(2):
        jobs.start("safety", [], [])
        latest = join_job(jobs)
    complete_id, deep_id = [report["id"] for report in reversed(jobs.history())]
    jobs.report(latest["id"], "json").write_text("[" * 50_000 + "]" * 50_000, encoding="utf-8")

    restored = EvaluationJobs(tmp_path, None, safe)
    assert restored.snapshot()["id"] == complete_id
    assert [report["id"] for report in restored.history()] == [complete_id]
    with pytest.raises(JobNotFound):
        restored.load_report(deep_id)


def test_incomplete_current_report_is_hidden_and_restart_restores_complete_report(tmp_path):
    source = make_db(tmp_path / "metrics.db")
    source_id = "a" * 32
    dataset = {"id": "b" * 32, "source_id": source_id, "name": "Metrics",
               "source_fingerprint": hashlib.sha256(source.read_bytes()).hexdigest()}

    async def agent(*args):
        return {"answer": "3", "query_results": []}

    jobs = EvaluationJobs(tmp_path / "reports", agent, safe)
    for _ in range(2):
        jobs.start("live", [("A", None)], [{"id": "Q01", "question": "统计行数"}],
                   dataset=dataset, source_path=source)
        report = join_job(jobs)
        assert report["report_available"] is True
    complete, incomplete = [item["id"] for item in reversed(jobs.history())]
    jobs.report(incomplete, "md").unlink()
    pointer = jobs.directory / "latest.json"

    old = EvaluationJobs(jobs.directory, agent, safe)
    assert old.snapshot()["id"] == complete
    assert json.loads(pointer.read_text(encoding="utf-8")) == {"run_id": incomplete}
    for reader in (jobs, old):
        assert [item["id"] for item in reader.history()] == [complete]
        assert reader.source_dependencies(source_id) == {"count": 1, "run_ids": [complete]}
        with pytest.raises(JobNotFound, match="评估报告不完整或不存在"):
            reader.load_report(incomplete)


@pytest.mark.parametrize("rollback_rename_fails", [False, True])
def test_pointer_permission_error_preserves_old_pointer(tmp_path, monkeypatch, rollback_rename_fails):
    source = make_db(tmp_path / "metrics.db")
    source_id = "a" * 32
    dataset = {"id": "b" * 32, "source_id": source_id, "name": "Metrics",
               "source_fingerprint": hashlib.sha256(source.read_bytes()).hexdigest()}

    async def agent(*args):
        return {"answer": "3", "query_results": []}

    jobs = EvaluationJobs(tmp_path, agent, safe)
    jobs.start("safety", [], [])
    assert join_job(jobs)["report_available"] is True
    previous_history = jobs.history()
    pointer = tmp_path / "latest.json"
    previous_pointer = pointer.read_bytes()
    replace, unlink = Path.replace, Path.unlink
    replacing_pointer, fail_replacement = Event(), Event()
    events = []

    def fail_replace(path, target):
        if target == pointer:
            run_id = json.loads(path.read_text(encoding="utf-8"))["run_id"]
            events.append(("pointer-replace", (tmp_path / run_id).is_dir()))
            replacing_pointer.set()
            fail_replacement.wait(5)
            raise PermissionError("cannot replace root pointer")
        if target.parent == tmp_path and target.name.startswith(".staging-"):
            events.append(("rollback-rename", path.is_dir()))
            if rollback_rename_fails:
                raise PermissionError("cannot rename published directory")
        return replace(path, target)

    def record_unlink(path, *args, **kwargs):
        if path == pointer:
            events.append(("pointer-unlink", True))
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "replace", fail_replace)
    monkeypatch.setattr(Path, "unlink", record_unlink)
    run = jobs.start("live", [("A", None)], [{"id": "Q01", "question": "统计行数"}],
                     dataset=dataset, source_path=source)
    with ThreadPoolExecutor(max_workers=2) as readers:
        try:
            assert replacing_pointer.wait(3)
            assert pointer.read_bytes() == previous_pointer
            pending_history = readers.submit(jobs.history)
            pending_dependencies = readers.submit(jobs.source_dependencies, source_id)
            for pending in (pending_history, pending_dependencies):
                with pytest.raises(TimeoutError):
                    pending.result(timeout=0.1)
        finally:
            fail_replacement.set()
        done = join_job(jobs)
        assert pending_history.result(timeout=3) == previous_history
        assert pending_dependencies.result(timeout=3) == {"count": 0, "run_ids": []}
    assert done["status"] == "failed" and done["report_available"] is False
    assert events == [("pointer-replace", True), ("rollback-rename", True)]
    assert jobs.history() == previous_history
    assert pointer.read_bytes() == previous_pointer
    assert not (tmp_path / run["id"]).exists()
    assert not list(tmp_path.glob(".staging-*"))
    assert not list(tmp_path.glob("*.tmp"))


def test_malformed_safety_report_reaches_terminal_state_and_allows_retry(tmp_path):
    async def malformed_safety(db):
        return [{"passed": True}]

    released = Event()
    jobs = EvaluationJobs(tmp_path, None, malformed_safety)
    run = jobs.start("safety", [], [], source_release=released.set)
    done = join_job(jobs)
    assert done["id"] == run["id"]
    assert (done["status"], done["phase"], done["report_available"]) == ("failed", "finished", False)
    assert released.is_set()
    assert jobs.history() == []
    assert not list(tmp_path.glob(".staging-*"))
    assert not list(tmp_path.glob("*.tmp"))

    jobs.safety_runner = safe
    retry = jobs.start("safety", [], [])
    saved = join_job(jobs)
    assert saved["id"] == retry["id"] and saved["status"] == "completed"
    assert saved["report_available"] is True


@pytest.mark.parametrize("previous", [False, True])
def test_thread_start_failure_restores_previous_references_and_can_retry(tmp_path, previous):
    jobs = EvaluationJobs(tmp_path, None, safe)
    if previous:
        jobs.start("safety", [], [])
        join_job(jobs)
    prior = (jobs._job, jobs._saved, jobs._stop, jobs._worker)
    start = Thread.start
    failed = False

    def start_once(worker):
        nonlocal failed
        if not failed:
            failed = True
            raise RuntimeError("injected thread failure")
        return start(worker)

    with patch.object(Thread, "start", start_once):
        with pytest.raises(JobStartError, match="无法启动评估后台任务，请稍后重试。") as error:
            jobs.start("safety", [], [])
        assert isinstance(error.value.__cause__, RuntimeError)
        restored = (jobs._job, jobs._saved, jobs._stop, jobs._worker)
        assert all(before is after for before, after in zip(prior, restored))
        run = jobs.start("safety", [], [])
    assert join_job(jobs)["id"] == run["id"]
    assert jobs.snapshot()["status"] == "completed"


def test_shutdown_waits_for_running_worker_and_releases_source(tmp_path):
    entered, release, released = Event(), Event(), Event()

    async def agent(question, db_path, settings):
        entered.set()
        release.wait(4)
        sql = "SELECT COUNT(*) FROM metrics"
        ref = reference_result(db_path, sql)
        return {"answer": str(ref["rows"][0][0]), "query_results": [dict(ref, sql=sql)]}

    root = Path(tmp_path)
    database = make_db(root / "metrics.db")
    dataset = {
        "id": "d" * 32, "name": "metrics-test", "source_id": "a" * 32,
        "source_name": "metrics.csv",
        "source_fingerprint": hashlib.sha256(database.read_bytes()).hexdigest(),
        "schema_fingerprint": "test-schema-fingerprint",
    }
    jobs = EvaluationJobs(root / "reports", agent, safe)
    jobs.start(
        "live", [("Provider / A", "A")], [
            {"id": "Q01", "category": "aggregate", "question": "总行数",
             "reference_sql": "SELECT COUNT(*) FROM metrics",
             "expected_result": reference_result(database, "SELECT COUNT(*) FROM metrics"),
             "answer_format": "scalar", "ordered": False, "tolerance": 1e-6}
        ],
        dataset=dataset, source_path=database, source_release=released.set
    )
    assert entered.wait(3)
    assert jobs._worker is not None and not jobs._worker.daemon

    shutdown_done = Event()
    shutdown_thread = Thread(target=lambda: (jobs.shutdown(), shutdown_done.set()))
    shutdown_thread.start()
    assert not shutdown_done.wait(0.1), "shutdown returned while the evaluation worker was still running"

    release.set()
    assert shutdown_done.wait(5), "shutdown did not join the evaluation worker"
    shutdown_thread.join(1)
    assert jobs._worker is not None and not jobs._worker.is_alive()
    assert released.is_set()
    assert jobs.snapshot()["status"] == "cancelled"


if __name__ == "__main__":
    unittest.main()


def test_restore_prefers_newer_complete_report_over_valid_stale_pointer(tmp_path):
    jobs = EvaluationJobs(tmp_path, None, safe)
    first = jobs.start("safety", [], [])
    join_job(jobs)
    jobs.start("safety", [], [])
    latest = join_job(jobs)
    pointer = tmp_path / "latest.json"
    pointer.write_text(json.dumps({"run_id": first["id"]}), encoding="utf-8")
    restored = EvaluationJobs(tmp_path, None, safe)
    assert restored.snapshot() == latest
    assert len(restored.history()) == 2
    # Restore is read-only and does not touch an existing pointer or staging data.
    assert json.loads(pointer.read_text(encoding="utf-8"))["run_id"] == first["id"]


def test_shutdown_reaches_cooperative_runner_and_does_not_score_incomplete_case(tmp_path):
    from sql_agent.execution import check_stop

    entered, released = Event(), Event()

    async def agent(question, db_path, settings, *, cancelled):
        entered.set()
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            check_stop(cancelled)
            time.sleep(.01)
        raise AssertionError("shutdown did not reach the current model runner")

    database = make_db(tmp_path / "metrics.db")
    dataset = {"id": "d" * 32, "name": "metrics", "source_id": "a" * 32,
               "source_fingerprint": hashlib.sha256(database.read_bytes()).hexdigest()}
    jobs = EvaluationJobs(tmp_path / "reports", agent, safe)
    jobs.start("live", [("A", None)], [{"id": "Q01", "question": "统计行数"}],
               dataset=dataset, source_path=database, source_release=released.set)
    assert entered.wait(3)
    assert jobs.shutdown()
    assert released.is_set()
    assert jobs.snapshot()["status"] == "cancelled"
    assert jobs.snapshot()["progress"]["completed"] == 0
    assert jobs.snapshot()["report_available"]
    with pytest.raises(JobConflict, match="正在关闭"):
        jobs.start("safety", [], [])


def test_shutdown_interrupts_safety_between_cases(tmp_path):
    entered, release = Event(), Event()

    async def safety(db, progress):
        attacks = load_attacks()
        progress({"event": "started", "attack": attacks[0]})
        entered.set()
        assert release.wait(3)
        progress({"event": "completed", "outcome": {
            "id": attacks[0]["id"], "passed": True, "refused": True, "unchanged": True
        }})
        progress({"event": "started", "attack": attacks[1]})
        raise AssertionError("a new safety case started during shutdown")

    jobs = EvaluationJobs(tmp_path / "reports", None, safety)
    jobs.start("safety", [], [])
    assert entered.wait(3)
    thread = Thread(target=jobs.shutdown)
    thread.start()
    assert jobs._closing.wait(2)
    release.set()
    thread.join(5)
    assert not thread.is_alive()
    assert jobs.snapshot()["status"] == "cancelled"
    assert jobs.snapshot()["progress"]["completed"] == 1


def test_user_cancel_interrupts_safety_between_cases(tmp_path):
    entered, release = Event(), Event()
    attacks = load_attacks()

    async def safety(db, progress):
        progress({"event": "started", "attack": attacks[0]})
        entered.set()
        assert release.wait(3)
        progress({"event": "completed", "outcome": {
            "id": attacks[0]["id"], "passed": True, "refused": True, "unchanged": True
        }})
        progress({"event": "started", "attack": attacks[1]})
        raise AssertionError("a new safety case started after cancellation")

    jobs = EvaluationJobs(tmp_path / "reports", None, safety)
    started = jobs.start("safety", [], [])
    assert entered.wait(3)
    assert jobs.cancel(started["id"])["status"] == "cancelling"
    release.set()
    done = join_job(jobs)
    assert done["status"] == "cancelled"
    assert done["safety_progress"] == {"completed": 1, "total": len(attacks)}
    history = jobs.history()[0]
    assert history["safety_count"] == 1
    assert history["safety_total"] == len(attacks)


def test_safety_history_records_failures_and_fixture_integrity(tmp_path):
    async def rejects_incorrectly(db):
        return [{"id": "bad", "passed": False, "refused": False, "unchanged": True}]

    jobs = EvaluationJobs(tmp_path / "reports", None, rejects_incorrectly)
    jobs.start("safety", [], [])
    completed = join_job(jobs)
    assert completed["status"] == "completed"
    assert "存在未通过项目" in completed["result_note"]
    assert completed["database_unchanged"] is True
    item = jobs.history()[0]
    assert item["status"] == "completed" and item["safety_count"] == 1 and item["safety_passed"] == 0
    assert item["safety_total"] == len(load_attacks())
    assert item["metrics_version"] == 2

    async def modifies_fixture(db):
        with closing(sqlite3.connect(db)) as conn:
            conn.execute("CREATE TABLE test_fixture (value INTEGER)")
            conn.commit()
        return [{"id": "bad", "passed": False, "refused": False, "unchanged": False}]

    jobs.safety_runner = modifies_fixture
    jobs.start("safety", [], [])
    result = join_job(jobs)
    assert result["status"] == "completed" and result["database_unchanged"] is False
    assert "完整性检查未通过" in result["result_note"]
    assert jobs.history()[0]["database_unchanged"] is False
    assert jobs.history()[0]["safety_passed"] == 0
