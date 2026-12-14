"""Recovery must be answerable from the same saved conditions and query evidence."""

from copy import deepcopy
import json

import pytest

from sql_agent import agent, recovery
from sql_agent.compaction import ContextBudgetExceeded, estimate_input, input_budget
from sql_agent.context import MODEL_RESULTS_TOTAL_BYTES
from sql_agent.model_settings import ModelSettings
from sql_agent.sql_result import encode_sql_result
from sql_agent.work_context import bind_state_to_turn, select_working
from tests.test_agent_graph import StubClient, StubResponse, TextBlock


def _result(rows, sql="SELECT total, note FROM sales"):
    return {"sql": sql, **json.loads(encode_sql_result(
        status="success", duration_ms=1, columns=["total", "note"], rows=rows,
    ))}


def _request(monkeypatch, results, *, question="销售额和备注", frozen=None, window=None):
    client = StubClient([StubResponse([TextBlock("Done.")], "end_turn")])
    monkeypatch.setattr(agent, "create_llm_client", lambda *_: client)
    settings = ModelSettings("openai", "http://localhost/v1", "fixture", "", context_window=window)
    entry = {"question": question, "query_results": results,
             "run_stats": {"partial_analysis": {"summary_context": frozen}} if frozen else {}}
    original = deepcopy(entry)
    recovery.resume_summary(entry, settings)
    assert entry == original
    request, = client.messages.calls
    assert not request.get("tools")
    assert estimate_input(request) <= input_budget(window, request["max_tokens"])
    text = request["messages"][0]["content"]
    prompt, saved = text.split("\n\nSaved query previews:\n")
    assert len(saved.encode("utf-8")) <= MODEL_RESULTS_TOTAL_BYTES
    return prompt, [json.loads(line) for line in saved.split("\n")]


def test_pending_option_and_only_confirmed_field_semantics_are_bound_to_original_query(monkeypatch):
    goal = "分析本月销售额"
    task = bind_state_to_turn(select_working(goal, [], None)["next"], 4)
    clarify = "按已结算订单，还是全部下单记录？"
    task["pending"] = {"question": clarify, "turn_id": 9}
    choice = select_working("第一个", [], task)
    fields = {
        2: [
            {"table": "sales", "column": "paid", "unit": "分", "role": "measure",
             "aggregation": "sum", "status": "user_confirmed", "sample": "不要发送字段样例"},
            {"table": "sales", "column": "cost", "unit": "厘", "status": "unit_confirmed",
             "aggregation": "avg", "role": "dimension"},
            {"table": "sales", "column": "suggestion", "unit_hint": "美元", "status": "auto_applied"},
        ]
    }
    snapshot = recovery.capture_summary_context(choice["send"], None, next_state=choice["next"],
                                                 query_fields=fields)
    assert snapshot["source_turn_ids"] == [4, 9]
    fields[2][0]["unit"] = "美元"
    prompt, (result,) = _request(monkeypatch, [
        {"status": "error", "sql": "SELECT missing"},
        _result([[26590, ""]], "SELECT sum(paid), sum(cost) FROM sales"),
    ], question="第一个", frozen=json.loads(json.dumps(snapshot)))
    assert result["evidence_ref"] == "[[query:2]]"
    assert all(token in prompt for token in (goal, "第一个", clarify, "paid", "分", "厘", "measure", "sum"))
    assert all(token not in prompt for token in ("美元", "不要发送字段样例", "suggestion", '"dimension"', "avg"))
    assert '"query_indices":[2]' in prompt


def test_unanswered_pending_question_does_not_become_a_confirmed_decision():
    task = bind_state_to_turn(select_working("本月销售额", [], None)["next"], 2)
    task["pending"] = {"question": "按下单还是实付？", "turn_id": 3}
    continuation = select_working("那去年呢？", [], task)
    saved = recovery.capture_summary_context(task, None, next_state=continuation["next"])
    assert "按下单还是实付" not in str(saved)
    assert saved["source_turn_ids"] == [2]


def test_single_wide_row_and_where_after_character_250_survive_when_budget_allows(monkeypatch):
    sql = "SELECT total, note FROM sales /*" + "a" * 385 + "*/ WHERE status='paid'"
    row = [26590, "备注" * 600]
    _, (result,) = _request(monkeypatch, [_result([row], sql)])
    assert result["rows"] == [row] and not result["truncated"]
    assert result["sql"] == sql and not result["sql_truncated"]


def test_sql_preview_has_its_own_truncation_flag_even_when_rows_are_complete(monkeypatch):
    sql = "SELECT total, note FROM sales /*" + "a" * 5000 + "*/ WHERE status='paid'"
    _, (result,) = _request(monkeypatch, [_result([[1, "A"]], sql)])
    assert result["sql_truncated"] and len(result["sql"]) < result["original_sql_chars"] == len(sql)
    assert result["rows"] == [[1, "A"]] and not result["truncated"]


def test_tight_budget_preserves_single_wide_row_alongside_reducible_results(monkeypatch):
    records = [_result([[i, "长" * 60] for i in range(100)]), _result([[26590, "备注" * 600]]),
               _result([[i, "长" * 60] for i in range(80)])]
    _, previews = _request(monkeypatch, records, window=5200)
    assert [result["evidence_ref"] for result in previews] == [f"[[query:{i}]]" for i in (1, 2, 3)]
    assert previews[1]["rows"] == records[1]["rows"]
    for index in [0, 2]:
        assert previews[index]["rows"] and previews[index]["truncated"]
        assert previews[index]["original_returned_rows"] == len(records[index]["rows"])


def test_oversize_evidence_is_not_summarized_as_an_empty_query(monkeypatch):
    monkeypatch.setattr(agent, "create_llm_client", lambda *_: pytest.fail("No useful evidence fits"))
    with pytest.raises(ContextBudgetExceeded):
        recovery.resume_summary({"question": "备注", "query_results": [_result([[1, "长" * 3000]])]},
                                ModelSettings("openai", "http://localhost/v1", "fixture", ""))
    _, (empty,) = _request(monkeypatch, [_result([])])
    assert not empty["rows"] and empty["truncated"] is False
