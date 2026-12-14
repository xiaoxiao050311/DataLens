"""Regression scenarios for scoped continuity, including the request sent to an offline stub."""
import json

import pytest
from fastapi.testclient import TestClient

from sql_agent import agent
from sql_agent.compaction import ContextBudgetExceeded
from sql_agent.history import HistoryStore
from sql_agent.sources import SourceStore
from sql_agent.web import create_app
from sql_agent.work_context import bind_state_to_turn, select_working, working_message
from tests.test_agent_graph import StubClient, StubResponse, TextBlock


def _step(text, turn, prev=None):
    return bind_state_to_turn(select_working(text, [], prev)["next"], turn)


@pytest.mark.parametrize(("query", "expected"), [
    ("那2025年华东呢？", {"period": "2025年", "region": "华东"}),
    ("华东按月拆开看看", {"region": "华东", "grouping": "按月"}),
    ("那华东按月呢？", {"region": "华东", "grouping": "按月"}),
    ("那2025年按月看呢？", {"period": "2025年", "grouping": "按月"}),
    ("那2025年，华南地区按季度拆开呢？", {"period": "2025年", "region": "华南地区", "grouping": "按季度"}),
])
def test_combined_followups_keep_task_without_interpreting_a_new_subject(query, expected):
    state = _step("分析销售额", 1)
    plan = select_working(query, [], state)
    assert plan["continued"] and plan["send"]["id"] == state["id"]
    assert {k: f["text"] for k, f in plan["next"]["facets"].items()} == expected
    for switched in ("那2025年华东库存呢？", "那2025年华东销售人员有多少？", "换个话题看华东销售额"):
        assert not select_working(switched, [], state)["continued"]


def _record(h, sid, text, reply="完成"):
    revision, _, scope, plan = h.chat_request_context(sid, text)
    stats = {}
    if plan["next"]:
        stats["working_context"] = plan["next"]
    if scope:
        stats["analysis_scope"] = scope
    return h.append(sid, revision, text, reply, [], [], source_id="fixture", source_name="Fixture", run_stats=stats)


def test_commit_scope_once_then_reuse_for_compound_followups_after_idle_gap(tmp_path):
    store = HistoryStore(tmp_path / "history.db")
    store.initialize()
    first = _record(store, None, "分析今年销售额")
    sid = first["session_id"]
    scope = store.set_analysis_scope(sid, expected_id=None, source_turn_id=first["id"],
                                     topic="销售额", rules=["按到账金额计算", "剔除部分退款"])
    for q in ("2025年呢？", "那华东呢？", "华东按月拆开看看"):
        entry = _record(store, sid, q)
        assert entry["run_stats"].get("analysis_scope") == scope
    for _ in range(32):
        _record(store, sid, "hi")
    _, _, chosen, plan = store.chat_request_context(sid, "那去年呢？")
    assert plan["continued"] and chosen == scope
    assert plan["send"]["goal"] == {"text": "分析今年销售额", "turn_id": first["id"]}
    _record(store, sid, "今年销售人员有多少？")
    for q in ("那华东呢？", "2025年华东按月看"):
        _, _, chosen, plan = store.chat_request_context(sid, q)
        assert plan["continued"]
        assert chosen is None
        assert "销售额" not in str(plan["send"])


