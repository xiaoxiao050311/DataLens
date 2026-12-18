"""Phase 1C-A deterministic regression tests for P0-3 (SSE early disconnect registration leak)."""
from __future__ import annotations

import asyncio
import inspect
import json
import sqlite3
from contextlib import asynccontextmanager, closing
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from starlette.requests import ClientDisconnect

from datalens import web
from datalens.history import HistoryStore
from datalens.sources import SourceStore
from datalens.web import create_app


class _ObservedAsyncLock:
    """Observable asyncio.Lock wrapper for deterministic lock-contention and cancellation sync."""

    def __init__(self, lock_cls=asyncio.Lock) -> None:
        self._lock = lock_cls()
        self.waiters: list[asyncio.Task] = []
        self.contended = asyncio.Event()
        self.contended_tasks: list[asyncio.Task] = []
        self.waiter_stacks: dict[asyncio.Task, list[str]] = {}
        self.cancelled_waiters: list[asyncio.Task] = []
        self.acquired_after_wait: list[asyncio.Task] = []

    def locked(self) -> bool:
        return self._lock.locked()

    @asynccontextmanager
    async def hold(self):
        await self._lock.acquire()
        try:
            yield
        finally:
            self._lock.release()

    async def __aenter__(self):
        task = asyncio.current_task()
        waited = self._lock.locked()
        if waited and task is not None:
            self.waiters.append(task)
            self.contended_tasks.append(task)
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


def _create_app_with_observed_lock(
    monkeypatch: pytest.MonkeyPatch, history_path: Path, *, agent_runner
):
    """Wrap only create_app()'s active_streams_lock without touching production code or other locks."""
    real_lock_cls = asyncio.Lock
    created: list[_ObservedAsyncLock] = []

    def make_lock():
        lock = _ObservedAsyncLock(real_lock_cls)
        created.append(lock)
        return lock

    with monkeypatch.context() as patch:
        patch.setattr(web.asyncio, "Lock", make_lock)
        app = create_app(history_path, agent_runner=agent_runner)
    assert len(created) == 1, f"Expected create_app to construct 1 asyncio.Lock, got {len(created)}"
    return app, created[0]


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


async def _assert_full_recovery_and_four_slots(
    client: httpx.AsyncClient,
    *,
    source_id: str,
    target_session: str,
    other_sessions: list[str],
    blocker_entered: dict[str, asyncio.Event],
    blockers_release: asyncio.Event,
) -> None:
    """Assert target session is free, all 4 global slots are available, and source lease is 0."""
    deps_url = f"/api/sources/{source_id}/dependencies"
    assert (await client.get(deps_url)).json()["active"] == {}

    # Same-session buffered query succeeds.
    buf_resp = await client.post(
        "/api/query",
        json={"question": "after_early_disconnect_buffered", "session_id": target_session},
    )
    assert buf_resp.status_code == 200, buf_resp.text

    # Same-session SSE stream succeeds.
    sse_resp = await client.post(
        "/api/query/stream",
        json={"question": "after_early_disconnect_sse", "session_id": target_session},
    )
    assert sse_resp.status_code == 200, sse_resp.text
    events = [
        json.loads(line[5:])
        for line in sse_resp.text.splitlines()
        if line.startswith("data:")
    ]
    assert events[-1]["type"] == "finished", events

    # Verify all 4 global concurrency slots are truly available (no leaked active_streams slot).
    s2, s3, s4, s5, s6 = other_sessions
    blocker_tasks = [
        asyncio.create_task(
            client.post("/api/query", json={"question": f"blk_{idx}", "session_id": sid})
        )
        for idx, sid in [(2, s2), (3, s3), (4, s4), (5, s5)]
    ]
    try:
        for idx in (2, 3, 4, 5):
            await asyncio.wait_for(blocker_entered[f"blk_{idx}"].wait(), 5)
        assert (await client.get(deps_url)).json()["active"] == {"analysis": 4}
        fifth = await client.post(
            "/api/query", json={"question": "fifth_must_429", "session_id": s6}
        )
        assert fifth.status_code == 429, fifth.text
    finally:
        blockers_release.set()
        blocker_responses = await asyncio.gather(*blocker_tasks)
    assert [r.status_code for r in blocker_responses] == [200, 200, 200, 200]
    assert (await client.get(deps_url)).json()["active"] == {}

    # Same-session deletion succeeds.
    deleted = await client.delete(f"/api/conversations/{target_session}")
    assert deleted.status_code == 200, deleted.text
    assert deleted.json() == {"deleted": True}
    assert (await client.get(f"/api/conversations/{target_session}")).status_code == 404


