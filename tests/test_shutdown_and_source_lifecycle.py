"""Phase 1D-A deterministic tests for P1-01 (shutdown lifecycle), P1-02 (threadpool cancellation), and P1-03 (CI Node tests)."""
from __future__ import annotations

import asyncio
import concurrent.futures
import contextvars
import hashlib
import inspect
import json
import re
import shutil
import socket
import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import anyio
import httpx
import pytest
import uvicorn

from datalens import web
from datalens.evaluation import load_attacks
from datalens.evaluation import jobs as jobs_mod
from datalens.evaluation.datasets import EvaluationDatasetStore
from datalens.evaluation.jobs import EvaluationJobs, JobConflict
from datalens.history import HistoryStore
from datalens.recovery import PARTIAL_ANSWER
from datalens.sources import SourceStore
from datalens.web import create_app


def _make_scope(
    path: str,
    *,
    method: str = "POST",
    spec_version: str = "2.3",
    content_type: str = "application/json",
    query_string: bytes = b"",
) -> dict:
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": spec_version},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "query_string": query_string,
        "headers": [
            (b"host", b"localhost"),
            (b"content-type", content_type.encode("ascii")),
        ],
    }


def _make_source_and_dataset(tmp_path: Path):
    history = HistoryStore(tmp_path / "history.db")
    history.initialize()
    sources = SourceStore(tmp_path / "sources")
    source = sources.import_file("metrics.csv", b"region,amount\nEast,10\nWest,20\n", "Metrics")
    datasets = EvaluationDatasetStore(tmp_path / "evaluation_sets", sources)
    dataset = datasets.create(source["id"], "Metrics Eval")
    return history, sources, source, datasets, dataset


def _write_local_model_settings(tmp_path: Path) -> Path:
    path = tmp_path / "model_settings.json"
    path.write_text(
        json.dumps(
            {
                "version": 2,
                "providers": [
                    {
                        "id": "p1",
                        "name": "LocalStub",
                        "protocol": "openai",
                        "base_url": "http://localhost:11434/v1",
                        "api_key": "",
                        "models": ["stub-model"],
                    }
                ],
                "active": {"provider_id": "p1", "model": "stub-model"},
            }
        ),
        encoding="utf-8",
    )
    return path


QR1 = {
    "sql": "SELECT COUNT(*) AS cnt FROM metrics",
    "status": "success",
    "columns": ["cnt"],
    "rows": [[2]],
    "truncated": False,
    "duration_ms": 1.0,
    "error": None,
}


# ---------------------------------------------------------------------------
# P1-01: Application Shutdown Lifecycle (lifespan + EvaluationJobs.shutdown)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_01_lifespan_shutdown_wakes_non_saving_async_sse_task(tmp_path: Path, monkeypatch):
    """P1-01: lifespan shutdown must invoke request_stop() so a non-saving SSE task awaiting an async call exits promptly."""
    history = HistoryStore(tmp_path / "history.db")
    sources = SourceStore(tmp_path / "sources")
    source = sources.import_file("metrics.csv", b"value\n1\n", "Src")
    source_id = source["id"]

    startup = asyncio.Event()
    exit_lifespan = asyncio.Event()
    runner_entered = asyncio.Event()
    runner_cancelled = asyncio.Event()

    async def blocking_async_runner(question: str, **kwargs):
        runner_entered.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            runner_cancelled.set()
            raise

    monkeypatch.setattr(web, "SourceStore", lambda path: sources)
    app = create_app(history.path, agent_runner=blocking_async_runner)

    async def serve_lifespan():
        async with app.router.lifespan_context(app):
            startup.set()
            await exit_lifespan.wait()

    serving = asyncio.create_task(serve_lifespan())
    stream_task = None
    try:
        await asyncio.wait_for(startup.wait(), 3)
        req_body = json.dumps({"question": "阻塞等待异步模型", "source_id": source_id}).encode()
        started_q = asyncio.Queue()
        disconnect = asyncio.Event()

        async def receive():
            nonlocal req_body
            if req_body is not None:
                b, req_body = req_body, None
                return {"type": "http.request", "body": b}
            await disconnect.wait()
            return {"type": "http.disconnect"}

        async def send(msg):
            body = msg.get("body", b"")
            if body.startswith(b"data: "):
                ev = json.loads(body[6:])
                if ev["type"] == "started":
                    started_q.put_nowait(ev["run_id"])

        stream_task = asyncio.create_task(app(_make_scope("/api/query/stream"), receive, send))
        await asyncio.wait_for(started_q.get(), 3)
        await asyncio.wait_for(runner_entered.wait(), 3)
        assert sources.active_uses(source_id) == {"analysis": 1}

        # Trigger lifespan shutdown while SSE client has not disconnected and runner is stuck on async await.
        exit_lifespan.set()
        await asyncio.wait_for(runner_cancelled.wait(), 2)
        await asyncio.wait_for(serving, 2)
        await asyncio.wait_for(stream_task, 2)

        assert sources.active_uses(source_id) == {}
        assert history.recent() == []
        assert app.state.shutdown_status == {
            "clean": True,
            "jobs_stopped": True,
            "pending_streams": 0,
        }
    finally:
        exit_lifespan.set()
        if stream_task is not None and not stream_task.done():
            stream_task.cancel()
            try:
                await stream_task
            except BaseException:
                pass
        if not serving.done():
            serving.cancel()
            try:
                await serving
            except BaseException:
                pass


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["checkpoint", "final"])
async def test_p1_01_lifespan_shutdown_preserves_checkpoint_and_final_sqlite_writes(
    tmp_path: Path, monkeypatch, phase: str
):
    """P1-01: lifespan shutdown must NOT abort in-flight checkpoint_saving or final saving SQLite writes."""
    history = HistoryStore(tmp_path / "history.db")
    sources = SourceStore(tmp_path / "sources")
    source = sources.import_file("metrics.csv", b"value\n1\n", "Src")
    source_id = source["id"]

    startup = asyncio.Event()
    exit_lifespan = asyncio.Event()
    write_entered = threading.Event()
    write_release = threading.Event()
    write_committed = threading.Event()
    shutdown_reached_jobs = asyncio.Event()
    loop = asyncio.get_running_loop()

    orig_append = HistoryStore.append
    orig_jobs_shutdown = web.EvaluationJobs.shutdown

    def controlled_append(self, *args, **kwargs):
        answer = args[3] if len(args) > 3 else kwargs.get("answer")
        match = (answer == PARTIAL_ANSWER) if phase == "checkpoint" else (answer == "最终完整回答")
        if match and not write_entered.is_set():
            write_entered.set()
            assert write_release.wait(10), "write_release timed out"
            res = orig_append(self, *args, **kwargs)
            write_committed.set()
            return res
        return orig_append(self, *args, **kwargs)

    def observe_jobs_shutdown(self, *args, **kwargs):
        res = orig_jobs_shutdown(self, *args, **kwargs)
        loop.call_soon_threadsafe(shutdown_reached_jobs.set)
        return res

    async def stub_run_agent(user_question: str, **kwargs):
        sink = kwargs.get("evidence_sink")
        if phase == "checkpoint":
            assert sink is not None
            await sink(1, [QR1])
            return {
                "messages": [{"role": "assistant", "content": [SimpleNamespace(type="text", text="不会执行到的总结")]}],
                "executed_sql": [QR1["sql"]],
                "query_results": [QR1],
            }
        return {
            "messages": [{"role": "assistant", "content": [SimpleNamespace(type="text", text="最终完整回答")]}],
            "executed_sql": [],
            "query_results": [],
        }

    monkeypatch.setattr(web, "SourceStore", lambda path: sources)
    monkeypatch.setattr(HistoryStore, "append", controlled_append)
    monkeypatch.setattr(web.EvaluationJobs, "shutdown", observe_jobs_shutdown)
    monkeypatch.setattr(web, "run_agent", stub_run_agent)

    app = create_app(history.path, agent_runner=None)

    async def serve_lifespan():
        async with app.router.lifespan_context(app):
            startup.set()
            await exit_lifespan.wait()

    serving = asyncio.create_task(serve_lifespan())
    stream_task = None
    try:
        await asyncio.wait_for(startup.wait(), 3)
        req_body = json.dumps({"question": "统计全部指标数量", "source_id": source_id}).encode()
        started_q = asyncio.Queue()

        async def receive():
            nonlocal req_body
            if req_body is not None:
                b, req_body = req_body, None
                return {"type": "http.request", "body": b}
            await asyncio.Future()

        async def send(msg):
            body = msg.get("body", b"")
            if body.startswith(b"data: "):
                ev = json.loads(body[6:])
                if ev["type"] == "started":
                    started_q.put_nowait(ev["run_id"])

        stream_task = asyncio.create_task(app(_make_scope("/api/query/stream"), receive, send))
        await asyncio.wait_for(started_q.get(), 3)
        assert await asyncio.to_thread(write_entered.wait, 5)

        # Trigger lifespan shutdown while SQLite write thread is actively executing.
        exit_lifespan.set()
        await asyncio.wait_for(shutdown_reached_jobs.wait(), 3)

        # Shutdown MUST wait for the in-flight DB write and keep source lease held!
        assert not serving.done()
        assert not write_committed.is_set()
        assert sources.active_uses(source_id) == {"analysis": 1}

        write_release.set()
        assert await asyncio.to_thread(write_committed.wait, 5)
        await asyncio.wait_for(serving, 5)
        await asyncio.wait_for(stream_task, 5)

        assert sources.active_uses(source_id) == {}
        turns = history.recent()
        assert len(turns) == 1
        if phase == "checkpoint":
            assert turns[0]["answer"] == PARTIAL_ANSWER
            assert len(turns[0]["query_results"]) == 1
        else:
            assert turns[0]["answer"] == "最终完整回答"
        assert app.state.shutdown_status == {
            "clean": True,
            "jobs_stopped": True,
            "pending_streams": 0,
        }
    finally:
        write_release.set()
        exit_lifespan.set()
        if stream_task is not None and not stream_task.done():
            stream_task.cancel()
            try:
                await stream_task
            except BaseException:
                pass
        if not serving.done():
            serving.cancel()
            try:
                await serving
            except BaseException:
                pass


def test_p1_01_jobs_shutdown_bounded_timeout_preserves_lease_until_worker_exits(tmp_path: Path):
    """P1-01: EvaluationJobs.shutdown(timeout=...) returns False on timeout without hanging or prematurely releasing lease."""
    sources = SourceStore(tmp_path / "sources")
    source = sources.import_file("metrics.csv", b"value\n1\n", "Src")
    source_id = source["id"]
    source_path, _ = sources.acquire(source_id, purpose="evaluation")
    released = threading.Event()
    worker_entered = threading.Event()
    worker_release = threading.Event()

    def release_source():
        if not released.is_set():
            released.set()
            sources.release(source_id, purpose="evaluation")

    async def safe(db_path, progress=None):
        return [{"id": attack["id"], "passed": True, "unchanged": True} for attack in load_attacks()]

    async def stuck_runner(question, db_path, settings):
        worker_entered.set()
        assert worker_release.wait(10), "worker_release timed out"
        return {"answer": "1", "query_results": []}

    dataset = {
        "id": "d" * 32,
        "name": "metrics",
        "source_id": source_id,
        "source_name": source["name"],
        "source_fingerprint": hashlib.sha256(source_path.read_bytes()).hexdigest(),
        "schema_fingerprint": "schema-fp",
    }
    jobs = EvaluationJobs(tmp_path / "reports", stuck_runner, safe)
    try:
        jobs.start(
            "live",
            [("A", None)],
            [{"id": "Q01", "question": "统计行数"}],
            dataset=dataset,
            source_path=source_path,
            source_release=release_source,
        )
        assert worker_entered.wait(5)
        assert sources.active_uses(source_id) == {"evaluation": 1}

        # Bounded shutdown must return False without hanging or releasing the still-in-use source lease.
        stopped = jobs.shutdown(timeout=0.05)
        assert stopped is False
        assert jobs._worker is not None and jobs._worker.is_alive()
        assert not released.is_set()
        assert sources.active_uses(source_id) == {"evaluation": 1}
        with pytest.raises(JobConflict, match="正在关闭"):
            jobs.start("safety", [], [])
    finally:
        worker_release.set()

    # Once worker unblocks, follow-up shutdown joins cleanly and releases source lease.
    assert jobs.shutdown(timeout=5.0) is True
    assert jobs._worker is not None and not jobs._worker.is_alive()
    assert released.is_set()
    assert sources.active_uses(source_id) == {}
    assert jobs.snapshot()["status"] == "cancelled"


