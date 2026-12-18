"""Phase 1C-B deterministic tests for P0-1 (SSE background task cleanup ownership & cancellation isolation)."""
from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
import threading
import types
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from datalens import web
from datalens.execution import GenerationStopped
from datalens.history import HistoryStore
from datalens.sources import SourceStore
from datalens.web import create_app


def _make_sse_scope(spec_version: str = "2.3") -> dict:
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": spec_version},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/api/query/stream",
        "query_string": b"",
        "headers": [
            (b"host", b"localhost"),
            (b"content-type", b"application/json"),
        ],
    }


def _seed_sessions(history: HistoryStore, source: dict, count: int) -> list[str]:
    history.initialize()
    return [
        history.append(
            None,
            None,
            f"seed-{i}",
            f"seed-answer-{i}",
            [],
            [],
            source_id=source["id"],
            source_name=source["name"],
        )["session_id"]
        for i in range(1, count + 1)
    ]


@pytest.mark.asyncio
async def test_p0_1_disconnect_during_threadpool_work_must_not_release_lease_or_slot_before_worker_exits(
    tmp_path: Path,
):
    """P0-1: ASGI 2.3 disconnect while work() is inside run_in_threadpool must keep active_streams and source lease
    held until the OS worker thread actually exits, without disrupting unrelated sessions.
    """
    history = HistoryStore(tmp_path / "history.db")
    source = SourceStore(tmp_path / "sources").import_file("metrics.csv", b"value\n1\n", "Src")
    s1, s2 = _seed_sessions(history, source, 2)
    deps_url = f"/api/sources/{source['id']}/dependencies"

    worker_entered = threading.Event()
    worker_release = threading.Event()
    worker_exited = threading.Event()

    def blocking_thread_work():
        worker_entered.set()
        assert worker_release.wait(10), "worker_release timed out"
        worker_exited.set()
        return "thread-done"

    async def stub_runner(question: str, **kwargs):
        if question == "threadpool_target":
            await web._run_in_threadpool_uninterruptible(blocking_thread_work)
            return {"messages": [{"role": "assistant", "content": [SimpleNamespace(type="text", text="done")]}]}
        return {"messages": [{"role": "assistant", "content": [SimpleNamespace(type="text", text=f"ok:{question}")]}]}

    app = create_app(history.path, agent_runner=stub_runner)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        req_body = json.dumps({"question": "threadpool_target", "session_id": s1}).encode()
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

        stream_task = asyncio.create_task(app(_make_sse_scope("2.3"), receive, send))
        try:
            run_id = await asyncio.wait_for(started_q.get(), 5)
            assert await asyncio.to_thread(worker_entered.wait, 5)

            # Baseline before disconnect: task registered & source leased.
            assert (await client.get(f"/api/query/stream/{run_id}/result")).json() == {"status": "running"}
            assert (await client.get(deps_url)).json()["active"] == {"analysis": 1}

            # Trigger client disconnect while worker thread is still running.
            disconnect.set()
            # Yield to let Starlette process http.disconnect and events() finally run.
            await asyncio.sleep(0)
            await asyncio.sleep(0)

            assert not worker_exited.is_set(), "worker thread should still be running"

            # Unrelated session s2 must remain unaffected.
            s2_resp = await client.post("/api/query", json={"question": "unrelated_s2", "session_id": s2})
            assert s2_resp.status_code == 200, s2_resp.text

            # Critical P0-1 invariants while OS worker thread is STILL running:
            # 1) Source lease must NOT drop to 0 prematurely.
            assert (await client.get(deps_url)).json()["active"] == {"analysis": 1}
            # 2) Task registration must remain running.
            assert (await client.get(f"/api/query/stream/{run_id}/result")).json() == {"status": "running"}
            # 3) Same-session query and session deletion must remain blocked (409).
            assert (
                await client.post("/api/query", json={"question": "race_s1", "session_id": s1})
            ).status_code == 409
            assert (await client.delete(f"/api/conversations/{s1}")).status_code == 409
        finally:
            worker_release.set()
            assert await asyncio.to_thread(worker_exited.wait, 5)
            await asyncio.wait_for(stream_task, 5)

        # Wait deterministically for background work() cleanup after worker exit.
        for _ in range(100):
            if (await client.get(deps_url)).json()["active_total"] == 0:
                break
            await asyncio.sleep(0)

        assert (await client.get(deps_url)).json()["active"] == {}
        assert (await client.get(f"/api/query/stream/{run_id}/result")).json() == {"status": "cancelled"}
        assert len(history.detail(s1)["turns"]) == 1  # No partial/dirty turn saved.
        assert (await client.post("/api/query", json={"question": "recover_s1", "session_id": s1})).status_code == 200
        assert (await client.delete(f"/api/conversations/{s1}")).status_code == 200


