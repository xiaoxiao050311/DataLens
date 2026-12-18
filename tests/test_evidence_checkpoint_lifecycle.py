"""Phase 1C-B deterministic tests for P0-2 (SQLite evidence checkpoint & save cancellation lifecycle)."""
from __future__ import annotations

import asyncio
import json
import threading
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from datalens import web
from datalens.history import HistoryStore
from datalens.recovery import PARTIAL_ANSWER
from datalens.sources import SourceStore
from datalens.web import create_app


def _make_scope(path: str = "/api/query/stream", spec_version: str = "2.3") -> dict:
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": spec_version},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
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


QR1 = {
    "sql": "SELECT 1 AS v",
    "status": "success",
    "columns": ["v"],
    "rows": [[1]],
    "truncated": False,
    "duration_ms": 1.0,
    "error": None,
}
QR2 = {
    "sql": "SELECT 2 AS v",
    "status": "success",
    "columns": ["v"],
    "rows": [[2]],
    "truncated": False,
    "duration_ms": 1.2,
    "error": None,
}


@pytest.mark.asyncio
async def test_p0_2_new_session_checkpoint_append_disconnect_keeps_db_result_and_lease_consistent(
    tmp_path: Path, monkeypatch
):
    """P0-2 (new session append + ASGI 2.3 disconnect):
    Production path (agent_runner=None) calling real record_evidence() -> HistoryStore.append().
    When client disconnects while SQLite write thread is blocked:
    - lease and active_streams must NOT be released before SQLite commits;
    - after commit, /result MUST match SQLite (completed with partial turn_id, NOT cancelled);
    - unrelated session remains unaffected; new session is reusable and deletable afterwards.
    """
    history = HistoryStore(tmp_path / "history.db")
    source = SourceStore(tmp_path / "sources").import_file("metrics.csv", b"value\n1\n", "Src")
    s_other, = _seed_sessions(history, source, 1)
    deps_url = f"/api/sources/{source['id']}/dependencies"

    write_entered = threading.Event()
    write_release = threading.Event()
    write_committed = threading.Event()
    orig_append = HistoryStore.append

    def blocking_append(self, *args, **kwargs):
        answer = args[3] if len(args) > 3 else kwargs.get("answer")
        if answer == PARTIAL_ANSWER:
            write_entered.set()
            assert write_release.wait(10), "write_release timed out"
            res = orig_append(self, *args, **kwargs)
            write_committed.set()
            return res
        return orig_append(self, *args, **kwargs)

    async def stub_run_agent(user_question: str, **kwargs):
        if user_question == "统计全部记录的指标值":
            sink = kwargs["evidence_sink"]
            assert sink is not None and sink.__name__ == "record_evidence"
            await sink(1, [QR1])
            return {
                "messages": [{"role": "assistant", "content": [SimpleNamespace(type="text", text="最终总结")]}],
                "executed_sql": [QR1["sql"]],
                "query_results": [QR1],
            }
        return {
            "messages": [{"role": "assistant", "content": [SimpleNamespace(type="text", text=f"ok:{user_question}")]}],
            "executed_sql": [],
            "query_results": [],
        }

    monkeypatch.setattr(HistoryStore, "append", blocking_append)
    monkeypatch.setattr(web, "run_agent", stub_run_agent)

    app = create_app(history.path, agent_runner=None)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        started_q = asyncio.Queue()
        disconnect = asyncio.Event()
        req_body = json.dumps({"question": "统计全部记录的指标值", "source_id": source["id"]}).encode()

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

        stream_task = asyncio.create_task(app(_make_scope("/api/query/stream", "2.3"), receive, send))
        try:
            run_id = await asyncio.wait_for(started_q.get(), 5)
            assert await asyncio.to_thread(write_entered.wait, 5)

            disconnect.set()
            await asyncio.sleep(0)
            await asyncio.sleep(0)

            assert not write_committed.is_set()
            # Unrelated session must remain unaffected.
            other_resp = await client.post("/api/query", json={"question": "unrelated_q", "session_id": s_other})
            assert other_resp.status_code == 200, other_resp.text

            # While SQLite checkpoint write thread is still active:
            assert (await client.get(deps_url)).json()["active"] == {"analysis": 1}
            assert (await client.get(f"/api/query/stream/{run_id}/result")).json() == {"status": "running"}
        finally:
            write_release.set()
            assert await asyncio.to_thread(write_committed.wait, 5)
            await asyncio.wait_for(stream_task, 5)

        for _ in range(100):
            if (await client.get(deps_url)).json()["active_total"] == 0:
                break
            await asyncio.sleep(0)

        assert (await client.get(deps_url)).json()["active"] == {}
        saved_turns = [t for t in history.recent() if t["question"] == "统计全部记录的指标值"]
        assert len(saved_turns) == 1
        saved = saved_turns[0]
        assert len(saved["query_results"]) == 1

        # Critical consistency invariant: SQLite committed partial turn -> /result MUST be completed, never cancelled.
        final_res = await client.get(f"/api/query/stream/{run_id}/result")
        assert final_res.status_code == 200
        assert final_res.json() == {
            "status": "completed",
            "session_id": saved["session_id"],
            "turn_id": saved["id"],
        }
        assert (
            await client.post("/api/query", json={"question": "followup_new_session", "session_id": saved["session_id"]})
        ).status_code == 200
        assert (await client.delete(f"/api/conversations/{saved['session_id']}")).status_code == 200