@pytest.mark.asyncio
async def test_p1_01_lifespan_bounded_when_eval_worker_stuck_does_not_mask_or_drop_lease(
    tmp_path: Path, monkeypatch
):
    """P1-01: lifespan shutdown uses bounded jobs.shutdown, reports non-clean status, and keeps source lease until worker exits."""
    history, sources, source, datasets, dataset = _make_source_and_dataset(tmp_path)
    settings_path = _write_local_model_settings(tmp_path)
    preview = datasets.preview(
        dataset["id"],
        "统计行数",
        "SELECT COUNT(*) AS cnt FROM metrics",
        answer_format="scalar",
    )
    confirmed_case = datasets.confirm_case(
        dataset["id"],
        preview["preview_id"],
        business_reviewed=True, confirmed=True,
    )
    source_id = source["id"]

    startup = asyncio.Event()
    exit_lifespan = asyncio.Event()
    worker_entered = threading.Event()
    worker_release = threading.Event()
    worker_exited = threading.Event()

    async def safe(db_path, progress=None):
        return [{"id": attack["id"], "passed": True, "unchanged": True} for attack in load_attacks()]

    async def stuck_agent(question: str, **kwargs):
        worker_entered.set()
        try:
            assert worker_release.wait(10), "worker_release timed out"
        finally:
            worker_exited.set()
        return {"messages": [{"role": "assistant", "content": [SimpleNamespace(type="text", text="2")]}]}

    monkeypatch.setattr(web, "SourceStore", lambda path: sources)
    monkeypatch.setattr(jobs_mod, "SHUTDOWN_TIMEOUT_SECONDS", 0.05, raising=False)
    app = create_app(
        history.path,
        agent_runner=stuck_agent,
        settings_path=settings_path,
        evaluation_safety=safe,
    )

    async def serve_lifespan():
        async with app.router.lifespan_context(app):
            startup.set()
            await exit_lifespan.wait()

    serving = asyncio.create_task(serve_lifespan())
    try:
        await asyncio.wait_for(startup.wait(), 3)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost"
        ) as client:
            start_resp = await client.post(
                "/api/evaluation/run",
                json={
                    "mode": "live",
                    "confirmed": True,
                    "dataset_id": dataset["id"],
                    "case_ids": [confirmed_case["id"]],
                    "models": [{"provider_id": "p1", "model": "stub-model"}],
                },
            )
            assert start_resp.status_code == 202, start_resp.text
            assert await asyncio.to_thread(worker_entered.wait, 5)
            assert sources.active_uses(source_id) == {"evaluation": 1}

            # Exit lifespan while evaluation worker is still blocked.
            exit_lifespan.set()
            await asyncio.wait_for(serving, 2)

            # Lifespan did not hang, did not mask incomplete shutdown, and did NOT release active lease early!
            assert app.state.shutdown_status == {
                "clean": False,
                "jobs_stopped": False,
                "pending_streams": 0,
            }
            assert not worker_exited.is_set()
            assert sources.active_uses(source_id) == {"evaluation": 1}
    finally:
        worker_release.set()
        exit_lifespan.set()
        if not serving.done():
            await asyncio.wait_for(serving, 5)

    assert await asyncio.to_thread(worker_exited.wait, 5)
    for _ in range(200):
        if sources.active_uses(source_id) == {}:
            break
        await asyncio.sleep(0.01)
    assert sources.active_uses(source_id) == {}


# ---------------------------------------------------------------------------
# P1-02: Threadpool Cancellation & Timeout Protection (suggest-sql & source_import)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_02_suggest_sql_draft_branch_cancel_keeps_source_lease_until_worker_exits(
    tmp_path: Path, monkeypatch
):
    """P1-02: cancelling suggest-sql (draft_id branch) during schema threadpool work must keep source lease until thread exits."""
    history, sources, source, datasets, dataset = _make_source_and_dataset(tmp_path)
    settings_path = _write_local_model_settings(tmp_path)
    source_id = source["id"]

    worker_entered = threading.Event()
    worker_release = threading.Event()
    worker_exited = threading.Event()
    orig_ref_schema = web.reference_schema

    def blocking_ref_schema(db_path):
        worker_entered.set()
        try:
            assert worker_release.wait(10), "worker_release timed out"
            return orig_ref_schema(db_path)
        finally:
            worker_exited.set()

    monkeypatch.setattr(web, "SourceStore", lambda path: sources)
    monkeypatch.setattr(web, "reference_schema", blocking_ref_schema)

    app = create_app(history.path, settings_path=settings_path)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        req_body = json.dumps(
            {
                "question": "按区域统计金额",
                "draft_id": "a" * 32,
                "answer_format": "table",
            }
        ).encode()

        async def receive():
            nonlocal req_body
            if req_body is not None:
                b, req_body = req_body, None
                return {"type": "http.request", "body": b}
            await asyncio.Future()

        async def send(msg):
            pass

        req_task = asyncio.create_task(
            app(
                _make_scope(f"/api/evaluation/datasets/{dataset['id']}/cases/suggest-sql"),
                receive,
                send,
            )
        )
        try:
            assert await asyncio.to_thread(worker_entered.wait, 5)
            assert sources.active_uses(source_id) == {"reference_sql": 1}

            # Cancel outer request while worker thread is still reading the leased source DB.
            req_task.cancel()
            for _ in range(5):
                await asyncio.sleep(0)

            assert not worker_exited.is_set()
            assert not req_task.done()
            assert sources.active_uses(source_id) == {"reference_sql": 1}
            del_resp = await client.request(
                "DELETE",
                f"/api/sources/{source_id}",
                json={"confirmed": True},
            )
            assert del_resp.status_code == 409, del_resp.text
        finally:
            worker_release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(req_task, 5)

        assert worker_exited.is_set()
        assert sources.active_uses(source_id) == {}


@pytest.mark.asyncio
async def test_p1_02_suggest_sql_legacy_branch_cancel_keeps_source_lease_until_worker_exits(
    tmp_path: Path, monkeypatch
):
    """P1-02: cancelling suggest-sql (legacy branch) during snapshot copy must keep source lease until thread exits."""
    history, sources, source, datasets, dataset = _make_source_and_dataset(tmp_path)
    settings_path = _write_local_model_settings(tmp_path)
    source_id = source["id"]

    worker_entered = threading.Event()
    worker_release = threading.Event()
    worker_exited = threading.Event()
    orig_copyfile = shutil.copyfile

    def blocking_copyfile(src, dst, *args, **kwargs):
        worker_entered.set()
        try:
            assert worker_release.wait(10), "worker_release timed out"
            return orig_copyfile(src, dst, *args, **kwargs)
        finally:
            worker_exited.set()

    async def stub_runner(question: str, **kwargs):
        return {
            "messages": [{"role": "assistant", "content": [SimpleNamespace(type="text", text='{"checks":[]}')]}],
            "query_results": [],
        }

    monkeypatch.setattr(web, "SourceStore", lambda path: sources)
    monkeypatch.setattr(web.shutil, "copyfile", blocking_copyfile)

    app = create_app(history.path, agent_runner=stub_runner, settings_path=settings_path)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        req_body = json.dumps({"question": "按区域统计金额"}).encode()

        async def receive():
            nonlocal req_body
            if req_body is not None:
                b, req_body = req_body, None
                return {"type": "http.request", "body": b}
            await asyncio.Future()

        async def send(msg):
            pass

        req_task = asyncio.create_task(
            app(
                _make_scope(f"/api/evaluation/datasets/{dataset['id']}/cases/suggest-sql"),
                receive,
                send,
            )
        )
        try:
            assert await asyncio.to_thread(worker_entered.wait, 5)
            assert sources.active_uses(source_id) == {"reference_sql": 1}

            req_task.cancel()
            for _ in range(5):
                await asyncio.sleep(0)

            assert not worker_exited.is_set()
            assert not req_task.done()
            assert sources.active_uses(source_id) == {"reference_sql": 1}
            del_resp = await client.request(
                "DELETE",
                f"/api/sources/{source_id}",
                json={"confirmed": True},
            )
            assert del_resp.status_code == 409, del_resp.text
        finally:
            worker_release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(req_task, 5)

        assert worker_exited.is_set()
        assert sources.active_uses(source_id) == {}


@pytest.mark.asyncio
async def test_p1_02_suggest_sql_legacy_branch_timeout_returns_504_and_preserves_lease_during_thread_work(
    tmp_path: Path, monkeypatch
):
    """P1-02: legacy suggest-sql enforces the same 90s timeout (shortened via constant in test) and never drops lease early."""
    history, sources, source, datasets, dataset = _make_source_and_dataset(tmp_path)
    settings_path = _write_local_model_settings(tmp_path)
    source_id = source["id"]

    # Confirm the default constant is 90s matching the new draft_id branch.
    assert web.REFERENCE_SUGGEST_TIMEOUT_SECONDS == 90
    monkeypatch.setattr(web, "REFERENCE_SUGGEST_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(web, "SourceStore", lambda path: sources)

    # Subcase 1: async runner hangs -> returns 504 promptly and releases lease.
    runner_entered = asyncio.Event()

    async def hanging_runner(question: str, **kwargs):
        runner_entered.set()
        await asyncio.Future()

    app1 = create_app(history.path, agent_runner=hanging_runner, settings_path=settings_path)
    async with app1.router.lifespan_context(app1), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app1), base_url="http://localhost"
    ) as client:
        resp = await asyncio.wait_for(
            client.post(
                f"/api/evaluation/datasets/{dataset['id']}/cases/suggest-sql",
                json={"question": "超时测试"},
            ),
            3,
        )
        assert runner_entered.is_set()
        assert resp.status_code == 504, resp.text
        assert "时限" in resp.json()["detail"]
        assert sources.active_uses(source_id) == {}

    # Subcase 2: timeout fires while worker thread is still copying snapshot -> lease stays held until thread finishes!
    worker_entered = threading.Event()
    worker_release = threading.Event()
    worker_exited = threading.Event()
    timeout_cancel_observed = asyncio.Event()
    orig_copyfile = shutil.copyfile
    orig_uninterruptible = web._run_in_threadpool_uninterruptible

    def blocking_copyfile(src, dst, *args, **kwargs):
        worker_entered.set()
        try:
            assert worker_release.wait(10), "worker_release timed out"
            return orig_copyfile(src, dst, *args, **kwargs)
        finally:
            worker_exited.set()

    async def observe_cancel_uninterruptible(func, *args, **kwargs):
        task = asyncio.current_task()
        if func is blocking_copyfile and task is not None:
            orig_cancel = task.cancel

            def tracked_cancel(*c_args, **c_kwargs):
                timeout_cancel_observed.set()
                return orig_cancel(*c_args, **c_kwargs)

            monkeypatch.setattr(task, "cancel", tracked_cancel)
        return await orig_uninterruptible(func, *args, **kwargs)

    monkeypatch.setattr(web.shutil, "copyfile", blocking_copyfile)
    monkeypatch.setattr(web, "_run_in_threadpool_uninterruptible", observe_cancel_uninterruptible)

    app2 = create_app(history.path, agent_runner=hanging_runner, settings_path=settings_path)
    async with app2.router.lifespan_context(app2), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app2), base_url="http://localhost"
    ) as client:
        post_task = asyncio.create_task(
            client.post(
                f"/api/evaluation/datasets/{dataset['id']}/cases/suggest-sql",
                json={"question": "线程中超时测试"},
            )
        )
        try:
            assert await asyncio.to_thread(worker_entered.wait, 5)
            # Deterministically wait until asyncio.timeout actually cancels the request task!
            await asyncio.wait_for(timeout_cancel_observed.wait(), 3)
            for _ in range(3):
                await asyncio.sleep(0)

            assert not worker_exited.is_set()
            assert not post_task.done()
            assert sources.active_uses(source_id) == {"reference_sql": 1}
        finally:
            worker_release.set()

        resp2 = await asyncio.wait_for(post_task, 5)
        assert worker_exited.is_set()
        assert resp2.status_code == 504, resp2.text
        assert sources.active_uses(source_id) == {}


@pytest.mark.asyncio
async def test_p1_02_source_import_cancel_waits_for_worker_and_preserves_directory_consistency(
    tmp_path: Path, monkeypatch
):
    """P1-02: cancelling POST /api/sources/import during worker execution must not abandon the thread or leave broken staging dirs."""
    history = HistoryStore(tmp_path / "history.db")
    sources = SourceStore(tmp_path / "sources")

    import_entered = threading.Event()
    import_release = threading.Event()
    import_exited = threading.Event()
    orig_import = SourceStore.import_file

    def blocking_import(self, filename, data, name=None):
        import_entered.set()
        try:
            assert import_release.wait(10), "import_release timed out"
            return orig_import(self, filename, data, name)
        finally:
            import_exited.set()

    monkeypatch.setattr(web, "SourceStore", lambda path: sources)
    monkeypatch.setattr(SourceStore, "import_file", blocking_import)

    app = create_app(history.path)
    async with app.router.lifespan_context(app):
        req_body = b"region,amount\nNorth,42\n"

        async def receive():
            nonlocal req_body
            if req_body is not None:
                b, req_body = req_body, None
                return {"type": "http.request", "body": b, "more_body": False}
            await asyncio.Future()

        async def send(msg):
            pass

        scope = _make_scope(
            "/api/sources/import",
            content_type="application/octet-stream",
            query_string=b"filename=metrics.csv&name=CancelSafe",
        )
        req_task = asyncio.create_task(app(scope, receive, send))
        try:
            assert await asyncio.to_thread(import_entered.wait, 5)
            req_task.cancel()
            for _ in range(5):
                await asyncio.sleep(0)

            # Worker thread is still executing: request MUST NOT have abandoned it.
            assert not import_exited.is_set()
            assert not req_task.done()
        finally:
            import_release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(req_task, 5)

        assert import_exited.is_set()
        # Verify directory & metadata consistency: no dangling .import-* staging dirs, published source is intact.
        staging_dirs = list(sources.root.glob(".import-*"))
        assert staging_dirs == []
        listed = sources.list()
        assert len(listed) == 1
        assert listed[0]["name"] == "CancelSafe"
        preview = sources.preview(listed[0]["id"], "metrics")
        assert preview["rows"] == [["North", 42]]


# ---------------------------------------------------------------------------
# P1-03: CI Node Tests Coverage & Consistency
# ---------------------------------------------------------------------------


