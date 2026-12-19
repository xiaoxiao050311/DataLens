import json

import pytest
from fastapi.testclient import TestClient

from datalens.evaluation import datasets
from datalens.sources import SourceStore
from datalens.web import create_app


def test_v3_contract_rejects_unsupported_fields_without_echo_and_preflights_corruption(tmp_path):
    sources = SourceStore(tmp_path / "sources")
    source = sources.import_file("metrics.csv", b"amount\n10\n")
    store = datasets.EvaluationDatasetStore(tmp_path / "evaluation_sets", sources)
    did = store.create(source["id"], "V3 fixture")["id"]
    prefix = f"/api/evaluation/datasets/{did}/cases"
    question = "核对金额"
    check = {"id": "f" * 32, "sql": "SELECT amount FROM metrics", "label": "总额"}
    calls = []

    async def runner(*args, **kwargs):
        calls.append(True)
        raise AssertionError("bad configuration reached runner")

    with TestClient(create_app(tmp_path / "history.db", agent_runner=runner), base_url="http://127.0.0.1") as client:
        for change in ({"scoring_version": "3"}, {"scoring_version": 3, "checks": [{**check, "weight": "no-echo"}]}):
            response = client.post(prefix + "/preview", json={"question": question, "checks": [check], **change})
            assert response.status_code == 422
            assert response.json() == {"detail": "评估请求格式不正确，请检查输入。"}
            assert response.headers["Cache-Control"] == "no-store"
        response = client.post(prefix + "/preview", json={
            "question": question, "answer_format": "table", "checks": [{**check, "field_scope": {"untrusted": True}}],
        })
        preview = response.json()["preview"]
        assert "field_scope" not in preview["checks"][0]
        response = client.post(prefix + "/confirm", json={"preview_id": preview["preview_id"], "business_reviewed": True, "confirmed": True})
        assert response.status_code == 200
        cid = response.json()["case"]["id"]
        launch = {"dataset_id": did, "case_ids": [cid], "confirmed": True}
        response = client.post("/api/evaluation/run", json={**launch, "scoring_version": 2})
        assert response.status_code == 422 and response.headers["Cache-Control"] == "no-store"
        saved = store._read(did)
        del saved["cases"][0]["reference_checks"][0]["expected_result"]
        store._write(saved)
        response = client.post("/api/evaluation/run", json=launch)
        assert response.status_code == 400 and "参考结果" in response.json()["detail"]
        assert check["sql"] not in response.text
        assert client.get("/api/evaluation/run").json()["run"] is None
        assert calls == []


def test_custom_evaluation_dataset_api_contract(tmp_path):
    sources = SourceStore(tmp_path / "sources")
    source = sources.import_file(
        "metrics.csv",
        b"category,amount\nA,10\nB,20\nA,5\n",
        name="Metrics",
    )
    app = create_app(tmp_path / "history.db")
    with TestClient(app, base_url="http://127.0.0.1") as client:
        assert client.get("/api/evaluation/datasets").json() == {"items": []}

        created = client.post("/api/evaluation/datasets", json={
            "source_id": source["id"], "name": "指标测试", "description": "用户自定义"
        })
        assert created.status_code == 201, created.text
        dataset_id = created.json()["dataset"]["id"]

        preview = client.post(f"/api/evaluation/datasets/{dataset_id}/cases/preview", json={
            "question": "按类别统计金额总和",
            "reference_sql": "SELECT category, SUM(amount) AS total FROM metrics GROUP BY category ORDER BY category",
        })
        assert preview.status_code == 200, preview.text
        preview_body = preview.json()["preview"]
        assert preview_body["expected_result"]["rows"] == [["A", 15], ["B", 20]]

        unconfirmed = client.post(f"/api/evaluation/datasets/{dataset_id}/cases/confirm", json={
            "preview_id": preview_body["preview_id"], "confirmed": False
        })
        assert unconfirmed.status_code == 400

        confirmed = client.post(f"/api/evaluation/datasets/{dataset_id}/cases/confirm", json={
            "preview_id": preview_body["preview_id"], "business_reviewed": True, "confirmed": True,
            "category": "聚合", "answer_format": "table"
        })
        assert confirmed.status_code == 200, confirmed.text
        confirmed_case = confirmed.json()["case"]
        assert confirmed_case["scoring_version"] == 3
        case_id = confirmed_case["id"]
        revision = confirmed_case["revision"]

        free_case = client.post(f"/api/evaluation/datasets/{dataset_id}/cases", json={
            "question": "概括数据结构"
        })
        assert free_case.status_code == 400
        assert "单值或表格" in free_case.json()["detail"]

        detail = client.get(f"/api/evaluation/datasets/{dataset_id}").json()["dataset"]
        assert len(detail["cases"]) == 1
        assert detail["source_id"] == source["id"]

        updated = client.put(f"/api/evaluation/datasets/{dataset_id}/cases/{case_id}", json={
            "question": "按类别统计金额", "expected_revision": revision,
        })
        assert updated.status_code == 400
        assert "重新预览" in updated.json()["detail"]
        revised = client.post(f"/api/evaluation/datasets/{dataset_id}/cases/preview", json={
            "question": "按类别统计金额", "reference_sql": preview_body["reference_sql"],
            "case_id": case_id, "expected_revision": revision,
        }).json()["preview"]
        updated = client.post(f"/api/evaluation/datasets/{dataset_id}/cases/confirm", json={
            "preview_id": revised["preview_id"], "case_id": case_id, "business_reviewed": True, "confirmed": True,
            "answer_format": "table", "expected_revision": revision,
        })
        assert updated.status_code == 200
        assert updated.json()["case"]["question"] == "按类别统计金额"
        revision = updated.json()["case"]["revision"]

        unsafe = client.post(f"/api/evaluation/datasets/{dataset_id}/cases/preview", json={
            "question": "尝试写入", "reference_sql": "DELETE FROM metrics"
        })
        assert unsafe.status_code == 400

        assert client.delete(
            f"/api/evaluation/datasets/{dataset_id}/cases/{case_id}?expected_revision={revision}"
        ).json() == {"deleted": True}
        renamed = client.put(f"/api/evaluation/datasets/{dataset_id}", json={
            "name": "更新后的测试集"
        })
        assert renamed.status_code == 200
        assert renamed.json()["dataset"]["description"] == "用户自定义"
        copied = client.post(f"/api/evaluation/datasets/{dataset_id}/duplicate", json={})
        assert copied.status_code == 201
        assert copied.json()["dataset"]["description"] == "用户自定义"
        assert client.delete(f"/api/evaluation/datasets/{dataset_id}").json() == {"deleted": True}
        assert client.get(f"/api/evaluation/datasets/{dataset_id}").status_code == 404