@pytest.mark.asyncio
async def test_p0_2_new_session_checkpoint_append_cancel_keeps_sse_result_and_db_consistent(
    tmp_path: Path, monkeypatch
):
    """P0-2 (new session append + POST /cancel):
    Cancelling while record_evidence() is committing the first SQLite checkpoint must not prematurely drop lease
    or emit `cancelled` while SQLite commits a partial turn.
    """
    history = HistoryStore(tmp_path / "history.db")
    source = SourceStore(tmp_path / "sources").import_file("metrics.csv", b"value\n1\n", "Src")
    s_other, = _seed_sessions(history, source, 1)
    deps_url = f"/api/sources/{source['id']}/dependencies"

    write_entered = threading.Event()
    write_release = threading.Event()
    write_committed = threading.Event()
    orig_append = HistoryStore.append

    def blocking_append(self, *args, **kwargs):
        answer = args[3] if len(args) > 3 else kwargs.get("answer")
        if answer == PARTIAL_ANSWER:
            write_entered.set()
            assert write_release.wait(10), "write_release timed out"
            res = orig_append(self, *args, **kwargs)
            write_committed.set()
            return res
        return orig_append(self, *args, **kwargs)

    async def stub_run_agent(user_question: str, **kwargs):
        if user_question == "统计全部记录的指标值":
            sink = kwargs["evidence_sink"]
            assert sink is not None and sink.__name__ == "record_evidence"
            await sink(1, [QR1])
            return {
                "messages": [{"role": "assistant", "content": [SimpleNamespace(type="text", text="最终总结")]}],
                "executed_sql": [QR1["sql"]],
                "query_results": [QR1],
            }
        return {
            "messages": [{"role": "assistant", "content": [SimpleNamespace(type="text", text="ok")]}],
            "executed_sql": [],
            "query_results": [],
        }

    monkeypatch.setattr(HistoryStore, "append", blocking_append)
    monkeypatch.setattr(web, "run_agent", stub_run_agent)

    app = create_app(history.path, agent_runner=None)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        started_q = asyncio.Queue()
        sse_events: list[dict] = []
        req_body = json.dumps({"question": "统计全部记录的指标值", "source_id": source["id"]}).encode()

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
                sse_events.append(ev)
                if ev["type"] == "started":
                    started_q.put_nowait(ev["run_id"])

        stream_task = asyncio.create_task(app(_make_scope("/api/query/stream", "2.3"), receive, send))
        try:
            run_id = await asyncio.wait_for(started_q.get(), 5)
            assert await asyncio.to_thread(write_entered.wait, 5)

            cancel_resp = await client.post(f"/api/query/stream/{run_id}/cancel", json={})
            assert cancel_resp.status_code == 200
            await asyncio.sleep(0)
            await asyncio.sleep(0)

            assert not write_committed.is_set()
            assert (await client.post("/api/query", json={"question": "unrelated_q", "session_id": s_other})).status_code == 200
            # Lease and task registration MUST still be active while SQLite thread has not committed.
            assert (await client.get(deps_url)).json()["active"] == {"analysis": 1}
            assert (await client.get(f"/api/query/stream/{run_id}/result")).json() == {"status": "running"}
        finally:
            write_release.set()
            assert await asyncio.to_thread(write_committed.wait, 5)
            await asyncio.wait_for(stream_task, 5)

        for _ in range(100):
            if (await client.get(deps_url)).json()["active_total"] == 0:
                break
            await asyncio.sleep(0)

        assert (await client.get(deps_url)).json()["active"] == {}
        saved_turns = [t for t in history.recent() if t["question"] == "统计全部记录的指标值"]
        assert len(saved_turns) == 1
        saved = saved_turns[0]

        # Both SSE terminal frame and /result MUST agree with SQLite (finished + completed, never cancelled).
        assert sse_events[-1]["type"] == "finished", sse_events
        assert sse_events[-1]["result"]["id"] == saved["id"]
        assert len(sse_events[-1]["result"]["query_results"]) == 1
        assert (await client.get(f"/api/query/stream/{run_id}/result")).json() == {
            "status": "completed",
            "session_id": saved["session_id"],
            "turn_id": saved["id"],
        }