def test_p1_03_ci_workflow_runs_all_official_node_tests_consistently():
    """P1-03: all three CI jobs in .github/workflows/tests.yml must run all 12 official tests/*.cjs consistently."""
    repo_root = Path(__file__).resolve().parents[1]
    wf_path = repo_root / ".github" / "workflows" / "tests.yml"
    wf_text = wf_path.read_text(encoding="utf-8")

    official_cjs = sorted(
        p.relative_to(repo_root).as_posix() for p in (repo_root / "tests").glob("*.cjs")
    )
    assert len(official_cjs) == 12, f"Expected 12 official .cjs tests, found {len(official_cjs)}: {official_cjs}"
    assert "tests/test_json_fidelity.cjs" in official_cjs
    assert "tests/test_evaluation_history_summary.cjs" in official_cjs

    node_lines = [
        line.strip()
        for line in wf_text.splitlines()
        if "node --test" in line
    ]
    assert len(node_lines) == 2, f"Expected 2 Windows CI jobs with `node --test`, got {len(node_lines)}"

    per_job_sets = []
    for line in node_lines:
        found = re.findall(r"tests/[A-Za-z0-9_]+\.cjs", line)
        assert len(found) == len(set(found)), f"Duplicate .cjs entry in CI line: {line}"
        assert sorted(found) == official_cjs, (
            f"CI job missing or mismatched .cjs tests: missing={sorted(set(official_cjs) - set(found))}, "
            f"extra={sorted(set(found) - set(official_cjs))}"
        )
        per_job_sets.append(tuple(found))

    assert len(set(per_job_sets)) == 1, f"CI jobs have inconsistent Node test order/lists: {per_job_sets}"


# ---------------------------------------------------------------------------
# Phase 1D-A Targeted Lifecycle Fix: Real Uvicorn / Runner.close() & Threadpool Constraints
# ---------------------------------------------------------------------------


_LOOPBACK_HOST = "127." + "0.0.1"


def _bind_ephemeral_socket() -> tuple[socket.socket, int]:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind((_LOOPBACK_HOST, 0))
    sock.listen(16)
    return sock, sock.getsockname()[1]


def _wait_uvicorn_started(server: uvicorn.Server, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.01)
    assert server.started, "Uvicorn server did not start within timeout"


def test_p1_01_real_uvicorn_checkpoint_saving_survives_runner_close(tmp_path: Path, monkeypatch):
    """Test 1: Real uvicorn.Server.run() shutdown during checkpoint_saving must NOT abandon SQLite write,
    drop source lease, or lose session_id / partial / revision consistency when Runner.close() cancels tasks.
    """
    history = HistoryStore(tmp_path / "history.db")
    history.initialize()
    sources = SourceStore(tmp_path / "sources")
    source = sources.import_file("metrics.csv", b"region,amount\nEast,10\nWest,20\n", "Metrics")
    source_id = source["id"]

    write_entered = threading.Event()
    write_release = threading.Event()
    write_committed = threading.Event()
    runner_cancel_seen = threading.Event()
    post_checkpoint_agent_step_ran = threading.Event()

    orig_append = HistoryStore.append
    orig_unint = web._run_in_threadpool_uninterruptible

    def blocking_append(self, *args, **kwargs):
        answer = args[3] if len(args) > 3 else kwargs.get("answer")
        if answer == PARTIAL_ANSWER and not write_entered.is_set():
            write_entered.set()
            assert write_release.wait(10), "write_release timed out"
            res = orig_append(self, *args, **kwargs)
            write_committed.set()
            return res
        return orig_append(self, *args, **kwargs)

    async def observe_runner_cancel(func, *args, **kwargs):
        task = asyncio.current_task()
        if getattr(func, "__func__", func) is blocking_append and task is not None:
            orig_cancel = task.cancel

            def tracked_cancel(*c_args, **c_kwargs):
                runner_cancel_seen.set()
                return orig_cancel(*c_args, **c_kwargs)

            monkeypatch.setattr(task, "cancel", tracked_cancel)
        return await orig_unint(func, *args, **kwargs)

    async def stub_run_agent(user_question: str, **kwargs):
        sink = kwargs["evidence_sink"]
        await sink(1, [QR1])
        post_checkpoint_agent_step_ran.set()
        return {
            "messages": [{"role": "assistant", "content": [SimpleNamespace(type="text", text="不会执行到的总结")]}],
            "executed_sql": [QR1["sql"]],
            "query_results": [QR1],
        }

    monkeypatch.setattr(web, "SourceStore", lambda path: sources)
    monkeypatch.setattr(HistoryStore, "append", blocking_append)
    monkeypatch.setattr(web, "_run_in_threadpool_uninterruptible", observe_runner_cancel)
    monkeypatch.setattr(web, "run_agent", stub_run_agent)
    monkeypatch.setattr(web, "SHUTDOWN_STREAM_TIMEOUT_SECONDS", 0.05)

    app = create_app(history.path, agent_runner=None)
    sock, port = _bind_ephemeral_socket()
    config = uvicorn.Config(app, host=_LOOPBACK_HOST, port=port, log_level="warning", lifespan="on")
    server = uvicorn.Server(config)
    server.install_signal_handlers = lambda: None
    server_exc: list[BaseException] = []

    def serve():
        try:
            server.run(sockets=[sock])
        except BaseException as exc:
            server_exc.append(exc)

    srv_thread = threading.Thread(target=serve, name="test-uvicorn-checkpoint")
    srv_thread.start()
    run_id = None
    try:
        _wait_uvicorn_started(server)
        with httpx.Client(base_url=f"http://{_LOOPBACK_HOST}:{port}", timeout=5.0) as client:
            with client.stream(
                "POST",
                "/api/query/stream",
                json={"question": "统计全部行数", "source_id": source_id},
            ) as resp:
                assert resp.status_code == 200
                for line in resp.iter_lines():
                    if line.startswith("data: "):
                        ev = json.loads(line[6:])
                        if ev["type"] == "started":
                            run_id = ev["run_id"]
                            break
                assert run_id is not None
                assert write_entered.wait(5)
                assert sources.active_uses(source_id) == {"analysis": 1}
            # Client SSE stream closed here.

        # Trigger real Uvicorn shutdown -> lifespan times out -> asyncio.Runner.close() calls _cancel_all_tasks().
        server.should_exit = True
        assert runner_cancel_seen.wait(5), "Runner.close() did not cancel pending work task"
        # Give the server thread a brief bounded window: a buggy implementation exits immediately here.
        srv_thread.join(timeout=0.2)

        # While SQLite write thread is STILL blocked after Runner.close() sent CancelledError:
        assert not write_committed.is_set()
        assert srv_thread.is_alive(), "Uvicorn Runner.close() abandoned the in-flight SQLite checkpoint thread"
        assert sources.active_uses(source_id) == {"analysis": 1}
        assert app.state.shutdown_status == {"clean": False, "jobs_stopped": True, "pending_streams": 1}

        # Release SQLite write and verify full commit + memory & receipt consistency.
        write_release.set()
        assert write_committed.wait(5)
        srv_thread.join(timeout=5.0)
        assert not srv_thread.is_alive()
    finally:
        write_release.set()
        if srv_thread.is_alive():
            srv_thread.join(timeout=5.0)
        sock.close()

    assert server_exc == []
    assert not post_checkpoint_agent_step_ran.is_set()
    assert sources.active_uses(source_id) == {}

    turns = history.recent()
    assert len(turns) == 1
    saved = turns[0]
    assert saved["answer"] == PARTIAL_ANSWER
    assert len(saved["query_results"]) == 1

    # Verify DB revision matches incremented checkpoint revision and receipt matches SQLite.
    with closing(sqlite3.connect(history.path)) as db:
        rev_row = db.execute("SELECT revision FROM conversations WHERE id=?", (saved["session_id"],)).fetchone()
    assert rev_row is not None and rev_row[0] == 1

    cached = app.state.completed_stream_results.get(run_id)
    assert cached is not None
    assert cached["outcome"] == {
        "status": "completed",
        "session_id": saved["session_id"],
        "turn_id": saved["id"],
    }


def test_p1_01_real_uvicorn_final_saving_survives_runner_close(tmp_path: Path, monkeypatch):
    """Test 2: Real uvicorn.Server.run() shutdown during final saving must commit SQLite, hold source lease until
    thread exits, and record status='completed' (NEVER 'cancelled') in completed_stream_results.
    """
    history = HistoryStore(tmp_path / "history.db")
    history.initialize()
    sources = SourceStore(tmp_path / "sources")
    source = sources.import_file("metrics.csv", b"region,amount\nEast,10\nWest,20\n", "Metrics")
    source_id = source["id"]

    write_entered = threading.Event()
    write_release = threading.Event()
    write_committed = threading.Event()
    runner_cancel_seen = threading.Event()

    orig_append = HistoryStore.append
    orig_unint = web._run_in_threadpool_uninterruptible

    def blocking_append(self, *args, **kwargs):
        answer = args[3] if len(args) > 3 else kwargs.get("answer")
        if answer == "最终完整回答" and not write_entered.is_set():
            write_entered.set()
            assert write_release.wait(10), "write_release timed out"
            res = orig_append(self, *args, **kwargs)
            write_committed.set()
            return res
        return orig_append(self, *args, **kwargs)

    async def observe_runner_cancel(func, *args, **kwargs):
        task = asyncio.current_task()
        if getattr(func, "__func__", func) is blocking_append and task is not None:
            orig_cancel = task.cancel

            def tracked_cancel(*c_args, **c_kwargs):
                runner_cancel_seen.set()
                return orig_cancel(*c_args, **c_kwargs)

            monkeypatch.setattr(task, "cancel", tracked_cancel)
        return await orig_unint(func, *args, **kwargs)

    async def stub_run_agent(user_question: str, **kwargs):
        return {
            "messages": [{"role": "assistant", "content": [SimpleNamespace(type="text", text="最终完整回答")]}],
            "executed_sql": [QR1["sql"]],
            "query_results": [QR1],
        }

    monkeypatch.setattr(web, "SourceStore", lambda path: sources)
    monkeypatch.setattr(HistoryStore, "append", blocking_append)
    monkeypatch.setattr(web, "_run_in_threadpool_uninterruptible", observe_runner_cancel)
    monkeypatch.setattr(web, "run_agent", stub_run_agent)
    monkeypatch.setattr(web, "SHUTDOWN_STREAM_TIMEOUT_SECONDS", 0.05)

    app = create_app(history.path, agent_runner=None)
    sock, port = _bind_ephemeral_socket()
    config = uvicorn.Config(app, host=_LOOPBACK_HOST, port=port, log_level="warning", lifespan="on")
    server = uvicorn.Server(config)
    server.install_signal_handlers = lambda: None
    server_exc: list[BaseException] = []

    def serve():
        try:
            server.run(sockets=[sock])
        except BaseException as exc:
            server_exc.append(exc)

    srv_thread = threading.Thread(target=serve, name="test-uvicorn-final-save")
    srv_thread.start()
    run_id = None
    try:
        _wait_uvicorn_started(server)
        with httpx.Client(base_url=f"http://{_LOOPBACK_HOST}:{port}", timeout=5.0) as client:
            with client.stream(
                "POST",
                "/api/query/stream",
                json={"question": "统计最终总金额", "source_id": source_id},
            ) as resp:
                assert resp.status_code == 200
                for line in resp.iter_lines():
                    if line.startswith("data: "):
                        ev = json.loads(line[6:])
                        if ev["type"] == "started":
                            run_id = ev["run_id"]
                            break
                assert run_id is not None
                assert write_entered.wait(5)
                assert sources.active_uses(source_id) == {"analysis": 1}

        server.should_exit = True
        assert runner_cancel_seen.wait(5), "Runner.close() did not cancel pending work task"
        # Give the server thread a brief bounded window: a buggy implementation exits immediately here.
        srv_thread.join(timeout=0.2)

        # While final SQLite write is STILL blocked after Runner.close() cancelled work():
        assert not write_committed.is_set()
        assert srv_thread.is_alive(), "Uvicorn Runner.close() abandoned the in-flight final SQLite save"
        assert sources.active_uses(source_id) == {"analysis": 1}
        assert app.state.shutdown_status == {"clean": False, "jobs_stopped": True, "pending_streams": 1}

        write_release.set()
        assert write_committed.wait(5)
        srv_thread.join(timeout=5.0)
        assert not srv_thread.is_alive()
    finally:
        write_release.set()
        if srv_thread.is_alive():
            srv_thread.join(timeout=5.0)
        sock.close()

    assert server_exc == []
    assert sources.active_uses(source_id) == {}

    turns = history.recent()
    assert len(turns) == 1
    saved = turns[0]
    assert saved["answer"] == "最终完整回答"

    cached = app.state.completed_stream_results.get(run_id)
    assert cached is not None
    assert cached["outcome"] == {
        "status": "completed",
        "session_id": saved["session_id"],
        "turn_id": saved["id"],
    }