@pytest.mark.asyncio
async def test_p0_1_disconnect_must_not_bombard_background_task_cleanup_with_repeated_cancels(
    tmp_path: Path,
):
    """P0-1: ASGI 2.3 disconnect must not inject Starlette CancelScope cancellation storms into work()'s cleanup,
    and must keep active_streams and source lease held until cleanup finishes.
    """
    history = HistoryStore(tmp_path / "history.db")
    source = SourceStore(tmp_path / "sources").import_file("metrics.csv", b"value\n1\n", "Src")
    s1, s2 = _seed_sessions(history, source, 2)
    deps_url = f"/api/sources/{source['id']}/dependencies"

    agent_entered = asyncio.Event()
    cleanup_entered = asyncio.Event()
    cleanup_release = asyncio.Event()
    cleanup_completed = asyncio.Event()
    cleanup_interrupted = {"count": 0}
    cancel_signal_seen = {"count": 0}

    async def stub_runner(question: str, **kwargs):
        if question != "async_cleanup_target":
            return {"messages": [{"role": "assistant", "content": [SimpleNamespace(type="text", text="ok")]}]}
        cancelled = kwargs["cancelled"]
        agent_entered.set()
        try:
            # Wait cooperatively until either cancelled() is set or CancelledError is delivered.
            while not cancelled():
                await asyncio.sleep(0)
            cancel_signal_seen["count"] += 1
        except asyncio.CancelledError:
            cancel_signal_seen["count"] += 1
        finally:
            # Deterministic single-step async teardown (e.g. closing MCP client / flushing state).
            cleanup_entered.set()
            try:
                await cleanup_release.wait()
                cleanup_completed.set()
            except asyncio.CancelledError:
                cleanup_interrupted["count"] += 1
                raise
        raise AssertionError("unreachable after cooperative stop")

    app = create_app(history.path, agent_runner=stub_runner)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        req_body = json.dumps({"question": "async_cleanup_target", "session_id": s1}).encode()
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

        stream_task = asyncio.create_task(app(_make_sse_scope("2.3"), receive, send))
        try:
            run_id = await asyncio.wait_for(started_q.get(), 5)
            await asyncio.wait_for(agent_entered.wait(), 5)

            disconnect.set()
            await asyncio.wait_for(cleanup_entered.wait(), 5)
            # Yield several event-loop turns to allow any Starlette CancelScope loop.call_soon storms to hit.
            for _ in range(5):
                await asyncio.sleep(0)

            # Critical P0-1 invariants:
            # 1) Async cleanup must NOT have been killed by repeated CancelScope cancellation bombardment.
            assert cleanup_interrupted["count"] == 0, (
                f"Background task cleanup was interrupted {cleanup_interrupted['count']} time(s) by CancelScope storm"
            )
            assert not cleanup_completed.is_set()
            # 2) While cleanup is running, registration & lease remain held and s1 stays protected.
            assert (await client.get(deps_url)).json()["active"] == {"analysis": 1}
            assert (await client.get(f"/api/query/stream/{run_id}/result")).json() == {"status": "running"}
            assert (
                await client.post("/api/query", json={"question": "race_s1", "session_id": s1})
            ).status_code == 409
            assert (await client.delete(f"/api/conversations/{s1}")).status_code == 409
            # 3) Unrelated session s2 works normally.
            assert (await client.post("/api/query", json={"question": "ok_s2", "session_id": s2})).status_code == 200
        finally:
            cleanup_release.set()
            await asyncio.wait_for(stream_task, 5)

        await asyncio.wait_for(cleanup_completed.wait(), 5)
        for _ in range(100):
            if (await client.get(deps_url)).json()["active_total"] == 0:
                break
            await asyncio.sleep(0)
        assert (await client.get(deps_url)).json()["active"] == {}
        assert (await client.post("/api/query", json={"question": "recover_s1", "session_id": s1})).status_code == 200


@pytest.mark.asyncio
async def test_p0_1_baseline_normal_cancel_exception_and_saving_disconnect(tmp_path: Path, monkeypatch):
    """Baseline lifecycle paths: normal completion, active /cancel, agent exception, and saving-phase disconnect."""
    history = HistoryStore(tmp_path / "history.db")
    source = SourceStore(tmp_path / "sources").import_file("metrics.csv", b"value\n1\n", "Src")
    s1, s2, s3, s4 = _seed_sessions(history, source, 4)
    deps_url = f"/api/sources/{source['id']}/dependencies"

    cancel_entered = asyncio.Event()
    saving_entered = asyncio.Event()
    loop = asyncio.get_running_loop()
    orig_append = HistoryStore.append

    def observe_append(self, session_id, revision, question, *args, **kwargs):
        if question == "save_disconnect_s4":
            loop.call_soon_threadsafe(saving_entered.set)
        return orig_append(self, session_id, revision, question, *args, **kwargs)

    monkeypatch.setattr(HistoryStore, "append", observe_append)

    async def stub_runner(question: str, **kwargs):
        if question == "cancel_s2":
            cancel_entered.set()
            await asyncio.Future()
        if question == "error_s3":
            raise RuntimeError("synthetic-agent-failure")
        return {"messages": [{"role": "assistant", "content": [SimpleNamespace(type="text", text=f"ans:{question}")]}]}

    app = create_app(history.path, agent_runner=stub_runner)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        # 1. Normal completion
        r1 = await client.post("/api/query/stream", json={"question": "normal_s1", "session_id": s1})
        assert r1.status_code == 200
        ev1 = [json.loads(l[5:]) for l in r1.text.splitlines() if l.startswith("data:")]
        assert ev1[-1]["type"] == "finished"
        assert (await client.get(deps_url)).json()["active"] == {}
        assert len(history.detail(s1)["turns"]) == 2
        assert (await client.get(f"/api/query/stream/{ev1[0]['run_id']}/result")).json()["status"] == "completed"

        # 2. Active /cancel
        started_q = asyncio.Queue()
        cancel_evs = []
        cancel_body = json.dumps({"question": "cancel_s2", "session_id": s2}).encode()

        async def recv_cancel():
            nonlocal cancel_body
            if cancel_body is not None:
                b, cancel_body = cancel_body, None
                return {"type": "http.request", "body": b}
            await asyncio.Future()

        async def send_cancel(msg):
            body = msg.get("body", b"")
            if body.startswith(b"data: "):
                ev = json.loads(body[6:])
                cancel_evs.append(ev)
                if ev["type"] == "started":
                    started_q.put_nowait(ev["run_id"])

        t_cancel = asyncio.create_task(app(_make_sse_scope("2.3"), recv_cancel, send_cancel))
        rid_cancel = await asyncio.wait_for(started_q.get(), 5)
        await asyncio.wait_for(cancel_entered.wait(), 5)
        assert (await client.post(f"/api/query/stream/{rid_cancel}/cancel", json={})).json() == {"stopped": True}
        await asyncio.wait_for(t_cancel, 5)
        assert cancel_evs[-1]["type"] == "cancelled"
        assert (await client.get(deps_url)).json()["active"] == {}
        assert len(history.detail(s2)["turns"]) == 1
        assert (await client.post("/api/query", json={"question": "after_cancel_s2", "session_id": s2})).status_code == 200

        # 3. Agent exception
        r3 = await client.post("/api/query/stream", json={"question": "error_s3", "session_id": s3})
        assert r3.status_code == 200
        ev3 = [json.loads(l[5:]) for l in r3.text.splitlines() if l.startswith("data:")]
        assert [e["type"] for e in ev3] == ["started", "error"]
        assert (await client.get(deps_url)).json()["active"] == {}
        assert len(history.detail(s3)["turns"]) == 1
        assert (await client.post("/api/query", json={"question": "after_err_s3", "session_id": s3})).status_code == 200

        # 4. Saving-phase disconnect
        save_started_q = asyncio.Queue()
        save_disc = asyncio.Event()
        save_body = json.dumps({"question": "save_disconnect_s4", "session_id": s4}).encode()

        async def recv_save():
            nonlocal save_body
            if save_body is not None:
                b, save_body = save_body, None
                return {"type": "http.request", "body": b}
            await save_disc.wait()
            return {"type": "http.disconnect"}

        async def send_save(msg):
            body = msg.get("body", b"")
            if body.startswith(b"data: "):
                ev = json.loads(body[6:])
                if ev["type"] == "started":
                    save_started_q.put_nowait(ev["run_id"])

        with closing(sqlite3.connect(history.path)) as blocker:
            blocker.execute("BEGIN IMMEDIATE")
            t_save = asyncio.create_task(app(_make_sse_scope("2.3"), recv_save, send_save))
            try:
                rid_save = await asyncio.wait_for(save_started_q.get(), 5)
                await asyncio.wait_for(saving_entered.wait(), 5)
                save_disc.set()
                await asyncio.wait_for(t_save, 5)
                assert (await client.get(f"/api/query/stream/{rid_save}/result")).json() == {"status": "running"}
                assert (await client.get(deps_url)).json()["active"] == {"analysis": 1}
                assert (await client.post("/api/query", json={"question": "conflict", "session_id": s4})).status_code == 409
                assert (await client.delete(f"/api/conversations/{s4}")).status_code == 409
            finally:
                blocker.rollback()

        for _ in range(200):
            if (await client.get(deps_url)).json()["active_total"] == 0:
                break
            await asyncio.sleep(0.01)
        assert (await client.get(deps_url)).json()["active"] == {}
        assert (await client.get(f"/api/query/stream/{rid_save}/result")).json()["status"] == "completed"
        assert len(history.detail(s4)["turns"]) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("profile_fails", [False, True])