@pytest.mark.asyncio
@pytest.mark.parametrize("trigger", ["disconnect", "cancel"])
async def test_p0_2_existing_session_update_partial_stays_consistent_on_disconnect_and_cancel(
    tmp_path: Path, monkeypatch, trigger: str
):
    """P0-2 (existing session 2nd checkpoint update_partial + disconnect/cancel):
    While HistoryStore.update_partial is blocked in SQLite thread:
    - lease, active_streams, and same-session 409/delete 409 guards MUST stay active;
    - once committed (2 queries in SQLite), /result and SSE terminal frame MUST reflect 2 queries (not stale 1).
    """
    history = HistoryStore(tmp_path / "history.db")
    source = SourceStore(tmp_path / "sources").import_file("metrics.csv", b"value\n1\n", "Src")
    s1, s2 = _seed_sessions(history, source, 2)
    deps_url = f"/api/sources/{source['id']}/dependencies"

    write_entered = threading.Event()
    write_release = threading.Event()
    write_committed = threading.Event()
    orig_update_partial = HistoryStore.update_partial

    def blocking_update_partial(self, *args, **kwargs):
        write_entered.set()
        assert write_release.wait(10), "write_release timed out"
        res = orig_update_partial(self, *args, **kwargs)
        write_committed.set()
        return res

    async def stub_run_agent(user_question: str, **kwargs):
        if user_question == "二阶段证据更新":
            sink = kwargs["evidence_sink"]
            assert sink is not None and sink.__name__ == "record_evidence"
            await sink(1, [QR1])
            await sink(2, [QR1, QR2])
            return {
                "messages": [{"role": "assistant", "content": [SimpleNamespace(type="text", text="两步总结")]}],
                "executed_sql": [QR1["sql"], QR2["sql"]],
                "query_results": [QR1, QR2],
            }
        return {
            "messages": [{"role": "assistant", "content": [SimpleNamespace(type="text", text="ok")]}],
            "executed_sql": [],
            "query_results": [],
        }

    monkeypatch.setattr(HistoryStore, "update_partial", blocking_update_partial)
    monkeypatch.setattr(web, "run_agent", stub_run_agent)

    app = create_app(history.path, agent_runner=None)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        started_q = asyncio.Queue()
        sse_events: list[dict] = []
        disconnect = asyncio.Event()
        req_body = json.dumps({"question": "二阶段证据更新", "session_id": s1}).encode()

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
                sse_events.append(ev)
                if ev["type"] == "started":
                    started_q.put_nowait(ev["run_id"])

        stream_task = asyncio.create_task(app(_make_scope("/api/query/stream", "2.3"), receive, send))
        try:
            run_id = await asyncio.wait_for(started_q.get(), 5)
            assert await asyncio.to_thread(write_entered.wait, 5)

            if trigger == "disconnect":
                disconnect.set()
            else:
                cancel_resp = await client.post(f"/api/query/stream/{run_id}/cancel", json={})
                assert cancel_resp.status_code == 200
            await asyncio.sleep(0)
            await asyncio.sleep(0)

            assert not write_committed.is_set()
            assert (await client.post("/api/query", json={"question": "unrelated_s2", "session_id": s2})).status_code == 200
            assert (await client.get(deps_url)).json()["active"] == {"analysis": 1}
            assert (await client.get(f"/api/query/stream/{run_id}/result")).json() == {"status": "running"}
            assert (await client.post("/api/query", json={"question": "race_s1", "session_id": s1})).status_code == 409
            assert (await client.delete(f"/api/conversations/{s1}")).status_code == 409
        finally:
            write_release.set()
            assert await asyncio.to_thread(write_committed.wait, 5)
            if trigger == "disconnect":
                disconnect.set()
            await asyncio.wait_for(stream_task, 5)

        for _ in range(100):
            if (await client.get(deps_url)).json()["active_total"] == 0:
                break
            await asyncio.sleep(0)

        assert (await client.get(deps_url)).json()["active"] == {}
        turns = [t for t in history.detail(s1)["turns"] if t["question"] == "二阶段证据更新"]
        assert len(turns) == 1
        assert len(turns[0]["query_results"]) == 2
        assert (await client.get(f"/api/query/stream/{run_id}/result")).json() == {
            "status": "completed",
            "session_id": s1,
            "turn_id": turns[0]["id"],
        }
        if trigger == "cancel":
            assert sse_events[-1]["type"] == "finished", sse_events
            assert len(sse_events[-1]["result"]["query_results"]) == 2
        assert (await client.post("/api/query", json={"question": "recover_s1", "session_id": s1})).status_code == 200
        assert (await client.delete(f"/api/conversations/{s1}")).status_code == 200


