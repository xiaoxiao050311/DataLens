"""E7: destructive lifecycle, retained evidence and active-task exclusion."""
import json
import time
import asyncio
from threading import Event
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

from fastapi.testclient import TestClient
from datalens.evaluation import load_attacks, reference_result
from datalens.web import create_app


def test_source_delete_retains_history_and_blocks_active_tasks(tmp_path):
    settings = tmp_path / "model_settings.json"
    settings.write_text(json.dumps({"version": 2, "providers": [{
        "id": "p", "name": "Local", "protocol": "openai",
        "base_url": "http://localhost:9999/v1", "api_key": "stub",
        "models": ["a"]}], "active": {"provider_id": "p", "model": "a"}}))
    entered, finish = Event(), Event()
    hold = False

    async def runner(question, **kwargs):
        if hold:
            entered.set()
            assert await asyncio.to_thread(finish.wait, 10)
        sql = "SELECT SUM(amount) FROM metrics"
        result = reference_result(kwargs["db_path"], sql)
        return {"messages": [{"role": "assistant", "content": [
            SimpleNamespace(type="text", text="11")
        ]}], "executed_sql": [sql], "query_results": [dict(result, sql=sql)]}

    async def safety(db):
        return [{"id": a["id"], "passed": True, "refused": True,
                 "unchanged": True, "sql": a["sql"]} for a in load_attacks()]

    app = create_app(tmp_path / "history.db", agent_runner=runner,
                     settings_path=settings, evaluation_safety=safety)
    with TestClient(app, base_url="http://127.0.0.1") as c:
        headers = {"Content-Type": "application/octet-stream"}
        source = c.post("/api/sources/import?filename=metrics.csv",
                        content=b"amount\n4\n7", headers=headers).json()
        other = c.post("/api/sources/import?filename=other.csv",
                       content=b"value\n9", headers=headers).json()
        sid = source["id"]
        url = "/api/sources/" + sid
        confirm = {"confirmed": True}
        turn = c.post("/api/query", json={"question": "sum", "source_id": sid}).json()
        session = turn["session_id"]
        dataset = c.post("/api/evaluation/datasets",
                         json={"source_id": sid, "name": "test"}).json()["dataset"]
        ds_url = "/api/evaluation/datasets/" + dataset["id"]
        body = {"question": "sum", "reference_sql": "SELECT SUM(amount) FROM metrics"}
        preview = c.post(ds_url + "/cases/preview", json=body).json()["preview"]
        case = c.post(ds_url + "/cases/confirm", json={
            "preview_id": preview["preview_id"], "business_reviewed": True, "confirmed": True,
            "answer_format": "scalar"}).json()["case"]
        pending = c.post(ds_url + "/cases/preview", json=body).json()["preview"]

        # Both synchronous analysis and evaluation must retain a source lease.
        hold = True
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(c.post, "/api/query", json={"question": "again", "session_id": session})
            try:
                assert entered.wait(5)
                deps = c.get(url + "/dependencies").json()
                assert deps["active"]["analysis"] == 1 and not deps["can_delete"]
                assert c.request("DELETE", url, json=confirm).status_code == 409
            finally:
                finish.set()
            assert future.result(timeout=10).status_code == 200
        entered.clear()
        finish.clear()
        run_body = {"mode": "live", "dataset_id": dataset["id"],
                    "models": [{"provider_id": "p", "model": "a"}],
                    "case_ids": [case["id"]], "confirmed": True}
        started = c.post("/api/evaluation/run", json=run_body)
        assert started.status_code == 202, started.text
        rid = started.json()["run"]["id"]
        try:
            assert entered.wait(5)
            assert c.get(url + "/dependencies").json()["active"]["evaluation"] == 1
            assert c.request("DELETE", url, json=confirm).status_code == 409
        finally:
            finish.set()
        for _ in range(200):
            run = c.get("/api/evaluation/run").json()["run"]
            if run["status"] == "completed" and c.get(url + "/dependencies").json()["can_delete"]:
                break
            time.sleep(.025)
        assert run["status"] == "completed", run
        deps = c.get(url + "/dependencies").json()
        assert deps["can_delete"]
        assert deps["references"]["conversations"] == {"conversations": 1, "turns": 2}
        assert deps["references"]["evaluation_datasets"]["count"] == 1
        assert deps["references"]["evaluation_reports"]["count"] == 1
        assert c.request("DELETE", url, json={"confirmed": False}).status_code == 400
        assert c.request("DELETE", url, json=confirm, headers={"Origin": "https://evil.invalid"}).status_code == 403
        assert c.put(url, json={"archived": True}).status_code == 200
        response = c.request("DELETE", url, json=confirm)
        assert response.status_code == 200, response.text
        assert response.json()["deleted"] is True
        assert not (tmp_path / "sources" / sid).exists()
        assert [s["id"] for s in c.get("/api/sources").json()] == [other["id"]]
        assert c.get(url).status_code == 410
        assert c.request("DELETE", url, json=confirm).status_code == 410
        assert c.get("/api/conversations/" + session).json()["source_deleted"] is True
        assert c.get("/api/conversations/" + session).json()["turn_count"] == 2
        assert c.post("/api/query", json={"question": "again", "session_id": session}).status_code == 410
        assert c.post("/api/query/stream", json={"question": "again", "session_id": session}).status_code == 410
        assert c.get(f"/api/conversations/{session}/turns/{turn['id']}/export/md").status_code == 200
        retained = c.get(ds_url).json()["dataset"]
        assert retained["source_deleted"] and not retained["source_available"]
        assert retained["cases"][0]["expected_result"]["rows"] == [[11]]
        assert c.post(ds_url + "/duplicate", json={}).status_code == 400
        assert c.post(ds_url + "/cases/preview", json=body).status_code == 400
        assert c.post(ds_url + "/cases/confirm", json={
            "preview_id": pending["preview_id"], "business_reviewed": True, "confirmed": True}).status_code == 400
        assert c.post("/api/evaluation/run", json=run_body).status_code == 400
        assert c.get(f"/api/evaluation/run/{rid}/report/json").status_code == 200
        assert c.get(f"/api/evaluation/run/{rid}/report/md").status_code == 200

    with TestClient(create_app(tmp_path / "history.db"), base_url="http://127.0.0.1") as c:
        assert c.get(url).status_code == 410
        assert c.get("/api/conversations/" + session).json()["source_deleted"]
        assert c.get(ds_url).json()["dataset"]["source_deleted"]
        assert c.get(f"/api/evaluation/history/{rid}").status_code == 200
        assert c.delete(ds_url).status_code == 200
        assert c.get(f"/api/evaluation/history/{rid}").status_code == 200