@pytest.mark.asyncio
async def test_sse_early_disconnect_before_response_start_asgi_2_3(tmp_path: Path):
    """ASGI 2.3: client disconnects immediately after request body, before http.response.start."""
    history = HistoryStore(tmp_path / "history.db")
    source = SourceStore(tmp_path / "sources").import_file("metrics.csv", b"value\n1\n", "Src")
    s1, *others = _seed_sessions(history, source, 6)

    runner_calls: list[str] = []
    blocker_entered = {f"blk_{i}": asyncio.Event() for i in (2, 3, 4, 5)}
    blockers_release = asyncio.Event()

    async def stub_runner(question: str, **kwargs):
        runner_calls.append(question)
        if question in blocker_entered:
            blocker_entered[question].set()
            await blockers_release.wait()
        return {"messages": [{"role": "assistant", "content": [SimpleNamespace(type="text", text="ok")]}]}

    app = create_app(history.path, agent_runner=stub_runner)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        req_body = json.dumps({"question": "early_disc_before_start", "session_id": s1}).encode()
        sent_types: list[str] = []

        async def receive():
            nonlocal req_body
            if req_body is not None:
                b, req_body = req_body, None
                return {"type": "http.request", "body": b}
            return {"type": "http.disconnect"}

        async def send(msg):
            # Yield once as real ASGI transport I/O does before transmitting response.start,
            # so an already-disconnected client cancels stream_response before headers send.
            await asyncio.sleep(0)
            sent_types.append(msg["type"])

        await asyncio.wait_for(app(_make_sse_scope("2.3"), receive, send), 5)
        assert sent_types == []
        assert "early_disc_before_start" not in runner_calls

        await _assert_full_recovery_and_four_slots(
            client,
            source_id=source["id"],
            target_session=s1,
            other_sessions=others,
            blocker_entered=blocker_entered,
            blockers_release=blockers_release,
        )


@pytest.mark.asyncio
async def test_sse_early_disconnect_during_response_start_asgi_2_3(tmp_path: Path):
    """ASGI 2.3: client disconnects while http.response.start is being sent, before events() iterates."""
    history = HistoryStore(tmp_path / "history.db")
    source = SourceStore(tmp_path / "sources").import_file("metrics.csv", b"value\n1\n", "Src")
    s1, *others = _seed_sessions(history, source, 6)

    runner_calls: list[str] = []
    blocker_entered = {f"blk_{i}": asyncio.Event() for i in (2, 3, 4, 5)}
    blockers_release = asyncio.Event()

    async def stub_runner(question: str, **kwargs):
        runner_calls.append(question)
        if question in blocker_entered:
            blocker_entered[question].set()
            await blockers_release.wait()
        return {"messages": [{"role": "assistant", "content": [SimpleNamespace(type="text", text="ok")]}]}

    app = create_app(history.path, agent_runner=stub_runner)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        req_body = json.dumps({"question": "early_disc_23_start", "session_id": s1}).encode()
        trigger_disconnect = asyncio.Event()
        disconnect_delivered = asyncio.Event()
        sent_types: list[str] = []

        async def receive():
            nonlocal req_body
            if req_body is not None:
                b, req_body = req_body, None
                return {"type": "http.request", "body": b}
            await trigger_disconnect.wait()
            disconnect_delivered.set()
            return {"type": "http.disconnect"}

        async def send(msg):
            sent_types.append(msg["type"])
            if msg["type"] == "http.response.start":
                trigger_disconnect.set()
                await disconnect_delivered.wait()
                # Yield once so Starlette's listen_for_disconnect cancels the collapsing task group
                # before stream_response enters `async for chunk in self.body_iterator`.
                await asyncio.sleep(0)

        await asyncio.wait_for(app(_make_sse_scope("2.3"), receive, send), 5)
        assert sent_types == ["http.response.start"]
        assert "early_disc_23_start" not in runner_calls

        await _assert_full_recovery_and_four_slots(
            client,
            source_id=source["id"],
            target_session=s1,
            other_sessions=others,
            blocker_entered=blocker_entered,
            blockers_release=blockers_release,
        )