def test_active_rules_survive_compaction_and_50_rounds_without_extra_call(tmp_path, monkeypatch):
    source = SourceStore(tmp_path / "sources").import_file("fixture.csv", b"x\n1\n", "Fixture")
    model = StubClient([StubResponse([TextBlock("历史回答。" * 120)], "end_turn") for _ in range(56)])
    monkeypatch.setattr(agent, "create_llm_client", lambda *_: model)
    rules = ["以后都排除退款", "以后都排除测试单", "以后都排除员工单", "以后都排除赠送单"]
    body = {"source_id": source["id"]}
    path = tmp_path / "history.db"
    with TestClient(create_app(path), base_url="http://localhost") as client:
        for q in ["分析销售额", *rules, *(["按月", "按周"] * 25)]:
            response = client.post("/api/query", json={**body, "question": q})
            assert response.status_code == 200, response.text
            body = {"session_id": response.json()["session_id"]}
    with TestClient(create_app(path), base_url="http://localhost") as client:
        response = client.post("/api/query", json={**body, "question": "那去年呢？"})
        assert response.status_code == 200
        calls = model.messages.calls
        assert len(calls) == 56
        assert any("[Compacted earlier conversation" in str(c["messages"]) for c in calls)
        block = next(m["content"] for m in calls[-1]["messages"] if "[Current analysis task]" in m["content"])
        task = json.loads(block.splitlines()[1])
        assert [item["text"] for item in task["directives"]] == rules


def test_manual_revision_and_user_revision_resolve_only_their_shared_slot(tmp_path):
    h = HistoryStore(tmp_path / "history.db")
    h.initialize()
    first = _record(h, None, "分析销售额")
    sid = first["session_id"]
    _record(h, sid, "以后都包含退款")
    scope = h.set_analysis_scope(sid, expected_id=None, source_turn_id=first["id"],
                                 topic="销售额", rules=["排除退款", "排除赠送单"])
    _, recent, chosen, plan = h.chat_request_context(sid, "按月")
    assert "包含退款" not in str(recent) + working_message(plan["send"])
    assert chosen["rules"] == scope["rules"]
    _record(h, sid, "以后都包含退款")
    _, recent, chosen, plan = h.chat_request_context(sid, "按月")
    assert "包含退款" in working_message(plan["send"])
    assert chosen["rules"] == ["排除赠送单"]
    assert h.chat_request_context(sid, "分析库存")[2] is None


def test_budget_rejects_oversized_active_rules_instead_of_returning_partial_context():
    state = _step("分析销售额", 1)
    state["directives"] = [{"text": f"以后都排除第{i}类" + "例" * 300, "turn_id": i} for i in range(2, 12)]
    with pytest.raises(ContextBudgetExceeded):
        working_message(state)


def test_composed_filters_are_anchored_and_marked_temporary_when_requested():
    initial = _step("去年销售额", 1)
    temp = select_working("这次只看 2025 年的华东，按月拆开", [], initial)
    assert temp["continued"] and temp["temporary"]
    assert temp["next"] == initial
    regular = select_working("那 2025 年的华东呢？", [], initial)
    assert regular["continued"]
    assert regular["next"]["facets"]["period"]["text"] == "2025 年"
    assert not select_working("那 2025 年的华东库存呢？", [], initial)["continued"]


def test_api_budget_limit_keeps_existing_conditions_and_does_not_send_or_commit_overflow(tmp_path, monkeypatch):
    source = SourceStore(tmp_path / "sources").import_file("sample.csv", b"x\n1\n", "Fixture")
    model = StubClient([StubResponse([TextBlock("完成。")], "end_turn") for _ in range(3)])
    monkeypatch.setattr(agent, "create_llm_client", lambda *_: model)
    path = tmp_path / "history.db"
    with TestClient(create_app(path), base_url="http://localhost") as client:
        root = client.post("/api/query", json={"source_id": source["id"], "question": "看销售额"}).json()
        sid = root["session_id"]
        first = "以后都排除" + "示例" * 600 + "第一类"
        second = "以后都排除" + "示例" * 600 + "第二类"
        assert client.post("/api/query", json={"session_id": sid, "question": first}).status_code == 200
        before = HistoryStore(path).context(sid)[0]
        result = client.post("/api/query", json={"session_id": sid, "question": second})
        assert result.status_code == 422
        assert len(model.messages.calls) == 2
        assert HistoryStore(path).context(sid)[0] == before
        result = client.post("/api/query", json={"session_id": sid, "question": "按周"})
        assert result.status_code == 200
        packet = str(model.messages.calls[-1]["messages"])
        assert first in packet and second not in packet