@pytest.mark.asyncio
async def test_p0_2_buffered_query_cancel_during_sqlite_save_keeps_lease_and_session_guard(
    tmp_path: Path, monkeypatch
):
    """P0-2 (same-origin path on buffered /api/query):
    Outer cancellation while /api/query is committing via run_in_threadpool(store.append) must not abandon
    the SQLite thread and release source lease or active_queries prematurely.
    """
    history = HistoryStore(tmp_path / "history.db")
    source = SourceStore(tmp_path / "sources").import_file("metrics.csv", b"value\n1\n", "Src")
    s1, s2 = _seed_sessions(history, source, 2)
    deps_url = f"/api/sources/{source['id']}/dependencies"

    write_entered = threading.Event()
    write_release = threading.Event()
    write_committed = threading.Event()
    orig_append = HistoryStore.append

    def blocking_append(self, session_id, revision, question, *args, **kwargs):
        if question == "buffered_save_cancel":
            write_entered.set()
            assert write_release.wait(10), "write_release timed out"
            res = orig_append(self, session_id, revision, question, *args, **kwargs)
            write_committed.set()
            return res
        return orig_append(self, session_id, revision, question, *args, **kwargs)

    async def stub_runner(question: str, **kwargs):
        return {"messages": [{"role": "assistant", "content": [SimpleNamespace(type="text", text="saved")]}]}

    monkeypatch.setattr(HistoryStore, "append", blocking_append)
    app = create_app(history.path, agent_runner=stub_runner)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        req_body = json.dumps({"question": "buffered_save_cancel", "session_id": s1}).encode()

        async def receive():
            nonlocal req_body
            if req_body is not None:
                b, req_body = req_body, None
                return {"type": "http.request", "body": b}
            await asyncio.Future()

        async def send(msg):
            pass

        req_task = asyncio.create_task(app(_make_scope("/api/query", "2.3"), receive, send))
        try:
            assert await asyncio.to_thread(write_entered.wait, 5)
            req_task.cancel()
            await asyncio.sleep(0)
            await asyncio.sleep(0)

            assert not write_committed.is_set()
            assert (await client.post("/api/query", json={"question": "unrelated_s2", "session_id": s2})).status_code == 200
            # While SQLite thread is still writing: lease and active_queries guard MUST remain held!
            assert (await client.get(deps_url)).json()["active"] == {"analysis": 1}
            assert (await client.post("/api/query", json={"question": "race_s1", "session_id": s1})).status_code == 409
            assert (await client.delete(f"/api/conversations/{s1}")).status_code == 409
        finally:
            write_release.set()
            try:
                await asyncio.wait_for(req_task, 5)
            except asyncio.CancelledError:
                pass

        assert await asyncio.to_thread(write_committed.wait, 5)
        assert (await client.get(deps_url)).json()["active"] == {}
        assert [t["question"] for t in history.detail(s1)["turns"]] == ["seed-1", "buffered_save_cancel"]
        assert (await client.post("/api/query", json={"question": "recover_s1", "session_id": s1})).status_code == 200


