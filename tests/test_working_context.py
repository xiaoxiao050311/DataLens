import json
from fastapi.testclient import TestClient
from sql_agent import agent
from sql_agent.history import HistoryStore
from sql_agent.sources import SourceStore
from sql_agent.web import create_app
from tests.test_agent_graph import StubClient, StubResponse, TextBlock, ToolUseBlock


def test_natural_working_context_outlives_recent_window_and_is_source_local(tmp_path, monkeypatch):
    source = SourceStore(tmp_path / "sources").import_file("sales.csv", b"paid,refund\n30,0\n", "Fixture")
    path = tmp_path / "history.db"
    model = StubClient([
        StubResponse([ToolUseBlock("ask_clarification", {"question": "按实收还是按下单金额？"})], "tool_use"),
        *[StubResponse([TextBlock("已处理。")], "end_turn") for _ in range(20)],
    ])
    monkeypatch.setattr(agent, "create_llm_client", lambda *_: model)
    with TestClient(create_app(path), base_url="http://localhost") as api:
        first = api.post("/api/query", json={"question": "帮我分析今年销售额", "source_id":source["id"]}).json()
        sid = first["session_id"]
        def send(q):
            r = api.post("/api/query", json={"question":q, "session_id":sid})
            assert r.status_code == 200, r.text
            return r.json()

        answer = send("按实收，排除退款")
        assert model.messages.calls[-1]["messages"][-1]["content"] == "按实收，排除退款"
        assert "按实收还是按下单金额" in str(model.messages.calls[-1]["messages"])
        for q in ["那去年呢？", "按月份拆开"] * 5:
            send(q)
        payload = json.dumps(model.messages.calls[-1]["messages"], ensure_ascii=False)
        assert "[Current analysis task]" in payload
        assert "排除退款" in payload
        assert "帮我分析今年销售额" in payload
        send("这次包含退款")
        send("只看华南")
        messages = json.dumps(model.messages.calls[-1]["messages"], ensure_ascii=False)
        assert "这次包含退款" not in messages
        assert "排除退款" in messages
        assert api.get(f"/api/conversations/{sid}").json()["analysis_scope"] is None

    with TestClient(create_app(path), base_url="http://localhost") as api:
        r = api.post("/api/query", json={"question": "那今年呢？", "session_id":sid})
        assert r.status_code == 200
        assert "排除退款" in str(model.messages.calls[-1]["messages"])
        assert api.delete("/api/history/" + str(answer["id"])).status_code == 200
        r = api.post("/api/query", json={"question": "按季度拆分", "session_id":sid})
        assert r.status_code == 200
        assert "排除退款" not in str(model.messages.calls[-1]["messages"])
        r = api.post("/api/query", json={"question": "帮我分析今年库存周转", "session_id":sid})
        assert r.status_code == 200
        assert "帮我分析今年销售额" not in str(model.messages.calls[-1]["messages"])
        r = api.post("/api/query", json={"question": "那去年呢？", "session_id":sid})
        assert r.status_code == 200
        payload = str(model.messages.calls[-1]["messages"])
        assert "帮我分析今年库存周转" in payload
        assert "帮我分析今年销售额" not in payload


def test_explicit_recall_finds_older_original_turn_without_querying(tmp_path, monkeypatch):
    source = SourceStore(tmp_path / "sources").import_file("sales.csv", b"paid\n30\n", "Fixture")
    path = tmp_path / "history.db"
    h = HistoryStore(path)
    h.initialize()
    sid = None
    for i in range(31):
        revision, _ = h.context(sid)
        prior = h.append(sid, revision, ("先看北部客户续费率" if i == 0 else f"其他分析 {i}"),
                         ("仅包含续约客群" if i == 0 else "完成。"), [], [],
                         source_id=source["id"], source_name=source["name"])
        sid = prior["session_id"]
    other = h.append(None,None,"先看北部客户续费率","绝对不能串到本会话",[],[],
                     source_id=source["id"], source_name=source["name"])
    model = StubClient([StubResponse([TextBlock("已找到。")], "end_turn")])
    monkeypatch.setattr(agent, "create_llm_client", lambda *_: model)
    with TestClient(create_app(path), base_url="http://localhost") as api:
        r = api.post("/api/query", json={"question":"还记得最开始的北部客户续费率分析吗？", "session_id":sid})
        assert r.status_code == 200
        text = str(model.messages.calls[-1]["messages"])
        assert "仅包含续约客群" in text
        assert "绝对不能串到本会话" not in text
        context = r.json()["run_stats"]["steps"][0]["context"]
        assert context["recalled_turns"] == 1
        assert r.json()["query_results"] == []

def test_date_is_not_persistent_and_explicit_recall_does_not_borrow_wrong_evidence():
    from sql_agent.work_context import recall_evidence, select_working

    dated = select_working("看2024年以后销售额如何", [], None)
    assert not dated["next"]["directives"]
    durable = select_working("以后销售额都按实收，排除退款", [], None)
    assert durable["next"]["directives"][0]["text"] == "以后销售额都按实收，排除退款"
    ephemeral = select_working("这次只看华南", [], None)
    assert ephemeral["temporary"] and ephemeral["next"] is None
    first = {"id":1, "created_at":"2025-01-01", "question":"最初的华南销售额", "answer":"历史结论。",
             "query_results":[{"status":"error","sql":"SELECT 1"}]}
    second = {"id":2, "created_at":"2025-01-02", "question":"库存数量", "answer":"另一主题。",
              "query_results":[{"status":"success","sql":"SELECT 6115","rows":[[6115]],"columns":["stock"]}]}
    recalled = recall_evidence("回顾最初华南销售额的查询 1", [first, second])
    assert recalled[0]["requested_query_available"] is False
    assert "6115" not in json.dumps(recalled)
    by_definition = recall_evidence("最开始的库存按什么口径？", [second])
    assert "historical_preview" not in by_definition[0]


def test_recent_reference_keeps_temporary_turn_identity(tmp_path):
    from sql_agent.sql_result import decode_sql_result, encode_sql_result

    history = HistoryStore(tmp_path / "history.db")
    history.initialize()
    sess = None
    for i, val in enumerate((23456, 55566)):
        rev, _ = history.context(sess)
        sql = "SELECT " + str(val) + " AS total"
        result = decode_sql_result(encode_sql_result(status="success", duration_ms=1,
                                                     columns=["total"], rows=[[val]]))
        turn = history.append(sess, rev, "这次只看华南" if i else "看销售额", "完成。",
                              [sql], [{"sql":sql, **result}], source_id="fixture", source_name="Fixture",
                              run_stats={"working_temporary": bool(i)})
        sess = turn["session_id"]
    _, recent, _, plan = history.chat_request_context(sess, "刚才的查询1结果呢？")
    assert recent == [] and plan["recall_requested"]
    assert plan["recalls"][0]["historical_preview"]["rows"] == [[55566]]
    assert "23456" not in json.dumps(plan)