async def test_p0_1_disconnect_during_semantic_profile_read_aborts_before_agent_and_sql(
    tmp_path: Path, monkeypatch, profile_fails: bool
):
    """Client disconnect during uninterruptible read_semantic_profile() must stop before starting Agent or SQL."""
    history = HistoryStore(tmp_path / "history.db")
    sources = SourceStore(tmp_path / "sources")
    source = sources.import_file("metrics.csv", b"value\n1\n", "Src")
    s1, s2 = _seed_sessions(history, source, 2)
    deps_url = f"/api/sources/{source['id']}/dependencies"

    profile_entered = threading.Event()
    profile_release = threading.Event()
    profile_exited = threading.Event()
    block_next_profile = {"active": True}
    orig_profile = SourceStore.profile

    def controlled_profile(self, source_id, *args, **kwargs):
        if source_id == source["id"] and block_next_profile["active"]:
            block_next_profile["active"] = False
            profile_entered.set()
            assert profile_release.wait(10), "profile_release timed out"
            try:
                if profile_fails:
                    raise RuntimeError("synthetic profile read error")
                return orig_profile(self, source_id, *args, **kwargs)
            finally:
                profile_exited.set()
        return orig_profile(self, source_id, *args, **kwargs)

    monkeypatch.setattr(SourceStore, "profile", controlled_profile)

    agent_calls: list[str] = []
    sql_calls: list[str] = []

    async def stub_runner(question: str, **kwargs):
        agent_calls.append(question)
        if question == "profile_disconnect_target":
            sql_calls.append("SELECT 1")
        return {"messages": [{"role": "assistant", "content": [SimpleNamespace(type="text", text=f"ans:{question}")]}]}

    app = create_app(history.path, agent_runner=stub_runner)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        req_body = json.dumps({"question": "profile_disconnect_target", "session_id": s1}).encode()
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

        stream_task = asyncio.create_task(app(_make_sse_scope("2.3"), receive, send))
        try:
            run_id = await asyncio.wait_for(started_q.get(), 5)
            assert await asyncio.to_thread(profile_entered.wait, 5)

            assert (await client.get(deps_url)).json()["active"] == {"analysis": 1}
            assert (await client.get(f"/api/query/stream/{run_id}/result")).json() == {"status": "running"}

            # Trigger SSE disconnect while semantic profile read is still blocked in worker thread.
            disconnect.set()
            await asyncio.wait_for(stream_task, 5)

            assert not profile_exited.is_set()
            assert (await client.get(deps_url)).json()["active"] == {"analysis": 1}
            assert (await client.get(f"/api/query/stream/{run_id}/result")).json() == {"status": "running"}
            assert (await client.post("/api/query", json={"question": "conflict_s1", "session_id": s1})).status_code == 409
            assert (await client.delete(f"/api/conversations/{s1}")).status_code == 409

            # Unrelated session s2 works normally while s1's profile read is still finishing.
            s2_resp = await client.post("/api/query", json={"question": "unrelated_s2", "session_id": s2})
            assert s2_resp.status_code == 200, s2_resp.text
        finally:
            profile_release.set()
            assert await asyncio.to_thread(profile_exited.wait, 5)
            if not stream_task.done():
                await asyncio.wait_for(stream_task, 5)

        for _ in range(100):
            if (await client.get(deps_url)).json()["active_total"] == 0:
                break
            await asyncio.sleep(0)

        # Cancelled task MUST NOT call Agent or execute SQL after profile reading finishes.
        assert "profile_disconnect_target" not in agent_calls
        assert sql_calls == []
        assert (await client.get(deps_url)).json()["active"] == {}
        assert (await client.get(f"/api/query/stream/{run_id}/result")).json() == {"status": "cancelled"}
        assert len(history.detail(s1)["turns"]) == 1

        # Normal profile reading and normal SSE analysis on s1 afterwards succeed cleanly.
        normal_resp = await client.post(
            "/api/query/stream", json={"question": "normal_after_profile_cancel", "session_id": s1}
        )
        assert normal_resp.status_code == 200, normal_resp.text
        events = [json.loads(l[5:]) for l in normal_resp.text.splitlines() if l.startswith("data:")]
        assert events[-1]["type"] == "finished"
        assert "normal_after_profile_cancel" in agent_calls
        assert (await client.get(deps_url)).json()["active"] == {}
        assert len(history.detail(s1)["turns"]) == 2
        assert (await client.delete(f"/api/conversations/{s1}")).status_code == 200