@pytest.mark.asyncio
async def test_p0_2_resume_summary_cancel_during_update_partial_keeps_lease_and_session_guard(
    tmp_path: Path, monkeypatch
):
    """P0-2 (same-origin path on POST /api/history/{entry_id}/resume-summary):
    Outer cancellation while resume_query_summary is committing via store.update_partial must not abandon
    the SQLite thread or release source lease / active_queries prematurely.
    """
    history = HistoryStore(tmp_path / "history.db")
    history.initialize()
    source = SourceStore(tmp_path / "sources").import_file("metrics.csv", b"value\n1\n", "Src")
    deps_url = f"/api/sources/{source['id']}/dependencies"

    partial_run_id = "resume-run-001"
    partial_turn = history.append(
        None,
        None,
        "待续总结问题",
        PARTIAL_ANSWER,
        [QR1["sql"]],
        [QR1],
        source_id=source["id"],
        source_name=source["name"],
        run_stats={
            "working_uncommitted": True,
            "partial_analysis": {"status": "incomplete", "run_id": partial_run_id},
        },
    )
    s1 = partial_turn["session_id"]
    entry_id = partial_turn["id"]
    s2 = history.append(
        None,
        None,
        "seed-other",
        "seed-other-answer",
        [],
        [],
        source_id=source["id"],
        source_name=source["name"],
    )["session_id"]

    write_entered = threading.Event()
    write_release = threading.Event()
    write_committed = threading.Event()
    orig_update_partial = HistoryStore.update_partial

    def blocking_update_partial(self, *args, **kwargs):
        write_entered.set()
        assert write_release.wait(10), "write_release timed out"
        res = orig_update_partial(self, *args, **kwargs)
        write_committed.set()
        return res

    monkeypatch.setattr(HistoryStore, "update_partial", blocking_update_partial)
    monkeypatch.setattr(web, "resume_summary", lambda entry, settings: ("恢复后的完整总结", None))

    async def stub_runner(question: str, **kwargs):
        return {"messages": [{"role": "assistant", "content": [SimpleNamespace(type="text", text="ok")]}]}

    app = create_app(history.path, agent_runner=stub_runner)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        req_body = b"{}"

        async def receive():
            nonlocal req_body
            if req_body is not None:
                b, req_body = req_body, None
                return {"type": "http.request", "body": b}
            await asyncio.Future()

        async def send(msg):
            pass

        req_task = asyncio.create_task(
            app(_make_scope(f"/api/history/{entry_id}/resume-summary", "2.3"), receive, send)
        )
        try:
            assert await asyncio.to_thread(write_entered.wait, 5)
            req_task.cancel()
            await asyncio.sleep(0)
            await asyncio.sleep(0)

            assert not write_committed.is_set()
            assert (await client.post("/api/query", json={"question": "unrelated_s2", "session_id": s2})).status_code == 200
            # While SQLite update_partial thread is still running: lease and active_queries guard MUST stay held!
            assert (await client.get(deps_url)).json()["active"] == {"analysis": 1}
            assert (await client.post("/api/query", json={"question": "race_s1", "session_id": s1})).status_code == 409
            assert (await client.delete(f"/api/conversations/{s1}")).status_code == 409
        finally:
            write_release.set()
            try:
                await asyncio.wait_for(req_task, 5)
            except asyncio.CancelledError:
                pass

        assert await asyncio.to_thread(write_committed.wait, 5)
        assert (await client.get(deps_url)).json()["active"] == {}
        detail = history.detail(s1)
        assert detail["turns"][0]["answer"] == "恢复后的完整总结"
        assert "partial_analysis" not in detail["turns"][0]["run_stats"]
        assert (await client.post("/api/query", json={"question": "recover_s1", "session_id": s1})).status_code == 200