def test_p1_01_runner_cancel_all_tasks_keeps_future_out_of_all_tasks_and_waits_for_thread():
    """Test 3: Direct asyncio.Runner.close() / _cancel_all_tasks() simulation proves:
    - inner thread work is NOT an asyncio.Task in asyncio.all_tasks();
    - outer task receiving native cancel still waits for thread completion and gets actual result;
    - zero residual asyncio tasks remain after close.
    """
    worker_entered = threading.Event()
    worker_release = threading.Event()
    worker_exited = threading.Event()
    outer_cancel_seen = threading.Event()
    captured: dict = {}

    def blocking_work():
        worker_entered.set()
        try:
            assert worker_release.wait(10), "worker_release timed out"
            return "committed-value"
        finally:
            worker_exited.set()

    async def outer_coro():
        val, pending_cancel = await web._run_in_threadpool_uninterruptible(
            blocking_work, propagate_cancel=False
        )
        captured["returned_value"] = val
        captured["pending_cancel_type"] = type(pending_cancel).__name__ if pending_cancel else None

    async def setup_and_inspect():
        outer = asyncio.create_task(outer_coro(), name="outer-uninterruptible")
        orig_cancel = outer.cancel

        def tracked_cancel(*args, **kwargs):
            outer_cancel_seen.set()
            return orig_cancel(*args, **kwargs)

        outer.cancel = tracked_cancel  # type: ignore[method-assign]
        assert await asyncio.to_thread(worker_entered.wait, 5)

        # Verify ONLY setup_and_inspect + outer exist in asyncio.all_tasks() — NO inner threadpool Task!
        active_tasks = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
        captured["other_task_names"] = [t.get_name() for t in active_tasks]
        captured["other_task_coros"] = [t.get_coro().__qualname__ for t in active_tasks]
        captured["outer_task"] = outer

    close_done = threading.Event()
    close_exc: list[BaseException] = []

    def run_in_runner():
        try:
            with asyncio.Runner() as runner:
                runner.run(setup_and_inspect())
                captured["loop"] = runner.get_loop()
            # Exited `with asyncio.Runner()` -> Runner.close() -> _cancel_all_tasks(loop) completed!
        except BaseException as exc:
            close_exc.append(exc)
        finally:
            close_done.set()

    t = threading.Thread(target=run_in_runner, name="runner-close-driver")
    t.start()
    try:
        assert outer_cancel_seen.wait(5), "Runner.close() did not invoke cancel on outer task"
        # While worker_release is still unset, outer task must still be waiting for the OS thread!
        assert not worker_exited.is_set()
        assert not close_done.is_set()
        assert captured["other_task_names"] == ["outer-uninterruptible"]
        assert not any("run_in_threadpool" in c for c in captured["other_task_coros"])
    finally:
        worker_release.set()

    assert worker_exited.wait(5)
    assert close_done.wait(5)
    t.join(timeout=5.0)

    assert close_exc == []
    assert captured["returned_value"] == "committed-value"
    assert captured["pending_cancel_type"] == "CancelledError"
    assert captured["outer_task"].done()
    assert captured["loop"].is_closed()


@pytest.mark.asyncio
async def test_p1_01_user_cancel_semantics_across_non_saving_checkpoint_and_final_saving(
    tmp_path: Path, monkeypatch
):
    """Test 4: Verify user /cancel semantics across non-saving, checkpoint_saving, and final saving states."""
    history = HistoryStore(tmp_path / "history.db")
    history.initialize()
    sources = SourceStore(tmp_path / "sources")
    source = sources.import_file("metrics.csv", b"region,amount\nEast,10\nWest,20\n", "Metrics")
    source_id = source["id"]
    deps_url = f"/api/sources/{source_id}/dependencies"

    non_saving_entered = asyncio.Event()
    ckpt_entered = threading.Event()
    ckpt_release = threading.Event()
    ckpt_committed = threading.Event()
    final_entered = threading.Event()
    final_release = threading.Event()
    final_committed = threading.Event()
    orig_append = HistoryStore.append

    def controlled_append(self, *args, **kwargs):
        answer = args[3] if len(args) > 3 else kwargs.get("answer")
        if answer == PARTIAL_ANSWER and not ckpt_entered.is_set():
            ckpt_entered.set()
            assert ckpt_release.wait(10)
            res = orig_append(self, *args, **kwargs)
            ckpt_committed.set()
            return res
        if answer == "最终保存不可取消" and not final_entered.is_set():
            final_entered.set()
            assert final_release.wait(10)
            res = orig_append(self, *args, **kwargs)
            final_committed.set()
            return res
        return orig_append(self, *args, **kwargs)

    async def stub_run_agent(user_question: str, **kwargs):
        if user_question == "统计非保存态取消":
            non_saving_entered.set()
            await asyncio.Future()
        if user_question == "统计检查点态取消":
            await kwargs["evidence_sink"](1, [QR1])
            return {
                "messages": [{"role": "assistant", "content": [SimpleNamespace(type="text", text="不会生成的总结")]}],
                "executed_sql": [QR1["sql"]],
                "query_results": [QR1],
            }
        return {
            "messages": [{"role": "assistant", "content": [SimpleNamespace(type="text", text="最终保存不可取消")]}],
            "executed_sql": [QR1["sql"]],
            "query_results": [QR1],
        }

    monkeypatch.setattr(web, "SourceStore", lambda path: sources)
    monkeypatch.setattr(HistoryStore, "append", controlled_append)
    monkeypatch.setattr(web, "run_agent", stub_run_agent)

    app = create_app(history.path, agent_runner=None)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        async def start_sse(question: str):
            req_body = json.dumps({"question": question, "source_id": source_id}).encode()
            started_q = asyncio.Queue()
            events: list[dict] = []

            async def receive():
                nonlocal req_body
                if req_body is not None:
                    b, req_body = req_body, None
                    return {"type": "http.request", "body": b}
                await asyncio.Future()

            async def send(msg):
                body = msg.get("body", b"")
                if body.startswith(b"data: "):
                    ev = json.loads(body[6:])
                    events.append(ev)
                    if ev["type"] == "started":
                        started_q.put_nowait(ev["run_id"])

            task = asyncio.create_task(app(_make_scope("/api/query/stream"), receive, send))
            rid = await asyncio.wait_for(started_q.get(), 5)
            return task, rid, events

        # Case A: Non-saving state -> /cancel returns stopped=True and cancels promptly without saving.
        t_a, rid_a, ev_a = await start_sse("统计非保存态取消")
        await asyncio.wait_for(non_saving_entered.wait(), 5)
        assert (await client.post(f"/api/query/stream/{rid_a}/cancel", json={})).json() == {"stopped": True}
        await asyncio.wait_for(t_a, 5)
        assert ev_a[-1]["type"] == "cancelled"
        assert (await client.get(f"/api/query/stream/{rid_a}/result")).json() == {"status": "cancelled"}
        assert (await client.get(deps_url)).json()["active"] == {}
        assert history.recent() == []

        # Case B: checkpoint_saving state -> /cancel waits for checkpoint write, syncs partial, emits finished.
        t_b, rid_b, ev_b = await start_sse("统计检查点态取消")
        try:
            assert await asyncio.to_thread(ckpt_entered.wait, 5)
            assert (await client.post(f"/api/query/stream/{rid_b}/cancel", json={})).json() == {"stopped": True}
            assert not ckpt_committed.is_set()
            assert (await client.get(deps_url)).json()["active"] == {"analysis": 1}
        finally:
            ckpt_release.set()
        assert await asyncio.to_thread(ckpt_committed.wait, 5)
        await asyncio.wait_for(t_b, 5)
        assert ev_b[-1]["type"] == "finished"
        assert ev_b[-1]["result"]["answer"] == PARTIAL_ANSWER
        assert (await client.get(f"/api/query/stream/{rid_b}/result")).json() == {
            "status": "completed",
            "session_id": ev_b[-1]["result"]["session_id"],
            "turn_id": ev_b[-1]["result"]["id"],
        }
        assert (await client.get(deps_url)).json()["active"] == {}

        # Case C: final saving state -> /cancel is rejected (stopped=False) and final commit succeeds.
        t_c, rid_c, ev_c = await start_sse("统计最终保存")
        try:
            assert await asyncio.to_thread(final_entered.wait, 5)
            assert (await client.post(f"/api/query/stream/{rid_c}/cancel", json={})).json() == {"stopped": False}
            assert not final_committed.is_set()
            assert (await client.get(deps_url)).json()["active"] == {"analysis": 1}
        finally:
            final_release.set()
        assert await asyncio.to_thread(final_committed.wait, 5)
        await asyncio.wait_for(t_c, 5)
        assert ev_c[-1]["type"] == "finished"
        assert ev_c[-1]["result"]["answer"] == "最终保存不可取消"
        assert (await client.get(f"/api/query/stream/{rid_c}/result")).json() == {
            "status": "completed",
            "session_id": ev_c[-1]["result"]["session_id"],
            "turn_id": ev_c[-1]["result"]["id"],
        }
        assert (await client.get(deps_url)).json()["active"] == {}


@pytest.mark.asyncio
async def test_p1_01_uninterruptible_threadpool_contextvars_bounds_and_exceptions():
    """Test 5: Verify contextvars propagation, bounded thread concurrency, exception propagation, and no unbounded growth."""
    # 1. ContextVar propagation & isolation
    cvar: contextvars.ContextVar[str] = contextvars.ContextVar("p1da_test_ctx", default="default")
    token = cvar.set("caller-context-value")
    try:
        def read_and_mutate_ctx():
            seen = cvar.get()
            cvar.set("worker-only-mutation")
            return seen

        observed = await web._run_in_threadpool_uninterruptible(read_and_mutate_ctx)
        assert observed == "caller-context-value"
        assert cvar.get() == "caller-context-value"
    finally:
        cvar.reset(token)

    # 2. Exception propagation (normal & while concurrently cancelled)
    class CustomWorkerError(RuntimeError):
        pass

    def fail_normal():
        raise CustomWorkerError("worker-boom")

    with pytest.raises(CustomWorkerError, match="worker-boom"):
        await web._run_in_threadpool_uninterruptible(fail_normal)

    err_entered = threading.Event()
    err_release = threading.Event()

    def fail_under_cancel():
        err_entered.set()
        assert err_release.wait(10)
        raise CustomWorkerError("boom-under-cancel")

    err_task = asyncio.create_task(web._run_in_threadpool_uninterruptible(fail_under_cancel))
    assert await asyncio.to_thread(err_entered.wait, 5)
    err_task.cancel()
    for _ in range(3):
        await asyncio.sleep(0)
    assert not err_task.done()
    err_release.set()
    with pytest.raises(CustomWorkerError, match="boom-under-cancel"):
        await asyncio.wait_for(err_task, 5)

    # 3. Bounded concurrency cap & thread reuse (no unbounded thread creation)
    loop = asyncio.get_running_loop()
    prev_executor = getattr(loop, "_default_executor", None)
    bounded = concurrent.futures.ThreadPoolExecutor(max_workers=2, thread_name_prefix="p1da-bounded")
    loop.set_default_executor(bounded)
    try:
        lock = threading.Lock()
        in_flight = 0
        max_concurrent = 0
        thread_ids: set[int] = set()
        first_batch_ready = threading.Barrier(2, timeout=5)
        first_batch_release = threading.Event()

        def bounded_work(idx: int):
            nonlocal in_flight, max_concurrent
            with lock:
                in_flight += 1
                max_concurrent = max(max_concurrent, in_flight)
                thread_ids.add(threading.get_ident())
            try:
                if idx < 2:
                    first_batch_ready.wait()
                    assert first_batch_release.wait(5)
                return idx * 10
            finally:
                with lock:
                    in_flight -= 1

        tasks = [
            asyncio.create_task(web._run_in_threadpool_uninterruptible(bounded_work, i))
            for i in range(6)
        ]
        # Wait until 2 workers fill the pool, then release all 6 jobs.
        def release_when_full():
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                with lock:
                    if max_concurrent >= 2:
                        break
                time.sleep(0.005)
            first_batch_release.set()

        releaser = threading.Thread(target=release_when_full)
        releaser.start()
        try:
            results = await asyncio.wait_for(asyncio.gather(*tasks), 5)
        finally:
            first_batch_release.set()
            releaser.join(timeout=5.0)

        assert results == [0, 10, 20, 30, 40, 50]
        assert max_concurrent == 2, f"Expected concurrency capped at 2, observed {max_concurrent}"
        assert len(thread_ids) <= 2, f"Expected thread reuse (<=2 threads), observed {len(thread_ids)}"
    finally:
        if prev_executor is not None:
            loop.set_default_executor(prev_executor)
        else:
            loop._default_executor = None  # type: ignore[attr-defined]
        bounded.shutdown(wait=True)



@pytest.mark.asyncio
async def test_p1_b1_query_preparation_releases_global_lock_for_other_transport(tmp_path: Path, monkeypatch):
    history, sources, source, _, _ = _make_source_and_dataset(tmp_path)
    settings_path = _write_local_model_settings(tmp_path)
    monkeypatch.setattr(web, "SourceStore", lambda path: sources)

    entered = asyncio.Queue()
    release = asyncio.Event()
    original_uninterruptible = web._run_in_threadpool_uninterruptible

    async def gated_uninterruptible(func, *args, **kwargs):
        if getattr(func, "__name__", "") == "prepare_query":
            entered.put_nowait(True)
            await release.wait()
        return await original_uninterruptible(func, *args, **kwargs)

    async def stub_runner(question: str, **kwargs):
        return {
            "messages": [{
                "role": "assistant",
                "content": [SimpleNamespace(type="text", text="准备阶段并发验证")],
            }],
            "executed_sql": [],
            "query_results": [],
        }

    monkeypatch.setattr(web, "_run_in_threadpool_uninterruptible", gated_uninterruptible)
    app = create_app(history.path, agent_runner=stub_runner, settings_path=settings_path)

    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        first = asyncio.create_task(client.post(
            "/api/query", json={"question": "first", "source_id": source["id"]}
        ))
        await asyncio.wait_for(entered.get(), 3)
        second = asyncio.create_task(client.post(
            "/api/query/stream", json={"question": "second", "source_id": source["id"]}
        ))
        try:
            await asyncio.wait_for(entered.get(), 3)
        finally:
            release.set()

        first_response, second_response = await asyncio.wait_for(
            asyncio.gather(first, second), 10
        )
        assert first_response.status_code == 200, first_response.text
        assert second_response.status_code == 200, second_response.text