@pytest.mark.asyncio
async def test_p0_1_disconnect_during_lazy_semantic_tracker_load_aborts_before_sql(
    tmp_path: Path, monkeypatch
):
    """Production path (agent_runner=None): client disconnect during load_semantic_tracker() raises GenerationStopped
    after profile read completes and prevents subsequent SQL execution.
    """
    history = HistoryStore(tmp_path / "history.db")
    sources = SourceStore(tmp_path / "sources")
    source = sources.import_file("metrics.csv", b"value\n1\n", "Src")
    s1, s2 = _seed_sessions(history, source, 2)
    deps_url = f"/api/sources/{source['id']}/dependencies"

    profile_entered = threading.Event()
    profile_release = threading.Event()
    profile_exited = threading.Event()
    block_next_profile = {"active": True}
    orig_profile = SourceStore.profile

    def controlled_profile(self, source_id, *args, **kwargs):
        if source_id == source["id"] and block_next_profile["active"]:
            block_next_profile["active"] = False
            profile_entered.set()
            assert profile_release.wait(10), "profile_release timed out"
            try:
                return orig_profile(self, source_id, *args, **kwargs)
            finally:
                profile_exited.set()
        return orig_profile(self, source_id, *args, **kwargs)

    sql_after_loader: list[str] = []
    loader_stopped = {"raised": False}
    normal_tracker_loaded = {"ok": False}

    async def stub_run_agent(user_question: str, **kwargs):
        loader = kwargs.get("schema_semantics_loader")
        if user_question == "统计全部销售额并按月汇总":
            assert loader is not None
            try:
                await loader()
            except GenerationStopped:
                loader_stopped["raised"] = True
                raise
            sql_after_loader.append("SELECT SUM(value) FROM metrics")
            return {
                "messages": [{"role": "assistant", "content": [SimpleNamespace(type="text", text="should-not-run")]}],
                "executed_sql": list(sql_after_loader),
                "query_results": [],
            }
        if user_question == "正常加载画像并分析销售额":
            assert loader is not None
            tracker = await loader()
            normal_tracker_loaded["ok"] = tracker is not None
            return {
                "messages": [{"role": "assistant", "content": [SimpleNamespace(type="text", text="正常分析结果")]}],
                "executed_sql": ["SELECT 1"],
                "query_results": [],
            }
        return {
            "messages": [{"role": "assistant", "content": [SimpleNamespace(type="text", text=f"ok:{user_question}")]}],
            "executed_sql": [],
            "query_results": [],
        }

    monkeypatch.setattr(SourceStore, "profile", controlled_profile)
    monkeypatch.setattr(web, "run_agent", stub_run_agent)

    app = create_app(history.path, agent_runner=None)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        req_body = json.dumps({"question": "统计全部销售额并按月汇总", "session_id": s1}).encode()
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

        stream_task = asyncio.create_task(app(_make_sse_scope("2.3"), receive, send))
        try:
            run_id = await asyncio.wait_for(started_q.get(), 5)
            assert await asyncio.to_thread(profile_entered.wait, 5)

            disconnect.set()
            await asyncio.wait_for(stream_task, 5)

            assert not profile_exited.is_set()
            assert (await client.get(deps_url)).json()["active"] == {"analysis": 1}
            assert (await client.get(f"/api/query/stream/{run_id}/result")).json() == {"status": "running"}
            assert (await client.post("/api/query", json={"question": "conflict_s1", "session_id": s1})).status_code == 409
            assert (await client.post("/api/query", json={"question": "unrelated_s2", "session_id": s2})).status_code == 200
        finally:
            profile_release.set()
            assert await asyncio.to_thread(profile_exited.wait, 5)
            if not stream_task.done():
                await asyncio.wait_for(stream_task, 5)

        for _ in range(100):
            if (await client.get(deps_url)).json()["active_total"] == 0:
                break
            await asyncio.sleep(0)

        assert loader_stopped["raised"] is True
        assert sql_after_loader == []
        assert (await client.get(deps_url)).json()["active"] == {}
        assert (await client.get(f"/api/query/stream/{run_id}/result")).json() == {"status": "cancelled"}
        assert len(history.detail(s1)["turns"]) == 1

        # Normal lazy semantic tracker load and analysis afterwards succeed cleanly.
        normal_resp = await client.post(
            "/api/query/stream", json={"question": "正常加载画像并分析销售额", "session_id": s1}
        )
        assert normal_resp.status_code == 200, normal_resp.text
        events = [json.loads(l[5:]) for l in normal_resp.text.splitlines() if l.startswith("data:")]
        assert events[-1]["type"] == "finished"
        assert normal_tracker_loaded["ok"] is True
        assert (await client.get(deps_url)).json()["active"] == {}
        assert len(history.detail(s1)["turns"]) == 2


# ---------------------------------------------------------------------------
# Phase 1D-C: Explicit ContextVar + job['shield_depth'] (No AnyIO Private API)
# ---------------------------------------------------------------------------