@pytest.mark.asyncio
async def test_p0_2_baseline_normal_checkpoint_and_post_checkpoint_exception(tmp_path: Path, monkeypatch):
    """Baseline P0-2 paths: normal checkpoint->final save and post-checkpoint model exception."""
    history = HistoryStore(tmp_path / "history.db")
    source = SourceStore(tmp_path / "sources").import_file("metrics.csv", b"value\n1\n", "Src")
    s1, s2 = _seed_sessions(history, source, 2)
    deps_url = f"/api/sources/{source['id']}/dependencies"

    async def stub_run_agent(user_question: str, **kwargs):
        sink = kwargs.get("evidence_sink")
        if user_question == "正常检查点完成":
            await sink(1, [QR1])
            return {
                "messages": [{"role": "assistant", "content": [SimpleNamespace(type="text", text="完整结论")]}],
                "executed_sql": [QR1["sql"]],
                "query_results": [QR1],
            }
        if user_question == "检查点后模型异常":
            await sink(1, [QR1])
            raise RuntimeError("summary model crashed after sql")
        return {
            "messages": [{"role": "assistant", "content": [SimpleNamespace(type="text", text="ok")]}],
            "executed_sql": [],
            "query_results": [],
        }

    monkeypatch.setattr(web, "run_agent", stub_run_agent)
    app = create_app(history.path, agent_runner=None)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        # 1. Normal checkpoint -> final update_partial
        r1 = await client.post("/api/query/stream", json={"question": "正常检查点完成", "session_id": s1})
        assert r1.status_code == 200
        ev1 = [json.loads(l[5:]) for l in r1.text.splitlines() if l.startswith("data:")]
        assert ev1[-1]["type"] == "finished"
        assert ev1[-1]["result"]["answer"] == "完整结论"
        assert "partial_analysis" not in ev1[-1]["result"]["run_stats"]
        assert (await client.get(deps_url)).json()["active"] == {}
        assert (await client.get(f"/api/query/stream/{ev1[0]['run_id']}/result")).json()["status"] == "completed"

        # 2. Exception after checkpoint -> preserves partial turn & releases all resources
        r2 = await client.post("/api/query/stream", json={"question": "检查点后模型异常", "session_id": s2})
        assert r2.status_code == 200
        ev2 = [json.loads(l[5:]) for l in r2.text.splitlines() if l.startswith("data:")]
        assert ev2[-1]["type"] == "finished"
        assert ev2[-1]["result"]["run_stats"]["partial_analysis"]["status"] == "incomplete"
        assert (await client.get(deps_url)).json()["active"] == {}
        assert (await client.post("/api/query", json={"question": "after_partial_exc", "session_id": s2})).status_code == 200