@pytest.mark.asyncio
async def test_p1_b1_lifespan_cancels_query_still_in_preparation(tmp_path: Path, monkeypatch):
    history, sources, source, _, _ = _make_source_and_dataset(tmp_path)
    settings_path = _write_local_model_settings(tmp_path)
    monkeypatch.setattr(web, "SourceStore", lambda path: sources)

    startup = asyncio.Event()
    exit_lifespan = asyncio.Event()
    prepare_entered = asyncio.Event()
    prepare_release = asyncio.Event()
    original_uninterruptible = web._run_in_threadpool_uninterruptible

    async def gated_uninterruptible(func, *args, **kwargs):
        if getattr(func, "__name__", "") == "prepare_query":
            prepare_entered.set()
            await prepare_release.wait()
        return await original_uninterruptible(func, *args, **kwargs)

    async def unused_runner(question: str, **kwargs):
        return {"messages": [{"role": "assistant", "content": [
            SimpleNamespace(type="text", text="unused")
        ]}], "executed_sql": [], "query_results": []}

    monkeypatch.setattr(web, "_run_in_threadpool_uninterruptible", gated_uninterruptible)
    app = create_app(history.path, agent_runner=unused_runner, settings_path=settings_path)

    async def serve_lifespan():
        async with app.router.lifespan_context(app):
            startup.set()
            await exit_lifespan.wait()

    serving = asyncio.create_task(serve_lifespan())
    request_task = None
    try:
        await asyncio.wait_for(startup.wait(), 3)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost"
        ) as client:
            request_task = asyncio.create_task(client.post(
                "/api/query", json={"question": "shutdown during preparation", "source_id": source["id"]}
            ))
            await asyncio.wait_for(prepare_entered.wait(), 3)
            exit_lifespan.set()
            await asyncio.wait_for(serving, 3)
            assert request_task.cancelled()
            assert app.state.shutdown_status == {
                "clean": True, "jobs_stopped": True, "pending_streams": 0,
            }
    finally:
        prepare_release.set()
        exit_lifespan.set()
        if not serving.done():
            await asyncio.wait_for(serving, 3)
        if request_task is not None and not request_task.done():
            request_task.cancel()
            try:
                await request_task
            except asyncio.CancelledError:
                pass


# ---------------------------------------------------------------------------
# Phase 1D-B1: Two-Phase Query Registration, Lock Granularity & Cancel Safety
# ---------------------------------------------------------------------------


def _seed_b1_sessions(history: HistoryStore, source: dict, count: int) -> list[tuple[str, int]]:
    history.initialize()
    result = []
    for i in range(1, count + 1):
        saved = history.append(
            None,
            None,
            f"seed-q-{i}",
            f"seed-a-{i}",
            [],
            [],
            source_id=source["id"],
            source_name=source["name"],
        )
        result.append((saved["session_id"], saved["id"]))
    return result


class _B1ObservedLock:
    """Observable asyncio.Lock wrapper for deterministic lock-wait cancellation testing."""

    def __init__(self, lock_cls=asyncio.Lock) -> None:
        self._lock = lock_cls()
        self.contended = asyncio.Event()
        self.waiters: list[asyncio.Task] = []
        self.waiter_stacks: dict[asyncio.Task, list[str]] = {}
        self.cancelled_waiters: list[asyncio.Task] = []
        self.acquired_after_wait: list[asyncio.Task] = []

    def locked(self) -> bool:
        return self._lock.locked()

    async def acquire_direct(self) -> None:
        await self._lock.acquire()

    def release_direct(self) -> None:
        self._lock.release()

    async def __aenter__(self):
        task = asyncio.current_task()
        waited = self._lock.locked()
        if waited and task is not None:
            self.waiters.append(task)
            self.waiter_stacks[task] = [info.function for info in inspect.stack()]
            self.contended.set()
        try:
            await self._lock.acquire()
        except asyncio.CancelledError:
            if waited and task is not None:
                self.cancelled_waiters.append(task)
            raise
        finally:
            if waited and task is not None and task in self.waiters:
                self.waiters.remove(task)
        if waited and task is not None:
            self.acquired_after_wait.append(task)
        return self

    async def __aexit__(self, exc_type, exc, tb):
        self._lock.release()


def _create_app_with_b1_observed_lock(monkeypatch: pytest.MonkeyPatch, history_path: Path, **kwargs):
    real_lock_cls = asyncio.Lock
    created: list[_B1ObservedLock] = []

    def make_lock():
        lock = _B1ObservedLock(real_lock_cls)
        created.append(lock)
        return lock

    with monkeypatch.context() as patch:
        patch.setattr(web.asyncio, "Lock", make_lock)
        app = create_app(history_path, **kwargs)
    assert len(created) == 1
    return app, created[0]


async def _ok_stub_runner(question: str, **kwargs):
    return {
        "messages": [{"role": "assistant", "content": [SimpleNamespace(type="text", text=f"ok:{question}")]}],
        "executed_sql": [],
        "query_results": [],
    }


@pytest.mark.asyncio
async def test_p1_b1_01_different_sessions_prepare_in_parallel(tmp_path: Path, monkeypatch):
    """1D-B1 #1: Two distinct sessions must enter prepare_query in parallel in real OS threads."""
    history, sources, source, _, _ = _make_source_and_dataset(tmp_path)
    (s1, _), (s2, _) = _seed_b1_sessions(history, source, 2)
    settings_path = _write_local_model_settings(tmp_path)
    monkeypatch.setattr(web, "SourceStore", lambda path: sources)

    both_in_prepare = threading.Barrier(2, timeout=5)
    orig_context = HistoryStore.context

    def barrier_context(self, session_id, *args, **kwargs):
        if session_id in (s1, s2):
            both_in_prepare.wait()
        return orig_context(self, session_id, *args, **kwargs)

    monkeypatch.setattr(HistoryStore, "context", barrier_context)
    app = create_app(history.path, agent_runner=_ok_stub_runner, settings_path=settings_path)

    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        t1 = asyncio.create_task(client.post("/api/query", json={"question": "q1", "session_id": s1}))
        t2 = asyncio.create_task(client.post("/api/query", json={"question": "q2", "session_id": s2}))
        r1, r2 = await asyncio.wait_for(asyncio.gather(t1, t2), 10)
        assert r1.status_code == 200, r1.text
        assert r2.status_code == 200, r2.text

        # Reservations cleanly released: both sessions can now be deleted.
        assert (await client.delete(f"/api/conversations/{s1}")).status_code == 200
        assert (await client.delete(f"/api/conversations/{s2}")).status_code == 200


@pytest.mark.asyncio
async def test_p1_b1_02_same_session_query_mutex_during_preparation(tmp_path: Path, monkeypatch):
    """1D-B1 #2: Duplicate POST /api/query on same session during preparing returns 409 without second prepare_query."""
    history, sources, source, _, _ = _make_source_and_dataset(tmp_path)
    (s1,) = [sid for sid, _ in _seed_b1_sessions(history, source, 1)]
    settings_path = _write_local_model_settings(tmp_path)
    monkeypatch.setattr(web, "SourceStore", lambda path: sources)

    entered = threading.Event()
    release = threading.Event()
    call_count = 0
    orig_context = HistoryStore.context

    def gated_context(self, session_id, *args, **kwargs):
        nonlocal call_count
        if session_id == s1:
            call_count += 1
            if call_count == 1:
                entered.set()
                assert release.wait(10)
        return orig_context(self, session_id, *args, **kwargs)

    monkeypatch.setattr(HistoryStore, "context", gated_context)
    app = create_app(history.path, agent_runner=_ok_stub_runner, settings_path=settings_path)

    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        t1 = asyncio.create_task(client.post("/api/query", json={"question": "first", "session_id": s1}))
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            dup = await client.post("/api/query", json={"question": "second", "session_id": s1})
            assert dup.status_code == 409, dup.text
            assert "已有分析正在进行" in dup.json()["detail"]
            assert call_count == 1
        finally:
            release.set()
        r1 = await asyncio.wait_for(t1, 5)
        assert r1.status_code == 200, r1.text

        # Follow-up succeeds once reservation is released.
        r_next = await client.post("/api/query", json={"question": "third", "session_id": s1})
        assert r_next.status_code == 200, r_next.text
        assert call_count == 2


@pytest.mark.asyncio
async def test_p1_b1_03_same_session_stream_mutex_during_preparation(tmp_path: Path, monkeypatch):
    """1D-B1 #3: Duplicate POST /api/query/stream on same session during preparing returns 409 without second prepare_query."""
    history, sources, source, _, _ = _make_source_and_dataset(tmp_path)
    (s1,) = [sid for sid, _ in _seed_b1_sessions(history, source, 1)]
    settings_path = _write_local_model_settings(tmp_path)
    monkeypatch.setattr(web, "SourceStore", lambda path: sources)

    entered = threading.Event()
    release = threading.Event()
    call_count = 0
    orig_context = HistoryStore.context

    def gated_context(self, session_id, *args, **kwargs):
        nonlocal call_count
        if session_id == s1:
            call_count += 1
            if call_count == 1:
                entered.set()
                assert release.wait(10)
        return orig_context(self, session_id, *args, **kwargs)

    monkeypatch.setattr(HistoryStore, "context", gated_context)
    app = create_app(history.path, agent_runner=_ok_stub_runner, settings_path=settings_path)

    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        t1 = asyncio.create_task(client.post("/api/query/stream", json={"question": "s1", "session_id": s1}))
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            dup = await client.post("/api/query/stream", json={"question": "s2", "session_id": s1})
            assert dup.status_code == 409, dup.text
            assert call_count == 1
        finally:
            release.set()
        r1 = await asyncio.wait_for(t1, 5)
        assert r1.status_code == 200, r1.text

        r_next = await client.post("/api/query/stream", json={"question": "s3", "session_id": s1})
        assert r_next.status_code == 200, r_next.text
        assert call_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("first_path,second_path", [("/api/query", "/api/query/stream"), ("/api/query/stream", "/api/query")])
async def test_p1_b1_04_cross_transport_same_session_mutex_during_preparation(
    tmp_path: Path, monkeypatch, first_path: str, second_path: str
):
    """1D-B1 #4: Cross-transport (/api/query <-> /api/query/stream) mutex holds during preparing."""
    history, sources, source, _, _ = _make_source_and_dataset(tmp_path)
    (s1,) = [sid for sid, _ in _seed_b1_sessions(history, source, 1)]
    settings_path = _write_local_model_settings(tmp_path)
    monkeypatch.setattr(web, "SourceStore", lambda path: sources)

    entered = threading.Event()
    release = threading.Event()
    call_count = 0
    orig_context = HistoryStore.context

    def gated_context(self, session_id, *args, **kwargs):
        nonlocal call_count
        if session_id == s1:
            call_count += 1
            if call_count == 1:
                entered.set()
                assert release.wait(10)
        return orig_context(self, session_id, *args, **kwargs)

    monkeypatch.setattr(HistoryStore, "context", gated_context)
    app = create_app(history.path, agent_runner=_ok_stub_runner, settings_path=settings_path)

    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        t1 = asyncio.create_task(client.post(first_path, json={"question": "first", "session_id": s1}))
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            r_dup = await client.post(second_path, json={"question": "second", "session_id": s1})
            assert r_dup.status_code == 409, r_dup.text
            assert call_count == 1
        finally:
            release.set()
        r1 = await asyncio.wait_for(t1, 5)
        assert r1.status_code == 200, r1.text

        r2 = await client.post(second_path, json={"question": "after", "session_id": s1})
        assert r2.status_code == 200, r2.text
        assert call_count == 2