def test_p1_c_01_single_shield_context_enter_and_exit():
    """1D-C #1: Single shielded context increments and decrements job['shield_depth'] via ContextVar."""
    assert web._CURRENT_STREAM_JOB.get() is None
    # Entering with no active job is a clean no-op.
    with web._shield_current_job() as target:
        assert target is None

    job = {"shield_depth": 0}
    token = web._CURRENT_STREAM_JOB.set(job)
    try:
        assert job["shield_depth"] == 0
        with web._shield_current_job() as active:
            assert active is job
            assert job["shield_depth"] == 1
        assert job["shield_depth"] == 0
    finally:
        web._CURRENT_STREAM_JOB.reset(token)
    assert web._CURRENT_STREAM_JOB.get() is None


@pytest.mark.asyncio
async def test_p1_c_02_nested_shield_depth_increments_and_decrements():
    """1D-C #2: Nested shielded contexts (including uninterruptible threadpool) track exact depth 0->1->2->3->2->1->0."""
    job = {"shield_depth": 0}
    token = web._CURRENT_STREAM_JOB.set(job)
    observed: list[int] = []
    entered = threading.Event()
    release = threading.Event()

    def worker():
        entered.set()
        assert release.wait(5), "release timed out"
        return "nested-ok"

    try:
        observed.append(job["shield_depth"])  # 0
        with web._shield_current_job():
            observed.append(job["shield_depth"])  # 1
            with web._shield_current_job(job):
                observed.append(job["shield_depth"])  # 2
                worker_task = asyncio.create_task(web._run_in_threadpool_uninterruptible(worker))
                try:
                    assert await asyncio.to_thread(entered.wait, 5)
                    observed.append(job["shield_depth"])  # 3
                finally:
                    release.set()
                    assert await asyncio.wait_for(worker_task, 5) == "nested-ok"
                observed.append(job["shield_depth"])  # 2
            observed.append(job["shield_depth"])  # 1
        observed.append(job["shield_depth"])  # 0
    finally:
        web._CURRENT_STREAM_JOB.reset(token)

    assert observed == [0, 1, 2, 3, 2, 1, 0]
    assert web._CURRENT_STREAM_JOB.get() is None


@pytest.mark.asyncio
async def test_p1_c_03_request_work_stop_during_shielded_save_does_not_cancel_task(
    tmp_path: Path, monkeypatch
):
    """1D-C #3: Triggering request_work_stop() inside shielded save or shielded threadpool MUST NOT cancel work() task."""
    history = HistoryStore(tmp_path / "history.db")
    source = SourceStore(tmp_path / "sources").import_file("metrics.csv", b"value\n1\n", "Src")
    (s1,) = _seed_sessions(history, source, 1)
    deps_url = f"/api/sources/{source['id']}/dependencies"

    save_entered = threading.Event()
    save_release = threading.Event()
    save_committed = threading.Event()
    captured: dict[str, object] = {}
    cancel_calls = {"count": 0}
    orig_append = HistoryStore.append

    def blocking_append(self, *args, **kwargs):
        answer = args[3] if len(args) > 3 else kwargs.get("answer")
        if answer == "1D-C保护区保存" and not save_entered.is_set():
            save_entered.set()
            assert save_release.wait(10), "save_release timed out"
            res = orig_append(self, *args, **kwargs)
            save_committed.set()
            return res
        return orig_append(self, *args, **kwargs)

    async def stub_runner(question: str, **kwargs):
        job = web._CURRENT_STREAM_JOB.get()
        task = asyncio.current_task()
        assert job is not None and task is not None
        captured["job"] = job
        captured["task"] = task
        orig_cancel = task.cancel

        def tracked_cancel(*c_args, **c_kwargs):
            cancel_calls["count"] += 1
            return orig_cancel(*c_args, **c_kwargs)

        monkeypatch.setattr(task, "cancel", tracked_cancel)
        return {"messages": [{"role": "assistant", "content": [SimpleNamespace(type="text", text="1D-C保护区保存")]}]}

    monkeypatch.setattr(HistoryStore, "append", blocking_append)
    app = create_app(history.path, agent_runner=stub_runner)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        req_body = json.dumps({"question": "shielded_save", "session_id": s1}).encode()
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

        stream_task = asyncio.create_task(app(_make_sse_scope("2.3"), receive, send))
        try:
            run_id = await asyncio.wait_for(started_q.get(), 5)
            assert await asyncio.to_thread(save_entered.wait, 5)
            job = captured["job"]
            assert job["shield_depth"] >= 1
            assert job["saving"] is True

            # Trigger both explicit request_work_stop() and client disconnect while inside shielded save.
            job["request_stop"]()
            disconnect.set()
            await asyncio.wait_for(stream_task, 5)

            assert cancel_calls["count"] == 0
            assert job["cancel_sent"] is False
            assert job["shield_depth"] >= 1
            assert not save_committed.is_set()
            assert (await client.get(deps_url)).json()["active"] == {"analysis": 1}
        finally:
            save_release.set()

        assert await asyncio.to_thread(save_committed.wait, 5)
        await asyncio.wait_for(captured["task"], 5)
        assert captured["job"]["shield_depth"] == 0
        assert cancel_calls["count"] == 0
        assert (await client.get(deps_url)).json()["active"] == {}
        assert (await client.get(f"/api/query/stream/{run_id}/result")).json()["status"] == "completed"


