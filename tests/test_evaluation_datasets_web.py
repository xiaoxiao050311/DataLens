import json

from fastapi.testclient import TestClient

from sql_agent.sources import SourceStore
from sql_agent.web import create_app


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
            "preview_id": preview_body["preview_id"], "confirmed": True,
            "category": "聚合", "answer_format": "table"
        })
        assert confirmed.status_code == 200, confirmed.text
        case_id = confirmed.json()["case"]["id"]

        free_case = client.post(f"/api/evaluation/datasets/{dataset_id}/cases", json={
            "question": "概括数据结构"
        })
        assert free_case.status_code == 201
        assert free_case.json()["case"]["expected_result"] is None

        detail = client.get(f"/api/evaluation/datasets/{dataset_id}").json()["dataset"]
        assert len(detail["cases"]) == 2
        assert detail["source_id"] == source["id"]

        updated = client.put(f"/api/evaluation/datasets/{dataset_id}/cases/{case_id}", json={
            "question": "按类别统计金额"
        })
        assert updated.status_code == 400
        assert "重新预览" in updated.json()["detail"]
        revised = client.post(f"/api/evaluation/datasets/{dataset_id}/cases/preview", json={
            "question": "按类别统计金额", "reference_sql": preview_body["reference_sql"],
        }).json()["preview"]
        updated = client.post(f"/api/evaluation/datasets/{dataset_id}/cases/confirm", json={
            "preview_id": revised["preview_id"], "case_id": case_id, "confirmed": True,
            "answer_format": "table",
        })
        assert updated.status_code == 200
        assert updated.json()["case"]["question"] == "按类别统计金额"

        unsafe = client.post(f"/api/evaluation/datasets/{dataset_id}/cases/preview", json={
            "question": "尝试写入", "reference_sql": "DELETE FROM metrics"
        })
        assert unsafe.status_code == 400

        assert client.delete(f"/api/evaluation/datasets/{dataset_id}/cases/{case_id}").json() == {"deleted": True}
        assert client.put(f"/api/evaluation/datasets/{dataset_id}", json={
            "name": "更新后的测试集"
        }).status_code == 200
        assert client.delete(f"/api/evaluation/datasets/{dataset_id}").json() == {"deleted": True}
        assert client.get(f"/api/evaluation/datasets/{dataset_id}").status_code == 404



def test_duplicate_dataset_endpoint_resets_stale_reference_baselines(tmp_path):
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
            "preview_id": preview["preview_id"], "confirmed": True, "answer_format": "scalar"
        }).json()["case"]

        db_path, _ = sources.resolve(source["id"])
        import sqlite3
        with sqlite3.connect(db_path) as db:
            db.execute("UPDATE metrics SET amount=amount+1")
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
            "question": copied_case["question"], "reference_sql": copied_case["reference_sql"]
        }).json()["preview"]
        reconfirmed = client.post(f"/api/evaluation/datasets/{copy['id']}/cases/confirm", json={
            "preview_id": next_preview["preview_id"], "case_id": copied_case["id"],
            "confirmed": True, "answer_format": "scalar"
        })
        assert reconfirmed.status_code == 200
        assert reconfirmed.json()["case"]["expected_result"]["rows"] == [[32]]


def test_custom_evaluation_dataset_endpoints_reject_cross_origin_requests(tmp_path):
    app = create_app(tmp_path / "history.db")
    with TestClient(app, base_url="http://127.0.0.1") as client:
        response = client.get(
            "/api/evaluation/datasets",
            headers={"Origin": "https://evil.example"},
        )
        assert response.status_code == 403