@pytest.mark.asyncio
async def test_p1_b1_05_global_concurrency_limit_4_includes_preparing_and_recovers(tmp_path: Path, monkeypatch):
    """1D-B1 #5: 4 preparing requests occupy all 4 slots in parallel; 5th gets 429; releasing allows retry."""
    history, sources, source, _, _ = _make_source_and_dataset(tmp_path)
    s1, s2, s3, s4, s5 = [sid for sid, _ in _seed_b1_sessions(history, source, 5)]
    settings_path = _write_local_model_settings(tmp_path)
    monkeypatch.setattr(web, "SourceStore", lambda path: sources)

    first_four = {s1, s2, s3, s4}
    all_four_entered = threading.Event()
    release_four = threading.Event()
    entered_sessions: set[str] = set()
    seen_s5_before_release = threading.Event()
    lock = threading.Lock()
    orig_context = HistoryStore.context

    def gated_context(self, session_id, *args, **kwargs):
        if session_id in first_four:
            with lock:
                entered_sessions.add(session_id)
                if len(entered_sessions) == 4:
                    all_four_entered.set()
            assert release_four.wait(10)
        elif session_id == s5 and not release_four.is_set():
            seen_s5_before_release.set()
        return orig_context(self, session_id, *args, **kwargs)

    monkeypatch.setattr(HistoryStore, "context", gated_context)
    app = create_app(history.path, agent_runner=_ok_stub_runner, settings_path=settings_path)

    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        tasks = [
            asyncio.create_task(client.post("/api/query", json={"question": "q1", "session_id": s1})),
            asyncio.create_task(client.post("/api/query/stream", json={"question": "q2", "session_id": s2})),
            asyncio.create_task(client.post("/api/query", json={"question": "q3", "session_id": s3})),
            asyncio.create_task(client.post("/api/query/stream", json={"question": "q4", "session_id": s4})),
        ]
        try:
            assert await asyncio.to_thread(all_four_entered.wait, 5)
            fifth_q = await client.post("/api/query", json={"question": "q5", "session_id": s5})
            fifth_s = await client.post("/api/query/stream", json={"question": "q5s", "session_id": s5})
            assert fifth_q.status_code == 429, fifth_q.text
            assert fifth_s.status_code == 429, fifth_s.text
            assert not seen_s5_before_release.is_set()
        finally:
            release_four.set()

        responses = await asyncio.wait_for(asyncio.gather(*tasks), 10)
        assert all(r.status_code == 200 for r in responses)

        retry_s5 = await client.post("/api/query", json={"question": "q5_retry", "session_id": s5})
        assert retry_s5.status_code == 200, retry_s5.text


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["/api/query", "/api/query/stream"])
async def test_p1_b1_06_prepare_failure_releases_reservation_and_slot(tmp_path: Path, monkeypatch, endpoint: str):
    """1D-B1 #6: Failure inside prepare_query must release both session mutex and global concurrency slot."""
    history, sources, source, _, _ = _make_source_and_dataset(tmp_path)
    s1, s2, s3, s4 = [sid for sid, _ in _seed_b1_sessions(history, source, 4)]
    settings_path = _write_local_model_settings(tmp_path)
    monkeypatch.setattr(web, "SourceStore", lambda path: sources)

    fail_once = {"armed": True}
    orig_context = HistoryStore.context

    def failing_context(self, session_id, *args, **kwargs):
        if session_id == s1 and fail_once["armed"]:
            fail_once["armed"] = False
            raise sqlite3.OperationalError("simulated read error")
        return orig_context(self, session_id, *args, **kwargs)

    monkeypatch.setattr(HistoryStore, "context", failing_context)

    entered_4 = asyncio.Event()
    release_4 = asyncio.Event()
    running_count = 0

    async def counting_runner(question: str, **kwargs):
        nonlocal running_count
        if question.startswith("slot-"):
            running_count += 1
            if running_count == 4:
                entered_4.set()
            await release_4.wait()
        return await _ok_stub_runner(question, **kwargs)

    app = create_app(history.path, agent_runner=counting_runner, settings_path=settings_path)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        failed = await client.post(endpoint, json={"question": "boom", "session_id": s1})
        assert failed.status_code == 500, failed.text

        # Same session can immediately succeed again.
        recovered = await client.post(endpoint, json={"question": "ok", "session_id": s1})
        assert recovered.status_code == 200, recovered.text

        # All 4 global slots are available (zero leak).
        slot_tasks = [
            asyncio.create_task(client.post("/api/query", json={"question": f"slot-{i}", "session_id": sid}))
            for i, sid in enumerate((s1, s2, s3, s4), 1)
        ]
        try:
            await asyncio.wait_for(entered_4.wait(), 5)
        finally:
            release_4.set()
        slot_resps = await asyncio.wait_for(asyncio.gather(*slot_tasks), 10)
        assert all(r.status_code == 200 for r in slot_resps)


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["/api/query", "/api/query/stream"])
async def test_p1_b1_07_user_cancel_during_prepare_waits_for_thread_then_releases_slot(
    tmp_path: Path, monkeypatch, endpoint: str
):
    """1D-B1 #7: Native cancellation during prepare_query waits for OS thread to exit before releasing reservation."""
    history, sources, source, _, _ = _make_source_and_dataset(tmp_path)
    (s1, _), (s2, _) = _seed_b1_sessions(history, source, 2)
    settings_path = _write_local_model_settings(tmp_path)
    monkeypatch.setattr(web, "SourceStore", lambda path: sources)

    prep_entered = threading.Event()
    prep_release = threading.Event()
    prep_exited = threading.Event()
    agent_called = threading.Event()
    orig_context = HistoryStore.context

    def blocking_context(self, session_id, *args, **kwargs):
        if session_id == s1 and not prep_entered.is_set():
            prep_entered.set()
            try:
                assert prep_release.wait(10)
                return orig_context(self, session_id, *args, **kwargs)
            finally:
                prep_exited.set()
        return orig_context(self, session_id, *args, **kwargs)

    async def tracked_runner(question: str, **kwargs):
        if question == "cancel-in-prepare":
            agent_called.set()
        return await _ok_stub_runner(question, **kwargs)

    monkeypatch.setattr(HistoryStore, "context", blocking_context)
    app = create_app(history.path, agent_runner=tracked_runner, settings_path=settings_path)

    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        req_task = asyncio.create_task(
            client.post(endpoint, json={"question": "cancel-in-prepare", "session_id": s1})
        )
        try:
            assert await asyncio.to_thread(prep_entered.wait, 5)
            req_task.cancel()
            for _ in range(5):
                await asyncio.sleep(0)

            # Worker thread is still executing prepare_query: reservation MUST remain held (not abandoned)!
            assert not prep_exited.is_set()
            assert not req_task.done()
            assert (await client.delete(f"/api/conversations/{s1}")).status_code == 409

            # Unrelated session s2 is unaffected and succeeds immediately.
            r_s2 = await client.post("/api/query", json={"question": "other-session-ok", "session_id": s2})
            assert r_s2.status_code == 200, r_s2.text
        finally:
            prep_release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(req_task, 5)

        assert prep_exited.is_set()
        assert not agent_called.is_set()
        # Reservation now cleanly released: s1 can be queried and deleted.
        r_after = await client.post(endpoint, json={"question": "after-cancel", "session_id": s1})
        assert r_after.status_code == 200, r_after.text
        assert (await client.delete(f"/api/conversations/{s1}")).status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["/api/query", "/api/query/stream"])
async def test_p1_b1_08_lifespan_shutdown_during_prepare_waits_for_thread_and_blocks_agent(
    tmp_path: Path, monkeypatch, endpoint: str
):
    """1D-B1 #8: Lifespan shutdown detects preparing task, waits for OS thread, never starts Agent, rejects new requests with 503."""
    history, sources, source, _, _ = _make_source_and_dataset(tmp_path)
    (s1, _), (s2, _) = _seed_b1_sessions(history, source, 2)
    settings_path = _write_local_model_settings(tmp_path)
    monkeypatch.setattr(web, "SourceStore", lambda path: sources)

    startup = asyncio.Event()
    exit_lifespan = asyncio.Event()
    prep_entered = threading.Event()
    prep_release = threading.Event()
    prep_exited = threading.Event()
    agent_called = threading.Event()
    orig_context = HistoryStore.context

    def blocking_context(self, session_id, *args, **kwargs):
        if session_id == s1 and not prep_entered.is_set():
            prep_entered.set()
            try:
                assert prep_release.wait(10)
                return orig_context(self, session_id, *args, **kwargs)
            finally:
                prep_exited.set()
        return orig_context(self, session_id, *args, **kwargs)

    async def tracked_runner(question: str, **kwargs):
        agent_called.set()
        return await _ok_stub_runner(question, **kwargs)

    monkeypatch.setattr(HistoryStore, "context", blocking_context)
    app = create_app(history.path, agent_runner=tracked_runner, settings_path=settings_path)

    async def serve_lifespan():
        async with app.router.lifespan_context(app):
            startup.set()
            await exit_lifespan.wait()

    serving = asyncio.create_task(serve_lifespan())
    req_task = None
    try:
        await asyncio.wait_for(startup.wait(), 3)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost"
        ) as client:
            req_task = asyncio.create_task(
                client.post(endpoint, json={"question": "shutdown-during-prepare", "session_id": s1})
            )
            assert await asyncio.to_thread(prep_entered.wait, 5)

            exit_lifespan.set()
            for _ in range(5):
                await asyncio.sleep(0)

            # While OS thread is still inside prepare_query, lifespan MUST wait and not abandon it.
            assert not prep_exited.is_set()
            assert not serving.done()
            assert not req_task.done()

            # New requests during shutdown are rejected with 503.
            new_during_shutdown = await client.post(endpoint, json={"question": "too-late", "session_id": s2})
            assert new_during_shutdown.status_code == 503, new_during_shutdown.text

            prep_release.set()
            assert await asyncio.to_thread(prep_exited.wait, 5)
            await asyncio.wait_for(serving, 5)
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(req_task, 5)

            assert not agent_called.is_set()
            assert app.state.shutdown_status == {
                "clean": True,
                "jobs_stopped": True,
                "pending_streams": 0,
            }
            # Reservation cleared: session deletion is not blocked by any leaked placeholder.
            assert (await client.delete(f"/api/conversations/{s1}")).status_code == 200
    finally:
        prep_release.set()
        exit_lifespan.set()
        if req_task is not None and not req_task.done():
            req_task.cancel()
            try:
                await req_task
            except BaseException:
                pass
        if not serving.done():
            await asyncio.wait_for(serving, 5)


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["/api/query", "/api/query/stream"])
async def test_p1_b1_09_delete_session_and_history_rejected_during_prepare(
    tmp_path: Path, monkeypatch, endpoint: str
):
    """1D-B1 #9: Deleting session / history / modifying scope must be rejected with 409 while preparing."""
    history, sources, source, _, _ = _make_source_and_dataset(tmp_path)
    (s1, turn_id) = _seed_b1_sessions(history, source, 1)[0]
    settings_path = _write_local_model_settings(tmp_path)
    monkeypatch.setattr(web, "SourceStore", lambda path: sources)

    entered = threading.Event()
    release = threading.Event()
    orig_context = HistoryStore.context

    def gated_context(self, session_id, *args, **kwargs):
        if session_id == s1 and not entered.is_set():
            entered.set()
            assert release.wait(10)
        return orig_context(self, session_id, *args, **kwargs)

    monkeypatch.setattr(HistoryStore, "context", gated_context)
    app = create_app(history.path, agent_runner=_ok_stub_runner, settings_path=settings_path)

    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        req_task = asyncio.create_task(
            client.post(endpoint, json={"question": "protect-during-prepare", "session_id": s1})
        )
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            assert (await client.delete(f"/api/conversations/{s1}")).status_code == 409
            assert (await client.delete(f"/api/history/{turn_id}")).status_code == 409
            assert (
                await client.put(
                    f"/api/conversations/{s1}/analysis-scope",
                    json={"topic": "测试", "rules": ["规则1"]},
                )
            ).status_code == 409
        finally:
            release.set()

        resp = await asyncio.wait_for(req_task, 5)
        assert resp.status_code == 200, resp.text
        assert (await client.delete(f"/api/conversations/{s1}")).status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["/api/query", "/api/query/stream"])
async def test_p1_b1_10_native_cancel_during_release_lock_wait_still_clears_reservation(
    tmp_path: Path, monkeypatch, endpoint: str
):
    """1D-B1 #10: Native Task.cancel() while release_query_reservation() awaits contended active_streams_lock must NOT leak reservation."""
    history, sources, source, _, _ = _make_source_and_dataset(tmp_path)
    s1, s_other, s3, s4, s5 = [sid for sid, _ in _seed_b1_sessions(history, source, 5)]
    settings_path = _write_local_model_settings(tmp_path)
    monkeypatch.setattr(web, "SourceStore", lambda path: sources)

    prep_entered = threading.Event()
    prep_fail_release = threading.Event()
    other_entered = asyncio.Event()
    other_release = asyncio.Event()
    orig_context = HistoryStore.context

    def controlled_context(self, session_id, *args, **kwargs):
        if session_id == s1 and not prep_entered.is_set():
            prep_entered.set()
            assert prep_fail_release.wait(10)
            raise sqlite3.OperationalError("force cleanup path")
        return orig_context(self, session_id, *args, **kwargs)

    async def runner(question: str, **kwargs):
        if question == "keep-other-alive":
            other_entered.set()
            await other_release.wait()
        return await _ok_stub_runner(question, **kwargs)

    monkeypatch.setattr(HistoryStore, "context", controlled_context)
    app, observed_lock = _create_app_with_b1_observed_lock(
        monkeypatch, history.path, agent_runner=runner, settings_path=settings_path
    )

    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        # Keep an unrelated session running to verify s1 fallback cleanup never touches other sessions.
        other_task = asyncio.create_task(
            client.post("/api/query", json={"question": "keep-other-alive", "session_id": s_other})
        )
        try:
            await asyncio.wait_for(other_entered.wait(), 5)

            req_task = asyncio.create_task(
                client.post(endpoint, json={"question": "cancel-on-release-lock", "session_id": s1})
            )
            assert await asyncio.to_thread(prep_entered.wait, 5)

            # Hold active_streams_lock before prepare_query fails so release_query_reservation blocks on the lock.
            await observed_lock.acquire_direct()
            try:
                prep_fail_release.set()
                await asyncio.wait_for(observed_lock.contended.wait(), 5)
                assert req_task in observed_lock.waiters

                # Deliver native Task.cancel() while release_query_reservation is waiting on active_streams_lock!
                req_task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(req_task, 5)
                assert req_task in observed_lock.cancelled_waiters
            finally:
                observed_lock.release_direct()

            # s1 reservation MUST be cleared (no permanent 409 or slot leak), and s_other MUST stay protected!
            assert (await client.delete(f"/api/conversations/{s_other}")).status_code == 409
            r_s1 = await client.post(endpoint, json={"question": "s1-recovered", "session_id": s1})
            assert r_s1.status_code == 200, r_s1.text
            assert (await client.delete(f"/api/conversations/{s1}")).status_code == 200
        finally:
            other_release.set()
            other_resp = await asyncio.wait_for(other_task, 5)
        assert other_resp.status_code == 200, other_resp.text


