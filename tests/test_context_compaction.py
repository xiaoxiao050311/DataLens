
import json

import pytest

from sql_agent import agent


def request():
    previous = [
        msg for i in range(12)
        for msg in (
            {"role": "user", "content": f"用户第{i}轮的销售额问题" + "旧订单" * 50},
            {"role": "assistant", "content": "旧结果只供参考" * 60},
        )
    ]
    tail = [
        {"role": "user", "content": "[Current analysis task]\n已确认原文"},
        {"role": "user", "content": "只看华东"},
        {"role": "assistant", "content": [{"type": "tool_use", "id":"abc", "name":"run_sql", "input": {"query":"SELECT 1"}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id":"abc","content":"result"}]},
    ]
    args = {"system": "policy", "tools": [{"name": "run_sql", "description": "read only"}],
            "messages": previous + tail, "max_tokens": 4500}
    records = [{"turn_id": i + 1, "question": f"分析销售额第{i}轮", "has_evidence": True} for i in range(12)]
    return args, tail, records


def test_budget_compacts_old_pairs_not_active_tools_or_original_question():
    args, tail, records = request()
    original = json.dumps(args)
    packed, budget, checkpoint = agent.pack_chat_request(args, records, None, limit=2500)
    assert budget["mode"] == "compacted"
    assert budget["input_tokens_after"] <= 2500
    assert budget["input_tokens_after"] < budget["input_tokens_before"]
    assert packed["messages"][-len(tail):] == tail
    assert json.dumps(args) == original
    assert checkpoint["through"] >= 1
    assert "旧结果只供参考" not in json.dumps(checkpoint, ensure_ascii=False)
    assert all(record["turn_id"] <= checkpoint["through"] for record in checkpoint["events"])


def test_small_turn_does_not_compact_and_required_packet_is_not_silently_truncated():
    args, tail, _ = request()
    args["messages"] = tail
    assert agent.pack_chat_request(args, [], None, limit=2500)[1]["mode"] == "unchanged"
    args["messages"][1]["content"] *= 2000
    with pytest.raises(agent.ContextBudgetExceeded):
        agent.pack_chat_request(args, [], None, limit=2500)


def test_checkpoint_reuse_does_not_duplicate_historical_rows():
    args, _, records = request()
    packed, budget, checkpoint = agent.pack_chat_request(args, records, None, limit=2500)
    again, summary, updated = agent.pack_chat_request(args, records, checkpoint, limit=2500)
    assert again == packed
    assert updated == checkpoint
    assert summary == budget


def test_long_chat_checkpoints_survive_restart_and_remove_deleted_sources(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from sql_agent.history import HistoryStore
    from sql_agent.sources import SourceStore
    from sql_agent.web import create_app
    from tests.test_agent_graph import StubClient, StubResponse, TextBlock

    source = SourceStore(tmp_path / "sources").import_file("sales.csv", b"paid\n30\n", "Fixture")
    path = tmp_path / "history.db"
    store = HistoryStore(path)
    store.initialize()
    sid = None
    task = {"id":"task-a", "goal":{"text":"分析销售额", "turn_id":None},
            "decisions":[], "directives":[], "facets":{}, "pending":None}
    for i in range(50):
        revision, _ = store.context(sid)
        turn = store.append(sid, revision, f"分析销售额第{i}轮" + "旧条件" * 120,
                            "历史分析" * 145, [], [],
                            source_id=source["id"], source_name=source["name"],
                            run_stats={"working_context":task})
        sid = turn["session_id"]
        task = turn["run_stats"]["working_context"]
    starter = store.chat_request_context(sid, "按月")
    assert starter[3]["compact_turns"]
    stub = StubClient([StubResponse([TextBlock("已处理。")], "end_turn")])
    monkeypatch.setattr(agent, "create_llm_client", lambda *_: stub)
    with TestClient(create_app(path), base_url="http://localhost") as api:
        r = api.post("/api/query", json={"question":"按月", "session_id":sid})
    assert r.status_code == 200, r.text
    budget = r.json()["run_stats"]["steps"][0]["context"]["budget"]
    assert budget["checkpoint_used"] and budget["input_tokens_before"] > budget["input_tokens_after"]
    assert len(stub.messages.calls) == 1
    assert stub.messages.calls[-1]["messages"][-1]["content"] == "按月"
    fresh = HistoryStore(path)
    fresh.initialize()
    restored_plan = fresh.chat_request_context(sid, "按月")[3]
    checkpoint = restored_plan["compact_checkpoint"]
    assert all(r["turn_id"] > checkpoint["through"] for r in restored_plan["compact_turns"])
    deleted = checkpoint["events"][0]["turn_id"]
    resumed = StubClient([StubResponse([TextBlock("已继续。")], "end_turn")])
    monkeypatch.setattr(agent, "create_llm_client", lambda *_: resumed)
    with TestClient(create_app(path), base_url="http://localhost") as api:
        r = api.post("/api/query", json={"question":"按月", "session_id":sid})
    assert r.status_code == 200, r.text
    assert any("[Compacted earlier conversation index" in str(msg["content"])
               for msg in resumed.messages.calls[-1]["messages"])
    assert fresh.delete(deleted)
    assert fresh.chat_request_context(sid, "按月")[3].get("compact_checkpoint") is None
    assert fresh.context(sid)[0] is not None
    _, _, _, other = fresh.chat_request_context(None, "按月")
    assert not other.get("compact_checkpoint")


def test_when_tool_history_large_older_sql_preview_trims_without_altering_evidence():
    messages = [{"role":"user", "content":"分析"}]
    for i in range(2):
        raw = json.dumps({"evidence_ref":f"[[query:{i+1}]]", "rows":[["x" * 180] for _ in range(18)],
                          "columns":["data"], "status":"success"}, separators=(",", ":"))
        messages.extend([
            {"role":"assistant", "content":[{"type":"tool_use","name":"run_sql", "id":str(i),"input":{"query":"SELECT 1"}}]},
            {"role":"user", "content":[{"type":"tool_result", "tool_use_id":str(i), "content":raw}]},
        ])
    args = {"system":"policy","messages":messages, "tools":[]}
    packed, trace, checkpoint = agent.pack_chat_request(args, [], None, limit=2500)
    assert trace["trimmed_tool_results"] == 1 and trace["mode"] == "trimmed"
    assert not checkpoint
    assert packed["messages"][-1] == messages[-1]
    older = packed["messages"][2]["content"][0]
    assert older["tool_use_id"] == "0"
    assert json.loads(older["content"])["evidence_ref"] == "[[query:1]]"
    assert json.loads(older["content"])["model_preview_only"] is True
    assert "model_preview_only" not in messages[2]["content"][0]["content"]


def test_deleting_latest_correction_does_not_reactivate_retired_rule(tmp_path):
    from sql_agent.history import HistoryStore

    store = HistoryStore(tmp_path / "history.db")
    store.initialize()
    sid = None
    original = corrected = None
    for q in ("分析销售额", "以后排除退款", "以后包含退款"):
        revision, _, _, plan = store.chat_request_context(sid, q)
        turn = store.append(sid, revision, q, "已处理。", [], [], source_id="fixture",
                            source_name="Fixture", run_stats={"working_context":plan["next"]})
        sid = turn["session_id"]
        if q == "以后排除退款":
            original = turn["id"]
        if q == "以后包含退款":
            corrected = turn["id"]
    assert store.delete(corrected)
    revision, history, _, plan = store.chat_request_context(sid, "按月")
    assert plan["send"]["goal"]["text"] == "分析销售额"
    assert "排除退款" not in str(history) and "排除退款" not in str(plan["send"]["directives"])
    assert "包含退款" not in str(plan["send"]["directives"])
    assert {"turn_id": original, "replaced_by": corrected} in plan["send"]["superseded"]
