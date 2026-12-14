import json

from fastapi.testclient import TestClient

from sql_agent import agent
from sql_agent.history import HistoryStore
from sql_agent.sources import SourceStore
from sql_agent.web import create_app
from tests.test_agent_graph import StubClient, StubResponse, TextBlock, ToolUseBlock


def test_explicit_scope_stays_with_related_analysis_and_survives_restart(tmp_path, monkeypatch):
    source = SourceStore(tmp_path / "sources").import_file(
        "sample.csv", b"paid,refund\n30,0\n", "Fixture"
    )
    history_path = tmp_path / "history.db"
    h = HistoryStore(history_path)
    h.initialize()
    origin = h.append(None, None, "销售额按实收并排除退款", "收到。", [], [],
                      source_id=source["id"], source_name=source["name"])
    session = origin["session_id"]
    path = f"/api/conversations/{session}/analysis-scope"
    model = StubClient([StubResponse([TextBlock("Fixture response")], "end_turn") for _ in range(32)])
    monkeypatch.setattr(agent, "create_llm_client", lambda *args, **kwargs: model)
    rule = "销售额按实收金额统计，排除退款"
    with TestClient(create_app(history_path), base_url="http://localhost") as client:
        assert client.get(f"/api/conversations/{session}").json()["analysis_scope"] is None
        response = client.put(path, json={"topic":"销售额","rules":[rule],"source_turn_id":origin["id"]})
        assert response.status_code == 200, response.text
        scope = response.json()["analysis_scope"]
        assert scope["source_turn_id"] == origin["id"]
        assert not model.messages.calls
        for question in ["销售额是多少？", "那去年呢？", "按月拆开", "只看华南呢？",
                         "这次包含退款", "那今年呢？", "按季度拆开", "哪个季度最高？", "再按地区分", "what about last year?"]:
            r = client.post("/api/query", json={"question": question, "session_id": session})
            assert r.status_code == 200, r.text
            assert rule in str(model.messages.calls[-1]["messages"])
            assert model.messages.calls[-1]["messages"][-1]["content"] == question
            assert r.json()["run_stats"]["steps"][0]["context"]["analysis_scope"]["topic"] == "销售额"
        assert client.get(f"/api/conversations/{session}").json()["analysis_scope"]["rules"] == [rule]
        model.messages._scripted.insert(0, StubResponse([
            ToolUseBlock("ask_clarification", {"question":"按下单日期还是付款日期？"})
        ], "tool_use"))
        assert client.post("/api/query", json={"question":"查去年的销售额", "session_id":session}).status_code == 200
        assert client.post("/api/query", json={"question":"按付款日期", "session_id":session}).status_code == 200
        assert rule in str(model.messages.calls[-1]["messages"])
        assert "查去年的销售额" in str(model.messages.calls[-1]["messages"])
        edited = client.put(path, json={"topic":"销售额","rules":[rule, "只统计已支付订单"],
                                        "source_turn_id":origin["id"], "expected_id":scope["id"]})
        assert edited.status_code == 200, edited.text
        assert edited.json()["analysis_scope"]["task_key"] == scope["task_key"]
        scope = edited.json()["analysis_scope"]
        assert client.post("/api/query", json={"question":"按月拆开", "session_id":session}).status_code == 200
        assert "只统计已支付订单" in str(model.messages.calls[-1]["messages"])
        assert "按付款日期" in str(model.messages.calls[-1]["messages"])
        for question in ["hi", "那库存周转怎么样？", "那上个月呢？", "这次换个话题，分析库存"]:
            r = client.post("/api/query", json={"question": question, "session_id": session})
            assert r.status_code == 200, r.text
            payload = model.messages.calls[-1]
            assert "[Confirmed analysis scope]" not in json.dumps(payload, ensure_ascii=False)
        r = client.post("/api/query", json={"question": "销售额是多少？", "source_id": source["id"]})
        assert r.status_code == 200
        assert rule not in str(model.messages.calls[-1]["messages"])

    with TestClient(create_app(history_path), base_url="http://localhost") as client:
        selected = client.get(f"/api/conversations/{session}").json()["analysis_scope"]
        assert selected["id"] == scope["id"]
        stale = client.put(path, json={"topic": "别的口径", "rules": ["不可悄悄替换"]})
        assert stale.status_code == 409
        deleted = client.delete("/api/history/" + str(origin["id"]))
        assert deleted.status_code == 200
        assert client.get(f"/api/conversations/{session}").json()["analysis_scope"] is None