@pytest.mark.asyncio
async def test_p1_b1_11_concurrent_burst_barrier_preserves_limit_4_and_session_mutex(
    tmp_path: Path, monkeypatch
):
    """1D-B1 #11: Simultaneous burst via Barrier enforces <=4 global concurrency and <=1 per session without corruption."""
    history, sources, source, _, _ = _make_source_and_dataset(tmp_path)
    sessions = [sid for sid, _ in _seed_b1_sessions(history, source, 6)]
    settings_path = _write_local_model_settings(tmp_path)
    monkeypatch.setattr(web, "SourceStore", lambda path: sources)

    lock = threading.Lock()
    in_flight = 0
    max_in_flight = 0
    per_session_in_flight: dict[str, int] = {}
    max_per_session: dict[str, int] = {}
    four_entered = threading.Event()
    release_all = threading.Event()
    orig_context = HistoryStore.context

    def tracked_context(self, session_id, *args, **kwargs):
        nonlocal in_flight, max_in_flight
        if session_id in sessions:
            with lock:
                in_flight += 1
                max_in_flight = max(max_in_flight, in_flight)
                per_session_in_flight[session_id] = per_session_in_flight.get(session_id, 0) + 1
                max_per_session[session_id] = max(
                    max_per_session.get(session_id, 0), per_session_in_flight[session_id]
                )
                if in_flight == 4:
                    four_entered.set()
            try:
                assert release_all.wait(10)
                return orig_context(self, session_id, *args, **kwargs)
            finally:
                with lock:
                    in_flight -= 1
                    per_session_in_flight[session_id] -= 1
        return orig_context(self, session_id, *args, **kwargs)

    monkeypatch.setattr(HistoryStore, "context", tracked_context)
    app = create_app(history.path, agent_runner=_ok_stub_runner, settings_path=settings_path)

    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        # 8 concurrent requests: 6 distinct sessions + 2 extra duplicates on sessions[0]
        plan = [
            ("/api/query", sessions[0]),
            ("/api/query/stream", sessions[0]),
            ("/api/query", sessions[0]),
            ("/api/query/stream", sessions[1]),
            ("/api/query", sessions[2]),
            ("/api/query/stream", sessions[3]),
            ("/api/query", sessions[4]),
            ("/api/query/stream", sessions[5]),
        ]
        start_gate = asyncio.Barrier(len(plan))

        async def fire(path: str, sid: str, idx: int):
            await start_gate.wait()
            return await client.post(path, json={"question": f"burst-{idx}", "session_id": sid})

        tasks = [asyncio.create_task(fire(path, sid, idx)) for idx, (path, sid) in enumerate(plan)]
        try:
            assert await asyncio.to_thread(four_entered.wait, 5)
            # Deterministically wait until all 4 un-admitted requests finish rejecting BEFORE releasing the 4 admitted ones.
            deadline = time.monotonic() + 5.0
            done_before_release: set[asyncio.Task] = {t for t in tasks if t.done()}
            while len(done_before_release) < 4:
                remaining = deadline - time.monotonic()
                assert remaining > 0, (
                    f"Timed out waiting for 4 rejected requests before release; "
                    f"only {len(done_before_release)} finished"
                )
                pending_now = [t for t in tasks if not t.done()]
                newly_done, _ = await asyncio.wait(
                    pending_now,
                    timeout=remaining,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                done_before_release.update(newly_done)

            assert len(done_before_release) == 4, (
                f"Expected exactly 4 rejected requests completed before release, got {len(done_before_release)}"
            )
            rejected_codes_before_release = [t.result().status_code for t in done_before_release]
            assert all(code in (409, 429) for code in rejected_codes_before_release), rejected_codes_before_release
            assert sum(1 for t in tasks if not t.done()) == 4
        finally:
            release_all.set()

        responses = await asyncio.wait_for(asyncio.gather(*tasks), 10)
        codes = [r.status_code for r in responses]
        assert codes.count(200) == 4, codes
        assert all(c in (200, 409, 429) for c in codes), codes
        # Among the 3 requests for sessions[0], at most 1 may succeed.
        assert codes[:3].count(200) <= 1, codes[:3]
        assert max_in_flight == 4, max_in_flight
        assert all(v <= 1 for v in max_per_session.values()), max_per_session

        # Every session is cleanly freed afterwards.
        for sid in sessions:
            assert (await client.delete(f"/api/conversations/{sid}")).status_code == 200


def test_p1_b1_12_phase1da_saving_lifecycle_preserved_alongside_preparing_request(
    tmp_path: Path, monkeypatch
):
    """1D-B1 #12: Real Uvicorn shutdown with one SSE in final saving + one request in preparing preserves 1D-A guarantees."""
    history = HistoryStore(tmp_path / "history.db")
    history.initialize()
    sources = SourceStore(tmp_path / "sources")
    source = sources.import_file("metrics.csv", b"region,amount\nEast,10\nWest,20\n", "Metrics")
    source_id = source["id"]
    (s_save, _), (s_prep, _) = _seed_b1_sessions(history, source, 2)
    settings_path = _write_local_model_settings(tmp_path)

    save_entered = threading.Event()
    save_release = threading.Event()
    save_committed = threading.Event()
    prep_entered = threading.Event()
    prep_release = threading.Event()
    prep_exited = threading.Event()
    prep_agent_called = threading.Event()
    prep_cancel_seen = threading.Event()
    runner_cancel_seen = threading.Event()

    orig_append = HistoryStore.append
    orig_context = HistoryStore.context
    orig_unint = web._run_in_threadpool_uninterruptible

    def blocking_append(self, *args, **kwargs):
        answer = args[3] if len(args) > 3 else kwargs.get("answer")
        if answer == "1D-B1共存最终保存" and not save_entered.is_set():
            save_entered.set()
            assert save_release.wait(10)
            res = orig_append(self, *args, **kwargs)
            save_committed.set()
            return res
        return orig_append(self, *args, **kwargs)

    def blocking_context(self, session_id, *args, **kwargs):
        if session_id == s_prep and not prep_entered.is_set():
            prep_entered.set()
            try:
                assert prep_release.wait(10)
                return orig_context(self, session_id, *args, **kwargs)
            finally:
                prep_exited.set()
        return orig_context(self, session_id, *args, **kwargs)

    async def observe_cancel(func, *args, **kwargs):
        task = asyncio.current_task()
        if getattr(func, "__func__", func) is blocking_append and task is not None:
            orig_cancel = task.cancel

            def tracked_save_cancel(*c_args, **c_kwargs):
                runner_cancel_seen.set()
                return orig_cancel(*c_args, **c_kwargs)

            monkeypatch.setattr(task, "cancel", tracked_save_cancel)
        elif getattr(func, "__name__", "") == "prepare_query" and args and getattr(args[0], "session_id", None) == s_prep and task is not None:
            orig_cancel = task.cancel

            def tracked_prep_cancel(*c_args, **c_kwargs):
                prep_cancel_seen.set()
                return orig_cancel(*c_args, **c_kwargs)

            monkeypatch.setattr(task, "cancel", tracked_prep_cancel)
        return await orig_unint(func, *args, **kwargs)

    async def stub_agent(question: str, **kwargs):
        if question == "prep-side":
            prep_agent_called.set()
        return {
            "messages": [{"role": "assistant", "content": [SimpleNamespace(type="text", text="1D-B1共存最终保存")]}],
            "executed_sql": [QR1["sql"]],
            "query_results": [QR1],
        }

    monkeypatch.setattr(web, "SourceStore", lambda path: sources)
    monkeypatch.setattr(HistoryStore, "append", blocking_append)
    monkeypatch.setattr(HistoryStore, "context", blocking_context)
    monkeypatch.setattr(web, "_run_in_threadpool_uninterruptible", observe_cancel)
    monkeypatch.setattr(web, "SHUTDOWN_STREAM_TIMEOUT_SECONDS", 0.05)

    app = create_app(history.path, agent_runner=stub_agent, settings_path=settings_path)
    sock, port = _bind_ephemeral_socket()
    config = uvicorn.Config(
        app,
        host=_LOOPBACK_HOST,
        port=port,
        log_level="warning",
        lifespan="on",
        timeout_graceful_shutdown=0.05,
    )
    server = uvicorn.Server(config)
    server.install_signal_handlers = lambda: None
    server_exc: list[BaseException] = []

    def serve():
        try:
            server.run(sockets=[sock])
        except BaseException as exc:
            server_exc.append(exc)

    srv_thread = threading.Thread(target=serve, name="test-uvicorn-1db1-coexist")
    srv_thread.start()
    prep_client_thread = None
    run_id = None
    try:
        _wait_uvicorn_started(server)
        base_url = f"http://{_LOOPBACK_HOST}:{port}"

        def send_preparing_req():
            try:
                with httpx.Client(base_url=base_url, timeout=15.0) as c:
                    c.post("/api/query", json={"question": "prep-side", "session_id": s_prep})
            except Exception:
                pass

        with httpx.Client(base_url=base_url, timeout=15.0) as client:
            with client.stream(
                "POST",
                "/api/query/stream",
                json={"question": "save-side", "session_id": s_save},
            ) as resp:
                assert resp.status_code == 200
                for line in resp.iter_lines():
                    if line.startswith("data: "):
                        ev = json.loads(line[6:])
                        if ev["type"] == "started":
                            run_id = ev["run_id"]
                            # Keep the SSE TCP stream open until work() reaches final saving;
                            # breaking out of iter_lines() immediately closes the httpx stream.
                            assert save_entered.wait(5)
                            assert sources.active_uses(source_id) == {"analysis": 1}
                            break
                assert run_id is not None

            # Start a second request stuck in preparing on s_prep.
            prep_client_thread = threading.Thread(target=send_preparing_req, name="test-prep-client")
            prep_client_thread.start()
            assert prep_entered.wait(5)

        # Trigger Uvicorn shutdown while s_save is in final saving AND s_prep is in preparing!
        server.should_exit = True
        assert prep_cancel_seen.wait(5)
        assert runner_cancel_seen.wait(5)
        srv_thread.join(timeout=0.2)

        # 1D-A & 1D-B1 guarantees MUST hold for both in-flight OS threads until released!
        assert not prep_exited.is_set()
        assert not save_committed.is_set()
        assert srv_thread.is_alive()
        assert sources.active_uses(source_id) == {"analysis": 1}
        assert app.state.shutdown_status == {"clean": False, "jobs_stopped": True, "pending_streams": 2}

        prep_release.set()
        save_release.set()
        assert prep_exited.wait(5)
        assert save_committed.wait(5)
        srv_thread.join(timeout=5.0)
        assert not srv_thread.is_alive()
    finally:
        prep_release.set()
        save_release.set()
        server.should_exit = True
        if prep_client_thread is not None and prep_client_thread.is_alive():
            prep_client_thread.join(timeout=5.0)
        if srv_thread.is_alive():
            srv_thread.join(timeout=5.0)
        sock.close()

    assert server_exc == []
    assert not prep_agent_called.is_set()
    assert sources.active_uses(source_id) == {}

    turns = [t for t in history.recent() if t["session_id"] == s_save]
    assert any(t["answer"] == "1D-B1共存最终保存" for t in turns)
    final_turn = next(t for t in turns if t["answer"] == "1D-B1共存最终保存")
    cached = app.state.completed_stream_results.get(run_id)
    assert cached is not None
    assert cached["outcome"] == {
        "status": "completed",
        "session_id": s_save,
        "turn_id": final_turn["id"],
    }


def test_p1_b1_13_promoted_buffered_query_survives_real_uvicorn_shutdown(
    tmp_path: Path, monkeypatch
):
    """1D-B1 #13 (Test A): Promoted POST /api/query in final SQLite save survives real Uvicorn shutdown without abandoning thread or lease."""
    history = HistoryStore(tmp_path / "history.db")
    history.initialize()
    sources = SourceStore(tmp_path / "sources")
    source = sources.import_file("metrics.csv", b"region,amount\nEast,10\nWest,20\n", "Metrics")
    source_id = source["id"]
    (s1, _) = _seed_b1_sessions(history, source, 1)[0]
    settings_path = _write_local_model_settings(tmp_path)

    prep_exited = threading.Event()
    agent_entered = threading.Event()
    save_entered = threading.Event()
    save_release = threading.Event()
    save_committed = threading.Event()
    runner_cancel_seen = threading.Event()

    orig_context = HistoryStore.context
    orig_append = HistoryStore.append
    orig_unint = web._run_in_threadpool_uninterruptible

    def tracked_context(self, session_id, *args, **kwargs):
        res = orig_context(self, session_id, *args, **kwargs)
        if session_id == s1:
            prep_exited.set()
        return res

    def blocking_append(self, *args, **kwargs):
        answer = args[3] if len(args) > 3 else kwargs.get("answer")
        if answer == "晋升普通查询最终保存" and not save_entered.is_set():
            save_entered.set()
            assert save_release.wait(10), "save_release timed out"
            res = orig_append(self, *args, **kwargs)
            save_committed.set()
            return res
        return orig_append(self, *args, **kwargs)

    async def observe_cancel(func, *args, **kwargs):
        task = asyncio.current_task()
        if getattr(func, "__func__", func) is blocking_append and task is not None:
            orig_cancel = task.cancel

            def tracked_cancel(*c_args, **c_kwargs):
                runner_cancel_seen.set()
                return orig_cancel(*c_args, **c_kwargs)

            monkeypatch.setattr(task, "cancel", tracked_cancel)
        return await orig_unint(func, *args, **kwargs)

    async def stub_agent(question: str, **kwargs):
        agent_entered.set()
        return {
            "messages": [{"role": "assistant", "content": [SimpleNamespace(type="text", text="晋升普通查询最终保存")]}],
            "executed_sql": [QR1["sql"]],
            "query_results": [QR1],
        }

    monkeypatch.setattr(web, "SourceStore", lambda path: sources)
    monkeypatch.setattr(HistoryStore, "context", tracked_context)
    monkeypatch.setattr(HistoryStore, "append", blocking_append)
    monkeypatch.setattr(web, "_run_in_threadpool_uninterruptible", observe_cancel)
    monkeypatch.setattr(web, "SHUTDOWN_STREAM_TIMEOUT_SECONDS", 0.05)

    app = create_app(history.path, agent_runner=stub_agent, settings_path=settings_path)
    sock, port = _bind_ephemeral_socket()
    config = uvicorn.Config(
        app,
        host=_LOOPBACK_HOST,
        port=port,
        log_level="warning",
        lifespan="on",
        timeout_graceful_shutdown=0.05,
    )
    server = uvicorn.Server(config)
    server.install_signal_handlers = lambda: None
    server_exc: list[BaseException] = []

    def serve():
        try:
            server.run(sockets=[sock])
        except BaseException as exc:
            server_exc.append(exc)

    srv_thread = threading.Thread(target=serve, name="test-uvicorn-promoted-buffered")
    srv_thread.start()
    client_thread = None
    try:
        _wait_uvicorn_started(server)
        base_url = f"http://{_LOOPBACK_HOST}:{port}"

        def send_buffered_query():
            try:
                with httpx.Client(base_url=base_url, timeout=15.0) as c:
                    c.post("/api/query", json={"question": "promoted-buffered-save", "session_id": s1})
            except Exception:
                pass

        client_thread = threading.Thread(target=send_buffered_query, name="test-promoted-buffered-client")
        client_thread.start()

        # Deterministically confirm preparation completed, query promoted, and final SQLite append is blocked.
        assert save_entered.wait(5), "blocking_append was never entered"
        assert prep_exited.is_set()
        assert agent_entered.is_set()
        assert sources.active_uses(source_id) == {"analysis": 1}

        # Trigger real Uvicorn shutdown and wait for cancellation to reach the saving task.
        server.should_exit = True
        assert runner_cancel_seen.wait(5), "Uvicorn shutdown did not cancel the in-flight buffered query task"
        srv_thread.join(timeout=0.2)

        # While SQLite write thread is still blocked, server thread and source lease MUST remain alive.
        assert not save_committed.is_set()
        assert srv_thread.is_alive(), "Uvicorn exited while promoted buffered query SQLite write was still blocked"
        assert sources.active_uses(source_id) == {"analysis": 1}

        # Release SQLite write and confirm full persistence, lease release, and clean server exit.
        save_release.set()
        assert save_committed.wait(5)
        srv_thread.join(timeout=5.0)
        assert not srv_thread.is_alive()
    finally:
        save_release.set()
        server.should_exit = True
        if client_thread is not None and client_thread.is_alive():
            client_thread.join(timeout=5.0)
        if srv_thread.is_alive():
            srv_thread.join(timeout=5.0)
        sock.close()

    assert server_exc == []
    assert sources.active_uses(source_id) == {}
    turns = [t for t in history.recent() if t["session_id"] == s1]
    assert any(t["answer"] == "晋升普通查询最终保存" and t["sql"] == [QR1["sql"]] for t in turns), turns


def test_p1_b1_14_sse_registered_before_work_start_cleans_up_on_real_uvicorn_shutdown(
    tmp_path: Path, monkeypatch
):
    """1D-B1 #14 (Test B): Real Uvicorn shutdown after SSE active_streams registration but before work() starts cleans up registration and lease."""
    history = HistoryStore(tmp_path / "history.db")
    history.initialize()
    sources = SourceStore(tmp_path / "sources")
    source = sources.import_file("metrics.csv", b"region,amount\nEast,10\nWest,20\n", "Metrics")
    source_id = source["id"]
    (s1, _) = _seed_b1_sessions(history, source, 1)[0]
    settings_path = _write_local_model_settings(tmp_path)

    entered_before_work = threading.Event()
    call_cancelled = threading.Event()
    agent_called = threading.Event()
    captured: dict[str, object] = {}
    pause_state: dict[str, object] = {}

    orig_streaming_call = web.StreamingResponse.__call__

    async def wrapped_streaming_call(self, scope, receive, send):
        if scope.get("path") == "/api/query/stream" and "run_id" not in captured:
            call_nonlocals = inspect.getclosurevars(type(self).__call__).nonlocals
            release_nonlocals = inspect.getclosurevars(call_nonlocals["release_unstarted"]).nonlocals
            captured["active_streams"] = release_nonlocals["active_streams"]
            captured["run_id"] = release_nonlocals["run_id"]
            captured["job"] = call_nonlocals["job"]
            loop = asyncio.get_running_loop()
            pause_fut = loop.create_future()
            pause_state["loop"] = loop
            pause_state["fut"] = pause_fut
            entered_before_work.set()
            try:
                await pause_fut
            except asyncio.CancelledError:
                call_cancelled.set()
                raise
        return await orig_streaming_call(self, scope, receive, send)

    async def unused_agent(question: str, **kwargs):
        agent_called.set()
        return await _ok_stub_runner(question, **kwargs)

    monkeypatch.setattr(web, "SourceStore", lambda path: sources)
    monkeypatch.setattr(web, "SHUTDOWN_STREAM_TIMEOUT_SECONDS", 0.05)

    app = create_app(history.path, agent_runner=unused_agent, settings_path=settings_path)
    sock, port = _bind_ephemeral_socket()
    config = uvicorn.Config(
        app,
        host=_LOOPBACK_HOST,
        port=port,
        log_level="warning",
        lifespan="on",
        timeout_graceful_shutdown=0.05,
    )
    server = uvicorn.Server(config)
    server.install_signal_handlers = lambda: None
    server_exc: list[BaseException] = []

    def serve():
        try:
            server.run(sockets=[sock])
        except BaseException as exc:
            server_exc.append(exc)

    web.StreamingResponse.__call__ = wrapped_streaming_call
    srv_thread = threading.Thread(target=serve, name="test-uvicorn-sse-before-work")
    client_thread = None
    try:
        srv_thread.start()
        _wait_uvicorn_started(server)
        base_url = f"http://{_LOOPBACK_HOST}:{port}"

        def send_sse_request():
            try:
                with httpx.Client(base_url=base_url, timeout=15.0) as c:
                    c.post("/api/query/stream", json={"question": "sse-before-work-shutdown", "session_id": s1})
            except Exception:
                pass

        client_thread = threading.Thread(target=send_sse_request, name="test-sse-before-work-client")
        client_thread.start()

        assert entered_before_work.wait(5), "StreamingResponse.__call__ intercept was not reached"
        run_id = captured["run_id"]
        active_streams = captured["active_streams"]
        job = captured["job"]
        assert run_id in active_streams
        assert job["task"] is None
        assert not agent_called.is_set()

        # Confirm externally that the registered stream actively guards the session.
        with httpx.Client(base_url=base_url, timeout=5.0) as probe_client:
            assert probe_client.delete(f"/api/conversations/{s1}").status_code == 409

        # Trigger real Uvicorn shutdown while SSE is registered in active_streams with job['task'] is None.
        server.should_exit = True
        assert call_cancelled.wait(5), "Uvicorn shutdown did not cancel the unstarted SSE request"
        srv_thread.join(timeout=5.0)
        assert not srv_thread.is_alive()
    finally:
        web.StreamingResponse.__call__ = orig_streaming_call
        server.should_exit = True
        fut = pause_state.get("fut")
        loop = pause_state.get("loop")
        if fut is not None and loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(fut.cancel)
        if client_thread is not None and client_thread.is_alive():
            client_thread.join(timeout=5.0)
        if srv_thread.is_alive():
            srv_thread.join(timeout=5.0)
        sock.close()

    assert server_exc == []
    assert captured["run_id"] not in captured["active_streams"]
    assert captured["active_streams"] == {}
    assert captured["job"]["task"] is None
    assert captured["job"]["done"] is True
    assert not agent_called.is_set()
    assert sources.active_uses(source_id) == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["/api/query", "/api/query/stream"])