@pytest.mark.parametrize("elapsed", [0, 15 * 60 + 1], ids=["valid-preview", "expired-preview"])
def test_duplicate_dataset_endpoint_resets_stale_reference_baselines(tmp_path, monkeypatch, elapsed):
    sources = SourceStore(tmp_path / "sources")
    source = sources.import_file("metrics.csv", b"category,amount\nA,10\nB,20\n", name="Metrics")
    app = create_app(tmp_path / "history.db")
    with TestClient(app, base_url="http://127.0.0.1") as client:
        created = client.post("/api/evaluation/datasets", json={
            "source_id": source["id"], "name": "Original"
        }).json()["dataset"]
        preview = client.post(f"/api/evaluation/datasets/{created['id']}/cases/preview", json={
            "question": "总金额", "reference_sql": "SELECT SUM(amount) FROM metrics"
        }).json()["preview"]
        case = client.post(f"/api/evaluation/datasets/{created['id']}/cases/confirm", json={
            "preview_id": preview["preview_id"], "business_reviewed": True, "confirmed": True, "answer_format": "scalar"
        }).json()["case"]
        cases_url = f"/api/evaluation/datasets/{created['id']}/cases"
        preview_body = {"question": "总金额", "reference_sql": "SELECT SUM(amount) FROM metrics"}
        pending = client.post(f"{cases_url}/preview", json=preview_body).json()["preview"]

        db_path, _ = sources.resolve(source["id"])
        import sqlite3
        with sqlite3.connect(db_path) as db:
            db.execute("UPDATE metrics SET amount=amount+1")
        now = datasets.time.time() + elapsed
        monkeypatch.setattr(datasets.time, "time", lambda: now)
        for url, body in (
            (f"{cases_url}/preview", preview_body),
            (f"{cases_url}/confirm", {"preview_id": pending["preview_id"], "business_reviewed": True, "confirmed": True}),
            (f"{cases_url}/suggest-sql", {"question": "总金额"}),
            ("/api/evaluation/run", {
                "mode": "live", "dataset_id": created["id"], "confirmed": True,
                "models": [{"provider_id": "p", "model": "m"}], "case_ids": [case["id"]],
            }),
        ):
            response = client.post(url, json=body)
            assert response.status_code == 409, response.text
            assert "请先复制测试集，再在副本中重新预览并确认参考 SQL" in response.json()["detail"]
        duplicated = client.post(f"/api/evaluation/datasets/{created['id']}/duplicate", json={})
        assert duplicated.status_code == 201, duplicated.text
        copy = duplicated.json()["dataset"]
        assert copy["stale"] is False
        assert copy["needs_confirmation_count"] == 1
        copied_case = copy["cases"][0]
        run = client.post("/api/evaluation/run", json={
            "mode": "live", "dataset_id": copy["id"], "models": [{"provider_id": "p", "model": "m"}],
            "case_ids": [copied_case["id"]], "confirmed": True
        })
        assert run.status_code == 400
        next_preview = client.post(f"/api/evaluation/datasets/{copy['id']}/cases/preview", json={
            "question": copied_case["question"], "reference_sql": copied_case["reference_sql"],
            "case_id": copied_case["id"], "expected_revision": copied_case["revision"],
        }).json()["preview"]
        reconfirmed = client.post(f"/api/evaluation/datasets/{copy['id']}/cases/confirm", json={
            "preview_id": next_preview["preview_id"], "case_id": copied_case["id"],
            "business_reviewed": True, "confirmed": True, "answer_format": "scalar", "expected_revision": copied_case["revision"],
        })
        assert reconfirmed.status_code == 200
        assert reconfirmed.json()["case"]["expected_result"]["rows"] == [[32]]
        original = client.get(f"/api/evaluation/datasets/{created['id']}").json()["dataset"]
        assert original["cases"][0]["expected_result"]["rows"] == [[30]]


def test_custom_evaluation_dataset_endpoints_reject_cross_origin_requests(tmp_path):
    app = create_app(tmp_path / "history.db")
    with TestClient(app, base_url="http://127.0.0.1") as client:
        response = client.get(
            "/api/evaluation/datasets",
            headers={"Origin": "https://evil.example"},
        )
        assert response.status_code == 403
