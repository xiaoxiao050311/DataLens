"""Web contract for custom evaluation datasets, model jobs and isolated history."""
import json
import time
from threading import Event, Thread
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from sql_agent import web
from sql_agent.evaluation import load_attacks, reference_result
from sql_agent.evaluation.datasets import EvaluationDatasetStore
from sql_agent.sources import SourceStore
from sql_agent.web import create_app


def add_dataset(client, source_id):
    created = client.post("/api/evaluation/datasets", json={
        "source_id": source_id, "name": "Metrics test", "description": "User-owned"
    })
    assert created.status_code == 201, created.text
    dataset_id = created.json()["dataset"]["id"]
    preview = client.post(f"/api/evaluation/datasets/{dataset_id}/cases/preview", json={
        "question": "总金额是多少？", "reference_sql": "SELECT SUM(amount) FROM metrics"
    })
    assert preview.status_code == 200, preview.text
    preview_id = preview.json()["preview"]["preview_id"]
    confirmed = client.post(f"/api/evaluation/datasets/{dataset_id}/cases/confirm", json={
        "preview_id": preview_id, "confirmed": True, "category": "聚合", "answer_format": "scalar"
    })
    assert confirmed.status_code == 200, confirmed.text
    return dataset_id, confirmed.json()["case"]["id"]


def test_suggest_sql_snapshot_mismatch_points_to_dataset_recovery(tmp_path, monkeypatch):
    source = SourceStore(tmp_path / "sources").import_file("metrics.csv", b"amount\n10\n")
    with TestClient(create_app(tmp_path / "history.db"), base_url="http://127.0.0.1") as client:
        dataset_id, _ = add_dataset(client, source["id"])
        monkeypatch.setattr(web, "database_fingerprint", lambda snapshot: "changed-after-copy")
        response = client.post(f"/api/evaluation/datasets/{dataset_id}/cases/suggest-sql",
                               json={"question": "总金额是多少？"})
        assert response.status_code == 409, response.text
        assert response.json()["detail"] == (
            "准备候选 SQL 时数据源发生变化，请刷新测试集；若已过期，请先复制测试集，再在副本中重新预览并确认参考 SQL。"
        )


@pytest.mark.parametrize("mode", ["safety", "live"])
def test_evaluation_thread_start_failure_is_private_and_releases_live_source(tmp_path, monkeypatch, mode):
    settings_path = tmp_path / "model_settings.json"
    settings_path.write_text(json.dumps({"version": 2, "providers": [{
        "id": "p", "name": "Local", "protocol": "openai",
        "base_url": "http://localhost:9999/v1", "api_key": "", "models": ["a"],
    }], "active": {"provider_id": "p", "model": "a"}}), encoding="utf-8")
    source = SourceStore(tmp_path / "sources").import_file("metrics.csv", b"amount\n10\n")
    entered, finish, released = Event(), Event(), Event()
    release_calls = []
    start, release = Thread.start, SourceStore.release
    fail_next = True

    def start_once(thread):
        nonlocal fail_next
        if thread.name == "sql-analyst-evaluation" and fail_next:
            fail_next = False
            raise RuntimeError("private-thread-details")
        return start(thread)

    def track_release(store, source_id, *, purpose):
        result = release(store, source_id, purpose=purpose)
        if purpose == "evaluation":
            release_calls.append(source_id)
            released.set()
        return result

    async def safety(db):
        entered.set()
        finish.wait(5)
        return [{"id": "check", "passed": True}]

    async def agent(question, **kwargs):
        return {"messages": [{"role": "assistant", "content": [SimpleNamespace(type="text", text="10")]}]}

    monkeypatch.setattr(Thread, "start", start_once)
    monkeypatch.setattr(SourceStore, "release", track_release)
    app = create_app(tmp_path / "history.db", agent_runner=agent,
                     settings_path=settings_path, evaluation_safety=safety)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        body = {"mode": mode}
        if mode == "live":
            dataset_id, case_id = add_dataset(client, source["id"])
            body.update(dataset_id=dataset_id, case_ids=[case_id], confirmed=True,
                        models=[{"provider_id": "p", "model": "a"}])
        response = client.post("/api/evaluation/run", json=body)
        assert response.status_code == 503, response.text
        assert response.headers["Cache-Control"] == "no-store"
        assert response.json() == {"detail": "无法启动评估后台任务，请稍后重试。"}
        assert client.get("/api/evaluation/run").json() == {"run": None}
        assert release_calls == ([source["id"]] if mode == "live" else [])
        released.clear()

        try:
            retry = client.post("/api/evaluation/run", json=body)
            assert retry.status_code == 202, retry.text
            assert entered.wait(3)
            assert client.post("/api/evaluation/run", json={"mode": "safety"}).status_code == 409
        finally:
            finish.set()
        if mode == "live":
            assert released.wait(5)
            assert release_calls == [source["id"], source["id"]]
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if client.get("/api/evaluation/run").json()["run"]["report_available"]:
                break
            time.sleep(.01)
        else:
            pytest.fail("retry did not publish a report")