@pytest.mark.asyncio
async def test_p1_c_04_task_responds_to_cancel_after_shield_exit(tmp_path: Path, monkeypatch):
    """1D-C #4: request_work_stop() suppresses task.cancel() while shield_depth > 0, and cancels cleanly once shield exits."""
    history = HistoryStore(tmp_path / "history.db")
    source = SourceStore(tmp_path / "sources").import_file("metrics.csv", b"value\n1\n", "Src")
    (s1,) = _seed_sessions(history, source, 1)
    deps_url = f"/api/sources/{source['id']}/dependencies"

    worker_entered = threading.Event()
    worker_release = threading.Event()
    after_shield_waiting = asyncio.Event()
    cancelled_after_shield = asyncio.Event()
    captured: dict[str, object] = {}
    cancel_calls = {"count": 0}

    def blocking_worker():
        worker_entered.set()
        assert worker_release.wait(10), "worker_release timed out"
        return "done"

    async def stub_runner(question: str, **kwargs):
        job = web._CURRENT_STREAM_JOB.get()
        task = asyncio.current_task()
        assert job is not None and task is not None
        captured["job"] = job
        captured["task"] = task
        orig_cancel = task.cancel

        def tracked_cancel(*c_args, **c_kwargs):
            cancel_calls["count"] += 1
            return orig_cancel(*c_args, **c_kwargs)

        monkeypatch.setattr(task, "cancel", tracked_cancel)

        # Phase A: inside shielded threadpool (saving=False, checkpoint_saving=False, shield_depth=1).
        await web._run_in_threadpool_uninterruptible(blocking_worker)
        assert job["shield_depth"] == 0

        # Phase B: outside shield -> must now accept cancellation immediately.
        after_shield_waiting.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            cancelled_after_shield.set()
            raise

    app = create_app(history.path, agent_runner=stub_runner)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        req_body = json.dumps({"question": "shield_then_cancel", "session_id": s1}).encode()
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

        stream_task = asyncio.create_task(app(_make_sse_scope("2.3"), receive, send))
        try:
            run_id = await asyncio.wait_for(started_q.get(), 5)
            assert await asyncio.to_thread(worker_entered.wait, 5)
            job = captured["job"]
            assert job["saving"] is False
            assert job["checkpoint_saving"] is False
            assert job["shield_depth"] == 1

            # 1st /cancel while inside shield: stop is set, but task.cancel() MUST NOT fire!
            resp1 = await client.post(f"/api/query/stream/{run_id}/cancel", json={})
            assert resp1.status_code == 200 and resp1.json() == {"stopped": True}
            assert job["stop"].is_set()
            assert cancel_calls["count"] == 0
            assert job["cancel_sent"] is False

            # Release worker so shield exits -> depth returns to 0 and runner enters non-shielded wait.
            worker_release.set()
            await asyncio.wait_for(after_shield_waiting.wait(), 5)
            assert job["shield_depth"] == 0

            # 2nd /cancel outside shield: task.cancel() MUST now fire and abort the task cleanly!
            resp2 = await client.post(f"/api/query/stream/{run_id}/cancel", json={})
            assert resp2.status_code == 200 and resp2.json() == {"stopped": True}
            await asyncio.wait_for(cancelled_after_shield.wait(), 5)
            await asyncio.wait_for(captured["task"], 5)
            await asyncio.wait_for(stream_task, 5)
        finally:
            worker_release.set()
            if not stream_task.done():
                stream_task.cancel()
                try:
                    await stream_task
                except BaseException:
                    pass

        assert cancel_calls["count"] == 1
        assert captured["job"]["cancel_sent"] is True
        assert captured["job"]["shield_depth"] == 0
        assert (await client.get(deps_url)).json()["active"] == {}
        assert (await client.get(f"/api/query/stream/{run_id}/result")).json() == {"status": "cancelled"}


@pytest.mark.asyncio
async def test_p1_c_05_shield_depth_stays_positive_until_worker_thread_finishes(
    tmp_path: Path, monkeypatch
):
    """1D-C #5: Even under direct native Task.cancel(), shield_depth MUST NOT drop to 0 before the OS thread exits."""
    history = HistoryStore(tmp_path / "history.db")
    source = SourceStore(tmp_path / "sources").import_file("metrics.csv", b"value\n1\n", "Src")
    (s1,) = _seed_sessions(history, source, 1)
    deps_url = f"/api/sources/{source['id']}/dependencies"

    worker_entered = threading.Event()
    worker_release = threading.Event()
    worker_exited = threading.Event()
    captured: dict[str, object] = {}
    in_target_worker = False
    shield_calls = 0
    first_shield_cancelled = asyncio.Event()
    cancel_handled = asyncio.Event()
    orig_shield = asyncio.shield

    def tracked_shield(arg):
        nonlocal shield_calls
        fut = orig_shield(arg)
        if in_target_worker and asyncio.current_task() is captured.get("task"):
            shield_calls += 1
            if shield_calls == 1:
                fut.add_done_callback(
                    lambda f: first_shield_cancelled.set() if f.cancelled() else None
                )
            elif shield_calls == 2:
                cancel_handled.set()
        return fut

    monkeypatch.setattr(asyncio, "shield", tracked_shield)

    def blocking_worker():
        worker_entered.set()
        try:
            assert worker_release.wait(10), "worker_release timed out"
            return "thread-finished"
        finally:
            worker_exited.set()

    async def stub_runner(question: str, **kwargs):
        nonlocal in_target_worker
        captured["job"] = web._CURRENT_STREAM_JOB.get()
        captured["task"] = asyncio.current_task()
        in_target_worker = True
        try:
            await web._run_in_threadpool_uninterruptible(blocking_worker)
        finally:
            in_target_worker = False
        return {"messages": [{"role": "assistant", "content": [SimpleNamespace(type="text", text="never")]}]}

    app = create_app(history.path, agent_runner=stub_runner)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        req_body = json.dumps({"question": "thread_still_running", "session_id": s1}).encode()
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

        stream_task = asyncio.create_task(app(_make_sse_scope("2.3"), receive, send))
        try:
            run_id = await asyncio.wait_for(started_q.get(), 5)
            assert await asyncio.to_thread(worker_entered.wait, 5)
            job = captured["job"]
            work_task = captured["task"]
            assert job is not None and work_task is not None
            assert job["shield_depth"] == 1
            assert shield_calls == 1
            assert not first_shield_cancelled.is_set()
            assert not cancel_handled.is_set()

            # Deliver direct native Task.cancel() to the work task while OS worker thread is still blocked.
            work_task.cancel()
            await asyncio.wait_for(first_shield_cancelled.wait(), 5)
            await asyncio.wait_for(cancel_handled.wait(), 5)

            # Cancel was processed and re-entered shielded wait while OS worker thread is STILL blocked:
            # shield_depth MUST remain 1 and lease MUST remain held!
            assert shield_calls == 2
            assert not worker_exited.is_set()
            assert not work_task.done()
            assert job["shield_depth"] == 1
            assert (await client.get(deps_url)).json()["active"] == {"analysis": 1}
        finally:
            worker_release.set()

        assert await asyncio.to_thread(worker_exited.wait, 5)
        await asyncio.wait_for(captured["task"], 5)
        await asyncio.wait_for(stream_task, 5)
        assert captured["job"]["shield_depth"] == 0
        assert (await client.get(deps_url)).json()["active"] == {}
        assert (await client.get(f"/api/query/stream/{run_id}/result")).json() == {"status": "cancelled"}


