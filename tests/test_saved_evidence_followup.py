import json
from fastapi.testclient import TestClient

from sql_agent import agent
from sql_agent.history import HistoryStore
from sql_agent.sources import SourceStore
from sql_agent.sql_result import encode_sql_result
from sql_agent.web import create_app
from tests.test_agent_graph import StubClient, StubResponse, TextBlock


def test_explaining_saved_result_has_no_tools_and_points_to_original_query(tmp_path, monkeypatch):
    path = tmp_path / "history.db"
    source = SourceStore(tmp_path / "sources").import_file("sales.csv", b"region,total\nEast,600\n", "Fixture")
    store = HistoryStore(path)
    store.initialize()
    sql = "SELECT region, total FROM sales"
    query = {"sql": sql, **json.loads(encode_sql_result(
        status="success", duration_ms=1, columns=["region", "total"], rows=[["华东", 600]]))}
    seed = store.append(None, None, "销售额是多少？", "见 [[query:1]]。", [sql], [query],
                        source_id=source["id"], source_name="Fixture")
    model = StubClient([StubResponse([TextBlock("结果显示华东销售额为 600。")], "end_turn")])
    monkeypatch.setattr(agent, "create_llm_client", lambda *_: model)
    with TestClient(create_app(path), base_url="http://localhost") as api:
        sid = seed["session_id"]
        payload = {"session_id": sid, "question": "解释刚才的华东结果"}
        r = api.post("/api/query", json=payload)
        assert r.status_code == 200, r.text
        turn = r.json()
        assert turn["query_results"] == []
        assert turn["run_stats"]["tool_calls"] == 0
        assert not model.messages.calls[0].get("tools")
        assert "600" in str(model.messages.calls[0]["messages"])
        policy = model.messages.calls[0]["system"]
        assert "[[history-query:N]]" in policy and "historical_query" in policy
        assert "next to" in policy and "underlying cause is unknown" in policy
        assert "本轮未重新查库" in turn["answer"]
        assert turn["run_stats"]["historical_evidence"] == {"turn_id": seed["id"], "queries": [1]}
        path = f"/api/conversations/{sid}/turns/{seed['id']}"
        assert api.get(path).json()["query_results"][0]["rows"] == [["华东", 600]]
        assert api.get(path.replace(sid, "other-session")).status_code == 404
        assert api.delete(f"/api/history/{seed['id']}").status_code == 200
        assert api.get(path).status_code == 404
        missing = api.post("/api/query", json=payload).json()
        assert "未重新查库" in missing["answer"]
        assert "没有可用的完整历史查询结果" in missing["answer"]
        assert len(model.messages.calls) == 1


def test_fresh_question_does_not_enter_explanation_mode(tmp_path, monkeypatch):
    source = SourceStore(tmp_path / "sources").import_file("sales.csv", b"x\n20\n", "Fixture")
    model = StubClient([StubResponse([TextBlock("已处理。")], "end_turn") for _ in range(3)])
    monkeypatch.setattr(agent, "create_llm_client", lambda *_: model)
    with TestClient(create_app(tmp_path / "history.db"), base_url="http://localhost") as api:
        first = api.post("/api/query", json={"source_id":source["id"], "question":"看销售额"}).json()
        for q in ("解释刚才的结果，但用最新数据重算", "那华东呢？"):
            got = api.post("/api/query", json={"session_id":first["session_id"], "question":q})
            assert got.status_code == 200, got.text
            assert any(t["name"] == "run_sql" for t in model.messages.calls[-1]["tools"])
        assert "one focused aggregate" in model.messages.calls[-1]["system"]




def test_saved_evidence_rejects_truncated_result_and_does_not_pick_another_query():
    from sql_agent.saved_evidence import explanation_payload, explanation_request
    failed = {"status": "error"}
    complete = {"status": "success", "truncated": False, "columns": ["count"], "rows": [[2]], "sql": "SELECT 2"}
    target = {"created_at": "2026-01-01", "id": 8, "run_stats": {},
              "query_results": [failed, complete, {**complete, "truncated": True}]}
    assert explanation_payload(target, explanation_request("解释刚才查询1")) is None
    assert explanation_payload(target, explanation_request("解释刚才查询3")) is None
    assert explanation_payload(target, explanation_request("解释刚才查询2"))["ref"] == {
        "turn_id": 8, "queries": [2]}
    partial = explanation_payload(target, explanation_request("解释刚才的结果"))
    assert partial["ref"] == {"turn_id": 8, "queries": [2]}
    assert partial["context"]["omitted_queries"] == [3]
    assert explanation_request("解释刚才的结果，但请重新查一次") is None
    assert explanation_request("解释刚才的华东结果，换看库存") is None


def test_named_historical_explanation_accepts_scoped_aggregate_without_projecting_region():
    from sql_agent.saved_evidence import explanation_payload, explanation_request
    sql = "SELECT COUNT(*) FROM sales WHERE region='华东'"
    target = {"created_at": "2026-01-01", "id": 5, "run_stats": {},
              "query_results": [{"status": "success", "truncated": False, "columns": ["count"],
                                 "rows": [[2]], "sql": sql}]}
    assert explanation_payload(target, explanation_request("解释刚才华东的结果"))["ref"] == {
        "turn_id": 5, "queries": [1]}
    assert explanation_payload(target, explanation_request("解释刚才华西的结果")) is None