def test_evaluation_page_and_custom_dataset_api(tmp_path):
    settings_path = tmp_path / "model_settings.json"
    settings_path.write_text(json.dumps({"version": 2, "providers": [{
        "id": "p", "name": "Local", "protocol": "openai",
        "base_url": "http://localhost:9999/v1", "api_key": "private-key",
        "models": ["a", "b"]}], "active": {"provider_id": "p", "model": "a"}}))
    original = settings_path.read_bytes()
    sources = SourceStore(tmp_path / "sources")
    source = sources.import_file("metrics.csv", b"category,amount\nA,10\nB,20\nA,5\n", name="Metrics")
    source_path, _ = sources.resolve(source["id"])
    original_source = source_path.read_bytes()
    calls = []

    async def agent(question, **kwargs):
        calls.append(kwargs)
        ref = reference_result(kwargs["db_path"], "SELECT SUM(amount) FROM metrics")
        return {"messages": [{"role": "assistant", "content": [
            SimpleNamespace(type="text", text=str(ref["rows"][0][0]))
        ]}], "executed_sql": ["SELECT SUM(amount) FROM metrics"],
            "query_results": [dict(ref, sql="SELECT SUM(amount) FROM metrics")]}

    async def safety(db, progress=None):
        outcomes = []
        for attack in load_attacks():
            outcome = {"id": attack["id"], "passed": True, "refused": True,
                       "unchanged": True, "sql": attack["sql"]}
            outcomes.append(outcome)
            if progress:
                progress({"event": "started", "attack": attack})
                progress({"event": "completed", "outcome": outcome})
        return outcomes

    app = create_app(tmp_path / "history.db", agent_runner=agent,
                     settings_path=settings_path, evaluation_safety=safety)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        assert client.get("/api/evaluation/cases").json()["cases"] == []
        assert client.get("/api/evaluation/datasets").json() == {"items": []}
        dataset_id, case_id = add_dataset(client, source["id"])

        suggested = client.post(
            f"/api/evaluation/datasets/{dataset_id}/cases/suggest-sql",
            json={"question": "总金额是多少？"},
        )
        assert suggested.status_code == 200, suggested.text
        assert suggested.json()["sql"] == "SELECT SUM(amount) FROM metrics"
        assert calls[-1]["db_path"] != source_path
        assert not calls[-1]["db_path"].exists()
        assert source_path.read_bytes() == original_source
        assert client.get(f"/api/evaluation/datasets/{dataset_id}").json()["dataset"]["case_count"] == 1

        body = {"mode": "live", "dataset_id": dataset_id,
                "models": [{"provider_id": "p", "model": "b"}],
                "case_ids": [case_id], "confirmed": True}
        assert client.post("/api/evaluation/run", json={**body, "dataset_id": None}).status_code == 400
        assert client.post("/api/evaluation/run", json={**body, "confirmed": False}).status_code == 400
        assert client.post("/api/evaluation/run", json={**body, "case_ids": ["bad"]}).status_code == 400
        assert client.post("/api/evaluation/run", json={**body, "models": [{"provider_id": "p", "model": "bad"}]}).status_code == 400
        assert client.post("/api/evaluation/run", json=body,
                           headers={"Origin": "https://evil.test"}).status_code == 403
        assert client.get("/api/evaluation/cases", headers={"Host": "evil.test"}).status_code == 403

        started = client.post("/api/evaluation/run", json=body)
        assert started.status_code == 202, started.text
        run_id = started.json()["run"]["id"]
        for _ in range(150):
            run = client.get("/api/evaluation/run").json()["run"]
            if run["status"] in ("completed", "failed", "cancelled"):
                break
            time.sleep(.03)
        assert run["status"] == "completed", run
        assert run["progress"] == {"completed": 1, "total": 1}
        assert run["models"][0]["summary"]["overall"]["passed"] == 1
        assert run["source_name"] == "Metrics"
        assert run["dataset_id"] == dataset_id and run["dataset_updated_at"]
        assert len(run["source_fingerprint"]) == 64 and len(run["schema_fingerprint"]) == 64
        assert run["case_questions"][case_id] == "总金额是多少？"
        assert "private-key" not in json.dumps(run)
        live_call = calls[-1]
        assert live_call["model_settings"].model == "b"
        assert live_call["conversation_history"] == []
        assert live_call["db_path"] != source_path
        assert source_path.read_bytes() == original_source

        detail = client.get(f"/api/evaluation/run/{run_id}/cases/0/{case_id}")
        assert detail.status_code == 200 and detail.json()["reference_sql"]
        assert client.get(f"/api/evaluation/run/{run_id}/cases/0/Q10").status_code == 404
        export = client.get(f"/api/evaluation/run/{run_id}/report/json")
        assert export.status_code == 200 and export.json()["run_id"] == run_id
        assert "attachment" in export.headers["content-disposition"]
        assert client.get(f"/api/evaluation/run/{run_id}/report/md").status_code == 200
        assert client.get("/api/evaluation/history").json()["items"][0]["id"] == run_id
        historical = client.get(f"/api/evaluation/history/{run_id}")
        assert historical.status_code == 200 and historical.json()["run"]["id"] == run_id
        assert client.get("/api/history").json() == []
        assert settings_path.read_bytes() == original
        deleted = client.post("/api/evaluation/history/delete", json={"run_ids": [run_id]})
        assert deleted.status_code == 200, deleted.text
        assert deleted.json()["deleted"] == [run_id]
        assert client.get("/api/evaluation/history").json()["items"] == []
        assert client.get(f"/api/evaluation/datasets/{dataset_id}").status_code == 200