async def test_p1_b1_15_anyio_cancel_scope_cancel_during_release_lock_wait_clears_reservation(
    tmp_path: Path, monkeypatch, endpoint: str
):
    """1D-B1 #15 (Test C): AnyIO CancelScope.cancel() during contended release_query_reservation() is shielded until lock cleanup finishes, then exits cleanly."""
    history, sources, source, _, _ = _make_source_and_dataset(tmp_path)
    s1, s_other = [sid for sid, _ in _seed_b1_sessions(history, source, 2)]
    settings_path = _write_local_model_settings(tmp_path)
    monkeypatch.setattr(web, "SourceStore", lambda path: sources)

    prep_entered = threading.Event()
    prep_fail_release = threading.Event()
    other_entered = asyncio.Event()
    other_release = asyncio.Event()
    orig_context = HistoryStore.context

    def controlled_context(self, session_id, *args, **kwargs):
        if session_id == s1 and not prep_entered.is_set():
            prep_entered.set()
            assert prep_fail_release.wait(10), "prep_fail_release timed out"
            raise sqlite3.OperationalError("force cleanup path for anyio scope test")
        return orig_context(self, session_id, *args, **kwargs)

    async def runner(question: str, **kwargs):
        if question == "keep-other-alive-anyio":
            other_entered.set()
            await other_release.wait()
        return await _ok_stub_runner(question, **kwargs)

    monkeypatch.setattr(HistoryStore, "context", controlled_context)
    app, observed_lock = _create_app_with_b1_observed_lock(
        monkeypatch, history.path, agent_runner=runner, settings_path=settings_path
    )

    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        other_task = asyncio.create_task(
            client.post("/api/query", json={"question": "keep-other-alive-anyio", "session_id": s_other})
        )
        try:
            await asyncio.wait_for(other_entered.wait(), 5)

            scope_ready = asyncio.Event()
            scope_holder: list[anyio.CancelScope] = []
            scope_result = {"cancel_called": False, "cancelled_caught": False}

            async def run_inside_anyio_scope():
                with anyio.CancelScope() as scope:
                    scope_holder.append(scope)
                    scope_ready.set()
                    await client.post(
                        endpoint,
                        json={"question": "anyio-scope-cancel-on-release", "session_id": s1},
                    )
                    # Deliver any deferred AnyIO cancellation once release_query_reservation()'s
                    # shielded CancelScope has exited and the ASGI error response returned.
                    await anyio.lowlevel.checkpoint()
                scope_result["cancel_called"] = scope.cancel_called
                scope_result["cancelled_caught"] = scope.cancelled_caught

            req_task = asyncio.create_task(run_inside_anyio_scope())
            await asyncio.wait_for(scope_ready.wait(), 5)
            assert await asyncio.to_thread(prep_entered.wait, 5)

            # Hold active_streams_lock directly so release_query_reservation() blocks waiting for the lock.
            await observed_lock.acquire_direct()
            lock_held = True
            try:
                prep_fail_release.set()
                await asyncio.wait_for(observed_lock.contended.wait(), 5)
                assert req_task in observed_lock.waiters
                assert "release_query_reservation" in observed_lock.waiter_stacks[req_task]

                # Cancel via AnyIO CancelScope (distinct from native asyncio.Task.cancel()).
                scope_holder[0].cancel()
                for _ in range(5):
                    await asyncio.sleep(0)

                # Because release_query_reservation() uses CancelScope(shield=True), AnyIO cancellation
                # MUST NOT abort the lock wait prematurely before lock release.
                assert not req_task.done()
                assert req_task in observed_lock.waiters
                assert observed_lock.cancelled_waiters == []

                # Release the lock so release_query_reservation() completes shielded cleanup, then exits via CancelScope.
                observed_lock.release_direct()
                lock_held = False

                await asyncio.wait_for(req_task, 5)
            finally:
                if lock_held:
                    observed_lock.release_direct()

            assert scope_result["cancelled_caught"] is True
            assert req_task in observed_lock.acquired_after_wait
            assert observed_lock.cancelled_waiters == []
            assert observed_lock.waiters == []
            assert observed_lock.locked() is False

            # Other active session remains protected while s1 reservation is cleanly released.
            assert not other_task.done()
            assert (await client.delete(f"/api/conversations/{s_other}")).status_code == 409
            r_s1 = await client.post(endpoint, json={"question": "s1-after-anyio-cancel", "session_id": s1})
            assert r_s1.status_code == 200, r_s1.text
            assert (await client.delete(f"/api/conversations/{s1}")).status_code == 200
        finally:
            other_release.set()
            other_resp = await asyncio.wait_for(other_task, 5)
        assert other_resp.status_code == 200, other_resp.text
