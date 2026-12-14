"""Synthetic user turns only; no model needed to verify the actual history projection."""
import json

import pytest

from sql_agent.history import HistoryStore
from sql_agent.work_context import bind_state_to_turn, select_working, working_message


def _state(q, turn_id, previous=None):
    return bind_state_to_turn(select_working(q, [], previous)["next"], turn_id)


@pytest.mark.parametrize(("question", "facet", "value"), [
    ("2025年呢？", "period", "2025年"),
    ("那上月呢？", "period", "上月"),
    ("那华东呢？", "region", "华东"),
    ("那按城市分组呢？", "grouping", "按城市"),
    ("换成按周看", "grouping", "按周"),
    ("What about 2024?", "period", "2024"),
])
def test_followup_updates_only_requested_dimension(question, facet, value):
    original = _state("分析今年销售额", 1)
    plan = select_working(question, [], original)
    assert plan["continued"]
    assert plan["send"] == original
    assert plan["next"]["facets"][facet]["text"] == value
    assert plan["next"]["goal"] == original["goal"]


def test_no_continuation_by_one_shared_word_or_unbound_choice():
    prior = _state("帮我分析今年销售额", 1)
    for q in ["销售人员一共几位？", "分析今年销售人员人数", "前者",
              "以后库存都排除次品", "2025年库存呢？", "那华东库存呢？", "换个话题看销售额"]:
        plan = select_working(q, [], prior)
        assert not plan["continued"], q
        assert plan["send"] is None
    assert select_working("华东销售额呢？", [], prior)["continued"]


def test_pending_choice_keeps_provenance():
    prior = _state("本季度成交额是多少？", 11)
    prior["pending"] = {"turn_id": 11, "question": "用付款金额还是订单金额？"}
    for q in ("前者", "后者", "选前者。"):
        state = _state(q, 12, prior)
        assert state["goal"] == prior["goal"]
        assert state["decisions"] == [{"text": q, "turn_id": 12, "clarified_question": prior["pending"]["question"],
                                        "question_turn_id": 11}]
        assert not state["pending"]


def test_implicit_target_revision_and_temporary_override_preserve_other_rules():
    initial = _state("分析去年的销售额", 1)
    first = _state("以后都排除退款", 2, initial)
    assert first["id"] == initial["id"]
    other = _state("后续都排除测试单", 3, first)
    edited = _state("以后都包含退款", 4, other)
    assert edited["goal"] == initial["goal"]
    assert [d["text"] for d in edited["directives"]] == ["后续都排除测试单", "以后都包含退款"]
    assert {"turn_id": 2, "replaced_by": 4} in edited["superseded"]
    assert "排除退款" in working_message(first)  # Immutable as-of snapshot.
    assert "superseded" not in working_message(edited)
    temp = select_working("这次排除退款", [], edited)
    assert temp["temporary"] and temp["continued"]
    assert temp["next"] == edited
    assert "以后都包含退款" in working_message(select_working("那今年呢？", [], edited)["send"])


def test_real_history_versioning_and_recall_use_original_clarification(tmp_path):
    path = tmp_path / "history.db"
    h = HistoryStore(path)
    h.initialize()
    sid = None

    def add(q, a="完成", pending=False):
        nonlocal sid
        revision, _, _, plan = h.chat_request_context(sid, q)
        state = plan["next"]
        if pending:
            state["pending"] = {"question": a, "turn_id": None}
        turn = h.append(sid, revision, q, a, [], [], source_id="sample", source_name="Sample",
                        run_stats={"working_context": state})
        sid = turn["session_id"]
        return turn["id"]

    root = add("今年华南销售额？", "成交额如何计算？", pending=True)
    choice = add("按实收，排除退款", "100元")
    add("今年华南销售额按季度拆开")
    add("今年华南销售额，后续按订单总额统计，不剔除退款", "200元")
    h = HistoryStore(path)
    _, history, _, plan = h.chat_request_context(sid, "2025年呢？")
    assert plan["continued"]
    assert "不剔除退款" in working_message(plan["send"])
    assert "排除退款" not in json.dumps(history, ensure_ascii=False) + working_message(plan["send"])
    _, _, _, remembered = h.chat_request_context(sid, "回顾最开始的华南销售额，退款怎么算？")
    assert [t["turn_id"] for t in remembered["recalls"]] == [root, choice]
    assert remembered["recalls"][-1]["question"] == "按实收，排除退款"
    assert "200元" not in str(remembered)


def test_one_changed_clause_does_not_drop_remaining_decision():
    initial = _state("今年销售额？", 1)
    initial["pending"] = {"turn_id": 1, "question": "按实收还是按下单金额？"}
    clarified = _state("按实收，排除退款", 2, initial)
    after = _state("以后都包含退款", 3, clarified)
    assert "按实收" in working_message(after)
    assert "排除退款" not in working_message(after)
    assert "以后都包含退款" in working_message(after)
    assert after["decisions"][0]["turn_id"] == 2


@pytest.mark.parametrize("goal", ["分析销售额，排除退款", "以后销售额都排除退款"])
def test_replacement_does_not_reactivate_an_obsolete_rule_from_the_goal(goal):
    old = _state(goal, 1)
    new = _state("以后都包含退款", 2, old)
    assert new["id"] == old["id"]
    assert "销售额" in new["goal"]["text"]
    assert "排除退款" not in working_message(new)
    assert "排除退款" in working_message(old)
    assert {"turn_id": 1, "replaced_by": 2} in new["superseded"]