@pytest.mark.asyncio
async def test_sse_early_disconnect_during_response_start_asgi_2_4(tmp_path: Path):
    """ASGI 2.4: send() raises OSError on http.response.start (ClientDisconnect before events())."""
    history = HistoryStore(tmp_path / "history.db")
    source = SourceStore(tmp_path / "sources").import_file("metrics.csv", b"value\n1\n", "Src")
    s1, *others = _seed_sessions(history, source, 6)

    runner_calls: list[str] = []
    blocker_entered = {f"blk_{i}": asyncio.Event() for i in (2, 3, 4, 5)}
    blockers_release = asyncio.Event()

    async def stub_runner(question: str, **kwargs):
        runner_calls.append(question)
        if question in blocker_entered:
            blocker_entered[question].set()
            await blockers_release.wait()
        return {"messages": [{"role": "assistant", "content": [SimpleNamespace(type="text", text="ok")]}]}

    app = create_app(history.path, agent_runner=stub_runner)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        req_body = json.dumps({"question": "early_disc_24_start", "session_id": s1}).encode()
        sent_types: list[str] = []

        async def receive():
            nonlocal req_body
            if req_body is not None:
                b, req_body = req_body, None
                return {"type": "http.request", "body": b}
            return {"type": "http.disconnect"}

        async def send(msg):
            sent_types.append(msg["type"])
            if msg["type"] == "http.response.start":
                raise OSError("client disconnected before body")

        with pytest.raises(ClientDisconnect):
            await asyncio.wait_for(app(_make_sse_scope("2.4"), receive, send), 5)

        assert sent_types == ["http.response.start"]
        assert "early_disc_24_start" not in runner_calls

        await _assert_full_recovery_and_four_slots(
            client,
            source_id=source["id"],
            target_session=s1,
            other_sessions=others,
            blocker_entered=blocker_entered,
            blockers_release=blockers_release,
        )