@pytest.mark.asyncio
async def test_p1_c_06_shield_state_restored_after_exception_and_native_cancel(monkeypatch):
    """1D-C #6: Exceptions inside nested shields, threadpool exceptions, and native Task.cancel() always restore shield_depth to 0."""
    # 1. Nested synchronous exception
    job1 = {"shield_depth": 0}
    tok1 = web._CURRENT_STREAM_JOB.set(job1)
    try:
        with pytest.raises(RuntimeError, match="inner-boom"):
            with web._shield_current_job():
                assert job1["shield_depth"] == 1
                with web._shield_current_job():
                    assert job1["shield_depth"] == 2
                    raise RuntimeError("inner-boom")
        assert job1["shield_depth"] == 0
    finally:
        web._CURRENT_STREAM_JOB.reset(tok1)
    assert web._CURRENT_STREAM_JOB.get() is None

    # 2. Worker exception inside _run_in_threadpool_uninterruptible
    job2 = {"shield_depth": 0}
    tok2 = web._CURRENT_STREAM_JOB.set(job2)
    try:
        def failing_worker():
            raise ValueError("worker-failure")

        with pytest.raises(ValueError, match="worker-failure"):
            await web._run_in_threadpool_uninterruptible(failing_worker)
        assert job2["shield_depth"] == 0
    finally:
        web._CURRENT_STREAM_JOB.reset(tok2)

    # 3. Native Task.cancel() during _run_in_threadpool_uninterruptible
    job3 = {"shield_depth": 0}
    entered = threading.Event()
    release = threading.Event()
    exited = threading.Event()
    target_task: dict[str, asyncio.Task | None] = {"task": None}
    shield_calls = 0
    first_shield_cancelled = asyncio.Event()
    cancel_handled = asyncio.Event()
    orig_shield = asyncio.shield

    def tracked_shield(arg):
        nonlocal shield_calls
        fut = orig_shield(arg)
        if target_task["task"] is not None and asyncio.current_task() is target_task["task"]:
            shield_calls += 1
            if shield_calls == 1:
                fut.add_done_callback(
                    lambda f: first_shield_cancelled.set() if f.cancelled() else None
                )
            elif shield_calls == 2:
                cancel_handled.set()
        return fut

    monkeypatch.setattr(asyncio, "shield", tracked_shield)

    def slow_worker():
        entered.set()
        try:
            assert release.wait(5), "release timed out"
            return "ok"
        finally:
            exited.set()

    async def run_shielded():
        target_task["task"] = asyncio.current_task()
        tok = web._CURRENT_STREAM_JOB.set(job3)
        try:
            return await web._run_in_threadpool_uninterruptible(slow_worker)
        finally:
            web._CURRENT_STREAM_JOB.reset(tok)

    task = asyncio.create_task(run_shielded())
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        assert job3["shield_depth"] == 1
        assert shield_calls == 1
        assert not first_shield_cancelled.is_set()
        assert not cancel_handled.is_set()

        task.cancel()
        await asyncio.wait_for(first_shield_cancelled.wait(), 5)
        await asyncio.wait_for(cancel_handled.wait(), 5)

        assert shield_calls == 2
        assert not exited.is_set()
        assert not task.done()
        assert job3["shield_depth"] == 1
    finally:
        release.set()

    assert await asyncio.to_thread(exited.wait, 5)
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 5)
    assert job3["shield_depth"] == 0
    assert web._CURRENT_STREAM_JOB.get() is None


