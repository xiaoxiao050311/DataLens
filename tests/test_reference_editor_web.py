"""Contract for the editor, using a disposable dataset and no external model."""
import sqlite3
from contextlib import closing

from fastapi.testclient import TestClient

from datalens.evaluation import _prompt
from datalens.evaluation.datasets import EvaluationDatasetStore
from datalens.sources import SourceStore
from datalens.web import create_app


def test_editor_revision_and_scoring_options(tmp_path):
    source = SourceStore(tmp_path / "sources").import_file("orders.csv", b"amount\n3\n5\n")
    sets = EvaluationDatasetStore(tmp_path / "evaluation_sets", SourceStore(tmp_path / "sources"))
    dataset = sets.create(source["id"], "订单")
    url = "/api/evaluation/datasets/" + dataset["id"] + "/cases"
    options = {"answer_format": "table", "draft_id": "a"*32, "ordered": True, "tolerance": 0}
    draft = {**options, "question": "按金额降序排列", "checks": [{
        "id": "b"*32, "label": "订单金额", "purpose": "按订单金额从高到低排列",
        "sql": "SELECT amount FROM orders ORDER BY amount DESC",
    }]}
    with TestClient(create_app(tmp_path / "history.db"), base_url="http://localhost") as c:
        preview = c.post(url + "/preview", json=draft).json()["preview"]
        confirm = {**options, "business_reviewed": True, "confirmed": True, "preview_id": preview["preview_id"]}
        assert c.post(url + "/confirm", json={**confirm, "ordered": False}).status_code == 400
        case = c.post(url + "/confirm", json=confirm).json()["case"]
        assert case["scoring_version"] == 3
        assert case["reference_checks"][0]["purpose"] == draft["checks"][0]["purpose"]
        item = url + "/" + case["id"]
        version = {"expected_revision": case["revision"]}
        changed = c.put(item, json={**version, "category": "其他", "labels": {"b"*32: "金额明细"}})
        assert changed.status_code == 200
        updated = changed.json()["case"]
        assert updated["reference_checks"][0]["label"] == "金额明细"
        assert updated["expected_result"] == case["expected_result"]
        assert updated["confirmed_at"] == case["confirmed_at"]
        assert c.put(item, json={**version, "category": "旧窗口"}).status_code == 409
        assert c.post(url + "/preview", json={**draft, **version, "case_id": case["id"]}).status_code == 409
        assert c.delete(item, params=version).status_code == 409
        assert len(sets.get(dataset["id"])["cases"]) == 1


def test_editor_uses_inferred_format_and_order_and_rejects_stale_generation(tmp_path):
    sources = SourceStore(tmp_path / "sources")
    source = sources.import_file("orders.csv", b"amount\n3\n5\n")
    sets = EvaluationDatasetStore(tmp_path / "evaluation_sets", sources)
    dataset = sets.create(source["id"], "订单")
    url = "/api/evaluation/datasets/" + dataset["id"] + "/cases"
    draft = {"question": "共有几笔订单", "answer_format": "auto", "draft_id": "c"*32}
    with TestClient(create_app(tmp_path / "history.db"), base_url="http://localhost") as c:
        p = c.post(url + "/preview", json={**draft, "reference_sql": "SELECT COUNT(*) FROM orders"}).json()["preview"]
        assert p["answer_format"] == "scalar"
        body = {"business_reviewed": True, "confirmed": True, "draft_id": draft["draft_id"], "preview_id": p["preview_id"]}
        case = c.post(url + "/confirm", json=body).json()["case"]
        assert case["answer_format"] == "scalar"
        assert c.post(url + "/suggest-sql", json={**draft, "case_id": case["id"]}).status_code == 409
        assert c.post(url + "/confirm", json=body).headers["X-DataLens-Preview"] == "expired"
        sorted_draft = {**draft, "question": "按金额降序", "reference_sql": "SELECT amount FROM orders ORDER BY amount DESC"}
        assert c.post(url + "/preview", json={**sorted_draft, "ordered": False}).status_code == 400
        preview = c.post(url + "/preview", json=sorted_draft).json()["preview"]
        saved = c.post(url + "/confirm", json={**body, "preview_id": preview["preview_id"]}).json()["case"]
        assert saved["answer_format"] == "table" and saved["ordered"]


def test_split_scoring_gets_field_ranges_but_not_reference_sql(tmp_path):
    path = tmp_path / "wide.sqlite"
    with closing(sqlite3.connect(path)) as db:
        for table in ("customers", "orders"):
            db.execute(f"CREATE TABLE {table}(" + ",".join(f"v{i} INT" for i in range(52)) + ")")

    sources = SourceStore(tmp_path / "sources")
    source = sources.import_file("wide.sqlite", path.read_bytes())
    sets = EvaluationDatasetStore(tmp_path / "evaluation_sets", sources)
    dataset = sets.create(source["id"], "数据质量")
    url = "/api/evaluation/datasets/" + dataset["id"] + "/cases"

    async def no_model(*args):
        raise AssertionError("The unfiltered missing counts should run locally")

    with TestClient(create_app(tmp_path / "history.db", reference_model=no_model), base_url="http://localhost") as c:
        draft = {"draft_id": "b"*32, "answer_format": "auto", "question": "统计所有表各字段的缺失数量"}
        preview = c.post(url + "/suggest-sql", json=draft).json()["preview"]
        assert preview["ready"]
        body = {"preview_id": preview["preview_id"], "business_reviewed": True, "confirmed": True, "draft_id": draft["draft_id"]}
        case = c.post(url + "/confirm", json=body).json()["case"]
        _, _, selected = sets.prepare_run(dataset["id"], [case["id"]])
        checks = selected[0]["reference_checks"]
        assert [part["field_scope"]["table"] for part in checks] == ["customers", "orders"]
        assert all(len(part["field_scope"]["columns"]) == 52 for part in checks)
        prompt = _prompt(selected[0])
        assert "customers" in prompt and "orders" in prompt and "v51" in prompt
        assert "SELECT" not in prompt and "expected_result" not in prompt