@pytest.mark.asyncio
async def test_sse_early_disconnect_while_active_streams_lock_contended(tmp_path: Path, monkeypatch):
    """Deterministically prove release_unstarted() blocks on active_streams_lock and completes cleanup on release."""
    history = HistoryStore(tmp_path / "history.db")
    source = SourceStore(tmp_path / "sources").import_file("metrics.csv", b"value\n1\n", "Src")
    s1, _, *rest = _seed_sessions(history, source, 7)

    runner_calls: list[str] = []
    blocker_entered = {f"blk_{i}": asyncio.Event() for i in (2, 3, 4, 5)}
    blockers_release = asyncio.Event()

    async def stub_runner(question: str, **kwargs):
        runner_calls.append(question)
        if question in blocker_entered:
            blocker_entered[question].set()
            await blockers_release.wait()
        return {"messages": [{"role": "assistant", "content": [SimpleNamespace(type="text", text="ok")]}]}

    app, observed_lock = _create_app_with_observed_lock(
        monkeypatch, history.path, agent_runner=stub_runner
    )
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        req_body = json.dumps({"question": "early_disc_contended", "session_id": s1}).encode()
        s1_at_response_start = asyncio.Event()
        s1_trigger_disconnect = asyncio.Event()
        sent_types: list[str] = []

        async def receive():
            nonlocal req_body
            if req_body is not None:
                b, req_body = req_body, None
                return {"type": "http.request", "body": b}
            await s1_trigger_disconnect.wait()
            return {"type": "http.disconnect"}

        async def send(msg):
            sent_types.append(msg["type"])
            if msg["type"] == "http.response.start":
                s1_at_response_start.set()
                # Suspend on simulated response-header I/O until Starlette cancels on http.disconnect.
                await asyncio.Future()

        s1_stream = asyncio.create_task(app(_make_sse_scope("2.3"), receive, send))
        await asyncio.wait_for(s1_at_response_start.wait(), 5)

        # Hold the lock explicitly; query preparation no longer owns this critical section.
        async with observed_lock.hold():
            assert observed_lock.locked() is True
            assert not observed_lock.contended.is_set()

            # Trigger early disconnect and deterministically wait until release_unstarted() blocks on the lock.
            s1_trigger_disconnect.set()
            await asyncio.wait_for(observed_lock.contended.wait(), 5)
            stack_names = observed_lock.waiter_stacks[s1_stream]
            assert s1_stream in observed_lock.waiters
            assert "release_unstarted" in stack_names, stack_names
            assert "__call__" in stack_names, stack_names
            assert not s1_stream.done()
            assert sent_types == ["http.response.start"]
            assert "early_disc_contended" not in runner_calls

        await asyncio.wait_for(s1_stream, 5)
        assert s1_stream in observed_lock.acquired_after_wait
        assert observed_lock.cancelled_waiters == []
        assert observed_lock.waiters == []
        assert observed_lock.locked() is False
        assert "early_disc_contended" not in runner_calls

        await _assert_full_recovery_and_four_slots(
            client,
            source_id=source["id"],
            target_session=s1,
            other_sessions=rest,
            blocker_entered=blocker_entered,
            blockers_release=blockers_release,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("spec_version", ["2.3", "2.4"])
async def test_sse_early_disconnect_cancelled_while_waiting_cleanup_lock_still_releases(
    tmp_path: Path, monkeypatch, spec_version: str
):
    """Outer task cancellation while release_unstarted() waits on active_streams_lock triggers CancelledError fallback."""
    history = HistoryStore(tmp_path / "history.db")
    source = SourceStore(tmp_path / "sources").import_file("metrics.csv", b"value\n1\n", "Src")
    s1, _, s3, *others = _seed_sessions(history, source, 8)
    deps_url = f"/api/sources/{source['id']}/dependencies"

    runner_calls: list[str] = []
    s3_entered = asyncio.Event()
    s3_release = asyncio.Event()
    blocker_entered = {f"blk_{i}": asyncio.Event() for i in (2, 3, 4, 5)}
    blockers_release = asyncio.Event()

    async def stub_runner(question: str, **kwargs):
        runner_calls.append(question)
        if question == "concurrent_s3":
            s3_entered.set()
            await s3_release.wait()
        elif question in blocker_entered:
            blocker_entered[question].set()
            await blockers_release.wait()
        return {"messages": [{"role": "assistant", "content": [SimpleNamespace(type="text", text="ok")]}]}

    app, observed_lock = _create_app_with_observed_lock(
        monkeypatch, history.path, agent_runner=stub_runner
    )
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        # Keep an unrelated session (s3) actively running to prove s1 fallback cleanup never disrupts other tasks.
        s3_task = asyncio.create_task(
            client.post("/api/query", json={"question": "concurrent_s3", "session_id": s3})
        )
        try:
            await asyncio.wait_for(s3_entered.wait(), 5)
            assert (await client.get(deps_url)).json()["active"] == {"analysis": 1}
            assert (await client.delete(f"/api/conversations/{s3}")).status_code == 409

            req_body = json.dumps({"question": "early_disc_cancel_fallback", "session_id": s1}).encode()
            s1_at_response_start = asyncio.Event()
            s1_trigger_disconnect = asyncio.Event()
            sent_types: list[str] = []

            async def receive():
                nonlocal req_body
                if req_body is not None:
                    b, req_body = req_body, None
                    return {"type": "http.request", "body": b}
                await s1_trigger_disconnect.wait()
                return {"type": "http.disconnect"}

            async def send(msg):
                sent_types.append(msg["type"])
                if msg["type"] == "http.response.start":
                    s1_at_response_start.set()
                    if spec_version == "2.3":
                        await asyncio.Future()
                    else:
                        await s1_trigger_disconnect.wait()
                        raise OSError("client disconnected before body")

            s1_stream = asyncio.create_task(app(_make_sse_scope(spec_version), receive, send))
            await asyncio.wait_for(s1_at_response_start.wait(), 5)

            # Hold the lock explicitly; query preparation no longer owns this critical section.
            async with observed_lock.hold():
                assert observed_lock.locked() is True
                assert not observed_lock.contended.is_set()

                # Trigger early disconnect so _StreamResponse.__call__ enters release_unstarted() and blocks on the lock.
                s1_trigger_disconnect.set()
                await asyncio.wait_for(observed_lock.contended.wait(), 5)
                stack_names = observed_lock.waiter_stacks[s1_stream]
                assert s1_stream in observed_lock.waiters
                assert "release_unstarted" in stack_names, stack_names
                assert "__call__" in stack_names, stack_names
                assert sent_types == ["http.response.start"]

                # Cancel the outer response task while release_unstarted() is waiting on active_streams_lock.
                s1_stream.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(s1_stream, 5)

                # Prove the CancelledError fallback branch (not normal lock acquisition) executed cleanup.
                assert s1_stream in observed_lock.cancelled_waiters
                assert s1_stream not in observed_lock.acquired_after_wait
                assert observed_lock.waiters == []
                assert observed_lock.locked() is True
                assert "early_disc_cancel_fallback" not in runner_calls

            # Concurrent session s3 remains intact and protected, while s1 is already free to serve new requests.
            assert not s3_task.done()
            assert (await client.get(deps_url)).json()["active"] == {"analysis": 1}
            assert (await client.delete(f"/api/conversations/{s3}")).status_code == 409
            s1_while_s3 = await client.post(
                "/api/query", json={"question": "s1_ok_while_s3_running", "session_id": s1}
            )
            assert s1_while_s3.status_code == 200, s1_while_s3.text
        finally:
            s3_release.set()
            s3_resp = await asyncio.wait_for(s3_task, 5)

        assert s3_resp.status_code == 200, s3_resp.text
        assert (await client.get(deps_url)).json()["active"] == {}
        assert "early_disc_cancel_fallback" not in runner_calls

        await _assert_full_recovery_and_four_slots(
            client,
            source_id=source["id"],
            target_session=s1,
            other_sessions=others,
            blocker_entered=blocker_entered,
            blockers_release=blockers_release,
        )


@pytest.mark.asyncio
async def test_sse_normal_completion_cancel_exception_and_saving_disconnect_unchanged(tmp_path: Path, monkeypatch):
    """Verify normal completion, active cancellation, agent exception, and saving-phase disconnect do not regress."""
    history = HistoryStore(tmp_path / "history.db")
    source = SourceStore(tmp_path / "sources").import_file("metrics.csv", b"value\n1\n", "Src")
    s1, s2, s3 = _seed_sessions(history, source, 3)
    deps_url = f"/api/sources/{source['id']}/dependencies"

    cancel_entered = asyncio.Event()
    cancel_exited = asyncio.Event()
    saving_entered = asyncio.Event()
    loop = asyncio.get_running_loop()
    orig_append = HistoryStore.append

    def observe_append(self, session_id, revision, question, *args, **kwargs):
        if question == "save_phase_disconnect":
            loop.call_soon_threadsafe(saving_entered.set)
        return orig_append(self, session_id, revision, question, *args, **kwargs)

    monkeypatch.setattr(HistoryStore, "append", observe_append)

    async def stub_runner(question: str, **kwargs):
        emit = kwargs.get("event_sink")
        if question == "normal_sse":
            emit({"type": "model_start"})
            emit({"type": "delta", "text": "正常结果"})
            emit({"type": "model_end", "duration_ms": 5, "usage": None, "mode": "stream", "has_tools": False})
            return {"messages": [{"role": "assistant", "content": [SimpleNamespace(type="text", text="正常结果")]}]}
        if question == "cancel_sse":
            cancel_entered.set()
            try:
                await asyncio.Future()
            finally:
                cancel_exited.set()
        if question == "error_sse":
            raise RuntimeError("private-provider-error")
        return {"messages": [{"role": "assistant", "content": [SimpleNamespace(type="text", text="保存完成")]}]}

    app = create_app(history.path, agent_runner=stub_runner)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://localhost"
    ) as client:
        # 1. Normal SSE completion
        normal = await client.post("/api/query/stream", json={"question": "normal_sse", "session_id": s1})
        assert normal.status_code == 200, normal.text
        normal_events = [json.loads(l[5:]) for l in normal.text.splitlines() if l.startswith("data:")]
        assert [e["type"] for e in normal_events] == ["started", "model_start", "delta", "model_end", "finished"]
        assert (await client.get(deps_url)).json()["active"] == {}
        normal_run_id = normal_events[0]["run_id"]
        assert (await client.get(f"/api/query/stream/{normal_run_id}/result")).json()["status"] == "completed"

        # 2. Active cancellation via /cancel
        started_q = asyncio.Queue()
        cancel_events: list[dict] = []
        cancel_body = json.dumps({"question": "cancel_sse", "session_id": s2}).encode()

        async def receive_cancel():
            nonlocal cancel_body
            if cancel_body is not None:
                b, cancel_body = cancel_body, None
                return {"type": "http.request", "body": b}
            await asyncio.Future()

        async def send_cancel(msg):
            body = msg.get("body", b"")
            if body.startswith(b"data: "):
                ev = json.loads(body[6:])
                cancel_events.append(ev)
                if ev["type"] == "started":
                    started_q.put_nowait(ev["run_id"])

        cancel_stream = asyncio.create_task(app(_make_sse_scope("2.3"), receive_cancel, send_cancel))
        cancel_run_id = await asyncio.wait_for(started_q.get(), 5)
        await asyncio.wait_for(cancel_entered.wait(), 5)
        cancel_resp = await client.post(f"/api/query/stream/{cancel_run_id}/cancel", json={})
        assert cancel_resp.status_code == 200 and cancel_resp.json() == {"stopped": True}
        await asyncio.wait_for(cancel_stream, 5)
        await asyncio.wait_for(cancel_exited.wait(), 5)
        assert cancel_events[-1]["type"] == "cancelled"
        assert (await client.get(deps_url)).json()["active"] == {}
        assert (await client.post("/api/query", json={"question": "after_cancel", "session_id": s2})).status_code == 200

        # 3. Agent exception in SSE
        err_resp = await client.post("/api/query/stream", json={"question": "error_sse", "session_id": s2})
        assert err_resp.status_code == 200, err_resp.text
        err_events = [json.loads(l[5:]) for l in err_resp.text.splitlines() if l.startswith("data:")]
        assert [e["type"] for e in err_events] == ["started", "error"]
        assert "private-provider-error" not in err_resp.text
        assert (await client.get(deps_url)).json()["active"] == {}
        assert (await client.post("/api/query", json={"question": "after_error", "session_id": s2})).status_code == 200

        # 4. Saving-phase disconnect: once work() Task is created and saving, response exit MUST NOT prematurely pop registration.
        save_started_q = asyncio.Queue()
        save_disconnect = asyncio.Event()
        save_body = json.dumps({"question": "save_phase_disconnect", "session_id": s3}).encode()

        async def receive_save():
            nonlocal save_body
            if save_body is not None:
                b, save_body = save_body, None
                return {"type": "http.request", "body": b}
            await save_disconnect.wait()
            return {"type": "http.disconnect"}

        async def send_save(msg):
            body = msg.get("body", b"")
            if body.startswith(b"data: "):
                ev = json.loads(body[6:])
                if ev["type"] == "started":
                    save_started_q.put_nowait(ev["run_id"])

        with closing(sqlite3.connect(history.path)) as blocker:
            blocker.execute("BEGIN IMMEDIATE")
            save_stream = asyncio.create_task(app(_make_sse_scope("2.3"), receive_save, send_save))
            try:
                save_run_id = await asyncio.wait_for(save_started_q.get(), 5)
                await asyncio.wait_for(saving_entered.wait(), 5)
                save_disconnect.set()
                await asyncio.wait_for(save_stream, 5)
                # Response exited, but background work() is still saving -> MUST remain registered & leased!
                assert (await client.get(f"/api/query/stream/{save_run_id}/result")).json() == {"status": "running"}
                assert (await client.get(deps_url)).json()["active"] == {"analysis": 1}
                assert (await client.post("/api/query", json={"question": "conflict", "session_id": s3})).status_code == 409
                assert (await client.delete(f"/api/conversations/{s3}")).status_code == 409
            finally:
                blocker.rollback()

        for _ in range(200):
            if (await client.get(deps_url)).json()["active_total"] == 0:
                break
            await asyncio.sleep(0.01)
        assert (await client.get(deps_url)).json()["active"] == {}
        assert (await client.get(f"/api/query/stream/{save_run_id}/result")).json()["status"] == "completed"
        assert (await client.delete(f"/api/conversations/{s3}")).status_code == 200