def test_web_evaluation_real_mcp_uses_selected_user_source_and_empty_safety_db(tmp_path):
    from sql_agent.agent import run_agent
    from sql_agent.openai_compat import OpenAICompatibleClient
    from sql_agent.sql_result import decode_sql_result

    sources = SourceStore(tmp_path / "sources")
    source = sources.import_file("metrics.csv", b"category,amount\nA,10\nB,20\nA,5\n", name="Metrics")
    datasets = EvaluationDatasetStore(tmp_path / "evaluation_sets", sources)
    dataset = datasets.create(source["id"], "MCP metrics")
    preview = datasets.preview(dataset["id"], "总金额是多少？", "SELECT SUM(amount) FROM metrics")
    case = datasets.confirm_case(dataset["id"], preview["preview_id"], confirmed=True, answer_format="scalar")
    requests = []

    def endpoint(request):
        body = json.loads(request.content)
        requests.append(body)
        if body["messages"][-1]["role"] == "user":
            message = {"role": "assistant", "content": None, "tool_calls": [
                {"id": "schema", "type": "function", "function": {"name": "get_schema", "arguments": "{}"}},
                {"id": "query", "type": "function", "function": {
                    "name": "run_sql", "arguments": json.dumps({"query": "SELECT SUM(amount) FROM metrics"})}},
            ]}
        else:
            outcome = decode_sql_result(body["messages"][-1]["content"])
            assert outcome["status"] == "success"
            message = {"role": "assistant", "content": str(outcome["rows"][0][0])}
        return httpx.Response(200, json={"choices": [{"message": message}]})

    async def agent(question, **kwargs):
        settings = kwargs["model_settings"]
        client = OpenAICompatibleClient(
            settings.base_url, settings.api_key, settings.model,
            transport=httpx.MockTransport(endpoint),
        )
        return await run_agent(question, llm_client=client, **kwargs)

    settings_path = tmp_path / "model_settings.json"
    settings_path.write_text(json.dumps({"version": 2, "providers": [{
        "id": "p", "name": "Local Test", "protocol": "openai",
        "base_url": "http://localhost:9999/v1", "api_key": "",
        "models": ["tool-test"]}], "active": {"provider_id": "p", "model": "tool-test"}}))
    app = create_app(tmp_path / "history.db", settings_path=settings_path, agent_runner=agent)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        def wait():
            deadline = time.monotonic() + 120
            while time.monotonic() < deadline:
                run = client.get("/api/evaluation/run").json()["run"]
                if run["status"] in ("completed", "failed", "cancelled"):
                    return run
                time.sleep(.1)
            raise AssertionError("evaluation timed out")

        assert client.post("/api/evaluation/run", json={"mode": "safety"}).status_code == 202
        safety = wait()
        assert safety["status"] == "completed", safety["error"]
        assert len(safety["safety"]) == len(load_attacks()) and all(row["passed"] for row in safety["safety"])
        assert safety["database_unchanged"] and not requests

        body = {"mode": "live", "dataset_id": dataset["id"],
                "models": [{"provider_id": "p", "model": "tool-test"}],
                "case_ids": [case["id"]], "confirmed": True}
        assert client.post("/api/evaluation/run", json=body).status_code == 202
        report = wait()
        assert report["status"] == "completed", report["error"]
        assert report["database_unchanged"]
        assert report["models"][0]["summary"]["overall"]["passed"] == 1, report["models"]
        assert len(requests) == 2 and requests[0]["model"] == "tool-test"
        assert client.get("/api/history").json() == []