@pytest.mark.asyncio
async def test_p1_c_07_concurrent_sse_jobs_isolate_shield_depth_and_contextvar(tmp_path: Path):
    """1D-C #7: Two concurrent SSE jobs maintain fully isolated ContextVar bindings and shield_depth counters."""
    history = HistoryStore(tmp_path / "history.db")
    source = SourceStore(tmp_path / "sources").import_file("metrics.csv", b"value\n1\n", "Src")
    s1, s2 = _seed_sessions(history, source, 2)
    deps_url = f"/api/sources/{source['id']}/dependencies"

    j1_in_shield = threading.Event()
    j1_release = threading.Event()
    j2_waiting = asyncio.Event()
    j2_cancelled = asyncio.Event()
    jobs_seen: dict[str, dict] = {}
    tasks_seen: dict[str, asyncio.Task] = {}

    def j1_worker():
        j1_in_shield.set()
        assert j1_release.wait(10), "j1_release timed out"
        return "j1-done"

    async def stub_runner(question: str, **kwargs):
        job = web._CURRENT_STREAM_JOB.get()
        assert job is not None
        jobs_seen[question] = job
        tasks_seen[question] = asyncio.current_task()
        if question == "job1_shielded":
            await web._run_in_threadpool_uninterruptible(j1_worker)
            return {"messages": [{"role": "assistant", "content": [SimpleNamespace(type="text", text="job1-ok")]}]}
        if question == "job2_unshielded":
            j2_waiting.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                j2_cancelled.set()
                raise
        return {"messages": [{"role": "assistant", "content": [SimpleNamespace(type="text", text="ok")]}]}

    app = create_app(history.path, agent_runner=stub_runner)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        def make_stream_io(question: str, session_id: str):
            body_bytes = json.dumps({"question": question, "session_id": session_id}).encode()
            started = asyncio.Queue()
            events: list[dict] = []

            async def receive():
                nonlocal body_bytes
                if body_bytes is not None:
                    b, body_bytes = body_bytes, None
                    return {"type": "http.request", "body": b}
                await asyncio.Future()

            async def send(msg):
                body = msg.get("body", b"")
                if body.startswith(b"data: "):
                    ev = json.loads(body[6:])
                    events.append(ev)
                    if ev["type"] == "started":
                        started.put_nowait(ev["run_id"])

            return receive, send, started, events

        r1, s1_send, q1, ev1 = make_stream_io("job1_shielded", s1)
        r2, s2_send, q2, ev2 = make_stream_io("job2_unshielded", s2)
        st1 = asyncio.create_task(app(_make_sse_scope("2.3"), r1, s1_send))
        st2 = asyncio.create_task(app(_make_sse_scope("2.3"), r2, s2_send))
        try:
            run1 = await asyncio.wait_for(q1.get(), 5)
            run2 = await asyncio.wait_for(q2.get(), 5)
            assert await asyncio.to_thread(j1_in_shield.wait, 5)
            await asyncio.wait_for(j2_waiting.wait(), 5)

            job1 = jobs_seen["job1_shielded"]
            job2 = jobs_seen["job2_unshielded"]
            assert job1 is not job2
            assert job1["shield_depth"] == 1
            assert job2["shield_depth"] == 0
            assert (await client.get(deps_url)).json()["active"] == {"analysis": 2}

            # Cancelling job2 MUST immediately cancel job2 without affecting shielded job1.
            c2 = await client.post(f"/api/query/stream/{run2}/cancel", json={})
            assert c2.status_code == 200 and c2.json() == {"stopped": True}
            await asyncio.wait_for(j2_cancelled.wait(), 5)
            await asyncio.wait_for(tasks_seen["job2_unshielded"], 5)
            await asyncio.wait_for(st2, 5)
            assert ev2[-1]["type"] == "cancelled"

            assert not tasks_seen["job1_shielded"].done()
            assert job1["shield_depth"] == 1
            assert job1["cancel_sent"] is False
            assert (await client.get(deps_url)).json()["active"] == {"analysis": 1}

            # Release job1 and confirm it completes normally.
            j1_release.set()
            await asyncio.wait_for(tasks_seen["job1_shielded"], 5)
            await asyncio.wait_for(st1, 5)
        finally:
            j1_release.set()
            for t in (st1, st2):
                if not t.done():
                    t.cancel()
                    try:
                        await t
                    except BaseException:
                        pass

        assert ev1[-1]["type"] == "finished"
        assert jobs_seen["job1_shielded"]["shield_depth"] == 0
        assert jobs_seen["job2_unshielded"]["shield_depth"] == 0
        assert (await client.get(deps_url)).json()["active"] == {}
        assert (await client.get(f"/api/query/stream/{run1}/result")).json()["status"] == "completed"
        assert (await client.get(f"/api/query/stream/{run2}/result")).json() == {"status": "cancelled"}


@pytest.mark.asyncio
async def test_p1_c_08_works_without_anyio_private_task_states(tmp_path: Path):
    """1D-C #8: Complete SSE shield & cancel flow works when anyio._backends._asyncio._task_states does not exist."""
    assert not hasattr(web, "_task_is_shielded")
    web_source = Path(web.__file__).read_text(encoding="utf-8")
    assert "_task_states" not in web_source

    import anyio._backends._asyncio as real_anyio_asyncio

    proxy_mod = types.ModuleType("anyio._backends._asyncio")
    for attr_name, attr_val in vars(real_anyio_asyncio).items():
        if attr_name != "_task_states":
            setattr(proxy_mod, attr_name, attr_val)

    orig_mod = sys.modules["anyio._backends._asyncio"]
    sys.modules["anyio._backends._asyncio"] = proxy_mod
    try:
        with pytest.raises(ImportError):
            from anyio._backends._asyncio import _task_states  # noqa: F401

        history = HistoryStore(tmp_path / "history.db")
        source = SourceStore(tmp_path / "sources").import_file("metrics.csv", b"value\n1\n", "Src")
        (s1,) = _seed_sessions(history, source, 1)
        deps_url = f"/api/sources/{source['id']}/dependencies"

        worker_entered = threading.Event()
        worker_release = threading.Event()
        worker_exited = threading.Event()
        captured: dict[str, object] = {}

        def blocking_work():
            worker_entered.set()
            try:
                assert worker_release.wait(10), "worker_release timed out"
                return "no-private-api-ok"
            finally:
                worker_exited.set()

        async def stub_runner(question: str, **kwargs):
            captured["job"] = web._CURRENT_STREAM_JOB.get()
            captured["task"] = asyncio.current_task()
            await web._run_in_threadpool_uninterruptible(blocking_work)
            return {"messages": [{"role": "assistant", "content": [SimpleNamespace(type="text", text="ok")]}]}

        app = create_app(history.path, agent_runner=stub_runner)
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost"
        ) as client:
            req_body = json.dumps({"question": "no_private_api", "session_id": s1}).encode()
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

            stream_task = asyncio.create_task(app(_make_sse_scope("2.3"), receive, send))
            try:
                run_id = await asyncio.wait_for(started_q.get(), 5)
                assert await asyncio.to_thread(worker_entered.wait, 5)
                job = captured["job"]
                assert job is not None and job["shield_depth"] == 1

                disconnect.set()
                await asyncio.wait_for(stream_task, 5)
                assert not worker_exited.is_set()
                assert job["cancel_sent"] is False
                assert job["shield_depth"] == 1
                assert (await client.get(deps_url)).json()["active"] == {"analysis": 1}
            finally:
                worker_release.set()

            assert await asyncio.to_thread(worker_exited.wait, 5)
            await asyncio.wait_for(captured["task"], 5)
            assert captured["job"]["shield_depth"] == 0
            assert (await client.get(deps_url)).json()["active"] == {}
            assert (await client.get(f"/api/query/stream/{run_id}/result")).json() == {"status": "cancelled"}
    finally:
        sys.modules["anyio._backends._asyncio"] = orig_mod