def test_first_topic_prefers_correct_subject_and_rejects_another_tasks_decision():
    from sql_agent.work_context import rank_recall

    rows = [
        {"id": 1, "question": "今年华北销售额？", "answer": "20元"},
        {"id": 2, "question": "今年华南销售额？", "answer": "按什么口径？", "task_id": "a", "pending_id": 2},
        {"id": 3, "question": "按实收", "answer": "10元", "task_id": "b", "clarification_id": 2,
         "clarification_turn_id": 3},
        {"id": 4, "question": "今年华南销售额，后续包含退款", "answer": "100元", "task_id": "a"},
    ]
    assert rank_recall("回顾最开始的华南销售额，退款怎么算？", rows) == [2]
    assert rank_recall("回顾最开始的华东销售额，退款怎么算？", rows) == []


def test_switch_out_of_pending_does_not_invent_a_decision():
    previous = _state("今年销售额？", 1)
    previous["pending"] = {"question": "按实收还是订单金额？", "turn_id": 1}
    assert not select_working("以后库存都排除次品", [], previous)["continued"]
    assert not select_working("按季度统计库存", [], previous)["continued"]


def test_api_omitted_subject_revises_only_the_named_filter_and_keeps_evidence(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from sql_agent import agent
    from sql_agent.sources import SourceStore
    from sql_agent.web import create_app
    from tests.test_agent_graph import StubClient, StubResponse, TextBlock

    source = SourceStore(tmp_path / "sources").import_file("example.csv", b"x\n1\n", "Example")
    model = StubClient([StubResponse([TextBlock("已处理。")], "end_turn") for _ in range(6)])
    monkeypatch.setattr(agent, "create_llm_client", lambda *_: model)
    with TestClient(create_app(tmp_path / "history.db"), base_url="http://localhost") as api:
        payload = {"source_id": source["id"]}
        for question in ["分析去年的销售额", "以后排除退款", "以后包含退款",
                         "这次排除退款", "2025年呢？", "销售人员一共几位？"]:
            response = api.post("/api/query", json={**payload, "question": question})
            assert response.status_code == 200
            payload = {"session_id": response.json()["session_id"]}
            submitted = model.messages.calls[-1]["messages"]
            assert submitted[-1]["content"] == question
            if question == "2025年呢？":
                assert "分析去年的销售额" in str(submitted)
                assert "以后包含退款" in str(submitted)
                assert "排除退款" not in str(submitted)
            if question == "销售人员一共几位？":
                assert "退款" not in str(submitted)
        assert len(model.messages.calls) == 6



def test_restore_original_basis_after_compound_temporary_followup(tmp_path):
    h = HistoryStore(tmp_path / "history.db")
    h.initialize()
    sid = None

    def turn(question, answer):
        nonlocal sid
        rev, _, _, plan = h.chat_request_context(sid, question)
        stats = {"working_temporary": True} if plan["temporary"] else {
            "working_context": plan["next"]}
        row = h.append(sid, rev, question, answer, [], [], source_id="synthetic",
                       source_name="Fixture", run_stats=stats)
        sid = row["session_id"]
        return plan, row

    initial_q = ("请比较 2025 年与 2024 年销售额，并分析为什么下降。"
                 "只看已结算（settled）的订单，按金额求和。")
    _, first = turn(initial_q, "略")
    turn("那华东呢？", "已结算为 300 元")
    temp_q = "这次临时把取消订单也算进去，华东还是下降吗？"
    temp, _ = turn(temp_q, "含取消订单为 1300 元")
    final_q = "还是看华东，按原口径，2025 年有几单？"
    h = HistoryStore(tmp_path / "history.db")
    _, messages, _, final = h.chat_request_context(sid, final_q)
    assert final["continued"]
    assert final["send"]["goal"]["turn_id"] == first["id"]
    assert "只看已结算" in working_message(final["send"])
    assert final["next"]["facets"]["period"]["text"] == "2025 年"
    assert temp_q not in str(messages)
    assert "1300 元" not in str(messages)
    assert temp["continued"] and temp["temporary"]
    assert temp["send"] == temp["next"]
    assert "settled" in working_message(temp["send"])

    assert h.delete(first["id"])
    _, _, _, no_origin = h.chat_request_context(sid, final_q)
    assert no_origin["send"] is None


@pytest.mark.parametrize("question", [
    "还是看华东库存，按原口径，2025 年有几单？",
    "换个话题，按原口径看华东",
    "这次临时把取消订单也算进去，华东库存还是下降吗？",
    "这次临时改算库存成本，华东还是下降吗？",
])
def test_explicit_anchors_do_not_borrow_another_topic(question):
    prior = _state("只看已结算订单的销售额", 1)
    assert select_working(question, [], prior)["send"] is None
    assert select_working(question, [], None)["send"] is None




@pytest.mark.parametrize("question", [
    "按原口径看2025年华东有几单？",
    "用原来的口径，华东2025年多少笔订单？",
    "回到原口径呢？",
])
def test_original_basis_anchor_accepts_natural_variations(question):
    prior = _state("只看已结算订单的销售额", 1)
    plan = select_working(question, [], prior)
    assert plan["continued"] and plan["send"] == prior
    assert not plan["next"]["decisions"]
    assert select_working(question, [], None)["send"] is None