def test_natural_historical_phrasings_do_not_swallow_fresh_requests():
    from sql_agent.saved_evidence import explanation_request

    for wording in (
        "刚才那个结果是什么意思？", "刚才的结果解释一下",
        "解释刚才的广州结果", "上一轮查询 #2 的结果能说明一下吗？",
    ):
        assert explanation_request(wording) is not None, wording
    for wording in (
        "解释刚才的结果，再用最新数据核对", "解释刚才的结果后再查",
        "解释刚才的最新结果", "刚才的数据重新算一下", "解释为什么广州业绩在降",
    ):
        assert explanation_request(wording) is None, wording


def result(sql, columns, rows, **overrides):
    return {"sql": sql, "columns": columns, "rows": rows, "status": "success",
            "truncated": False, **overrides}


def historical(*queries, answer=""):
    return {"id": 42, "created_at": "2026-01-01", "run_stats": {},
            "query_results": queries, "answer": answer}


def test_named_evidence_requires_a_real_dimension_or_an_affirmative_filter():
    from sql_agent.saved_evidence import explanation_payload, explanation_request

    request = explanation_request("解释刚才华东的结果")
    wrong = (
        result("SELECT region, sum(amount) FROM sales WHERE region <> '华东' GROUP BY region",
               ["region", "sum"], [["华西", 800]]),
        result("SELECT count(*) FROM sales WHERE NOT (region = '华东')", ["count"], [[2]]),
        result("SELECT count(*) FROM sales WHERE region='华东' OR status='settled'", ["count"], [[2]]),
        result("SELECT count(*) FROM sales WHERE id BETWEEN 1 AND region='华东'", ["count"], [[2]]),
        result("SELECT count(*) FROM sales WHERE product='华东'", ["count"], [[2]]),
        result("SELECT '华东' AS region, count(*) FROM sales", ["region", "count"], [["华东", 2]]),
        result("SELECT region, sum(amount) FROM sales", ["region", "sum"], [["华东", 900]]),
        result("SELECT region, sum(amount) FROM sales GROUP BY status",
               ["region", "sum"], [["华东", 900]]),
        result("SELECT notes, count(*) FROM sales GROUP BY notes", ["notes", "count"], [["华东", 2]]),
        result("SELECT count(*) FROM sales WHERE status='settled' /* region='华东' */", ["count"], [[2]]),
        result("SELECT count(*) FROM sales WHERE region='华东' UNION SELECT 123", ["count"], [[2], [123]]),
    )
    for item in wrong:
        assert explanation_payload(historical(item), request) is None, item["sql"]
    for item in (
        result('SELECT s."region", sum(amount) FROM sales s GROUP BY s."region"',
               ["region", "sum"], [["华东", 900], ["华西", 800]]),
        result("SELECT sum(amount) FROM sales s WHERE status='settled' AND s.region = '华东'",
               ["sum"], [[900]]),
        result("SELECT sum(amount) FROM sales WHERE '华东' = [地区] AND amount > 0",
               ["sum"], [[900]]),
    ):
        assert explanation_payload(historical(item), request)["ref"]["queries"] == [1], item["sql"]


def test_budget_keeps_complete_cited_aggregate_and_preserves_original_query_numbers():
    from sql_agent.saved_evidence import explanation_payload, explanation_request

    too_large = result("SELECT description FROM sales", ["description"], [["x" * 900]] * 5)
    aggregate = result("SELECT sum(amount) FROM sales", ["sum"], [[900]])
    cut = result("SELECT amount FROM sales", ["amount"], [[20]], truncated=True)
    target = historical(too_large, aggregate, cut, answer="销售额 900 [[query:2]]")
    chosen = explanation_payload(target, explanation_request("刚才的结果解释一下"))
    assert chosen["ref"] == {"turn_id": 42, "queries": [2]}
    assert chosen["context"]["historical_results"][0]["rows"] == [[900]]
    assert chosen["context"]["omitted_queries"] == [1, 3]
    assert explanation_payload(target, explanation_request("解释刚才查询1")) is None
    assert explanation_payload(target, explanation_request("解释刚才查询3")) is None


def test_natural_partial_explanation_is_visible_to_user_and_never_opens_database(tmp_path, monkeypatch):
    path = tmp_path / "history.db"
    source = SourceStore(tmp_path / "sources").import_file("fixture.csv", b"city,total\nGuangzhou,900\n", "Fixture")
    store = HistoryStore(path)
    store.initialize()
    detail = result("SELECT title FROM sales", ["title"], [["字" * 1500]])
    top = result("SELECT count(*) FROM sales", ["count"], [[900]])
    seed = store.append(None, None, "销售怎么样？", "结果 [[query:2]]", [detail["sql"], top["sql"]],
                        [detail, top], source_id=source["id"], source_name="Fixture")
    model = StubClient([StubResponse([TextBlock("结果为 900。")], "end_turn")])
    monkeypatch.setattr(agent, "create_llm_client", lambda *_: model)
    with TestClient(create_app(path), base_url="http://localhost") as api:
        response = api.post("/api/query", json={"session_id": seed["session_id"],
                                              "question": "刚才那个结果是什么意思？"})
    assert response.status_code == 200, response.text
    turn = response.json()
    assert not model.messages.calls[0].get("tools")
    assert not turn["query_results"]
    assert turn["run_stats"]["tool_calls"] == 0
    assert turn["run_stats"]["historical_evidence"] == {"turn_id": seed["id"], "queries": [2]}
    assert "只解释有完整证据的部分" in turn["answer"]
    assert "原查询 1 未纳入" in turn["answer"]
