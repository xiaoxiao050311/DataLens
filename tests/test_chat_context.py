import json

from sql_agent.agent import _provider_messages
from sql_agent.context import HISTORY_BUDGET, MODEL_RESULTS_TOTAL_BYTES, basic_chat, chat_history
from sql_agent.semantic_context import build_semantic_context
from sql_agent.sql_result import decode_sql_result, encode_sql_result


def _result(columns, rows):
    return decode_sql_result(encode_sql_result(status="success", duration_ms=1,
                                               columns=columns, rows=rows))


def test_short_route_only_matches_entire_message():
    assert basic_chat("你好！")
    assert basic_chat("What can you do?")
    assert not basic_chat("你好，查一下销售额。")
    assert not basic_chat("第二个")
    assert not basic_chat("Hi, show me last month's sales.")


def test_picks_cited_historical_query_without_cutting_json():
    turns = [{
        "question": "What was net sales?",
        "answer": "Net sales were 20000 [[query:2]].",
        "query_results": [
            {"sql": "SELECT details", **_result(["details"], [["wide"*800]]*8)},
            {"sql": "SELECT 20000 AS net", **_result(["net"], [[20000]])},
        ],
    }]
    packed = chat_history(turns, "What was the earlier total again?")
    assert sum(len(m["content"]) for m in packed) <= HISTORY_BUDGET
    assert "[[query:2]]" not in packed[-1]["content"]
    sample = json.loads(packed[-1]["content"].splitlines()[-1])
    assert sample["historical_query"] == 2
    assert sample["rows"] == [[20000]]
    assert sample["sample_only"]


def test_field_ranking_picks_same_priority_column_before_budget_fills():
    profile = {"tables": [{"name": "metrics", "columns": [
        *({"name": f"other_{i}", "type": "INTEGER"} for i in range(99)),
        {"name": "net_sales", "type": "INTEGER"},
    ]}]}
    text = build_semantic_context(profile, max_chars=4_500, relevant_to="Show net sales")
    data = json.loads(text.splitlines()[-1])
    assert data["truncated"]
    assert data["fields"][0]["column"] == "net_sales"


def test_provider_previews_are_budgeted_without_changing_original_tool_results():
    replies = [
        {"type": "tool_result", "tool_use_id": f"t{i}", "content": json.dumps(
            {"evidence_ref": f"[[query:{i+1}]]", **_result(["note"], [["长"*1000] for _ in range(12)])},
            ensure_ascii=False)}
        for i in range(12)
    ]
    messages = [{"role": "user", "content": replies}]
    packed = _provider_messages(messages)[0]["content"]
    assert [block["tool_use_id"] for block in packed] == [block["tool_use_id"] for block in replies]
    assert sum(len(block["content"].encode("utf-8")) for block in packed) <= MODEL_RESULTS_TOTAL_BYTES
    last = json.loads(packed[-1]["content"])
    assert last["evidence_ref"] == "[[query:12]]"
    assert last["truncated"] and last["model_preview_only"]
    assert 0 < len(last["rows"]) < last["original_returned_rows"]
    assert len(json.loads(replies[-1]["content"])["rows"]) == 12


def test_numbered_history_does_not_match_calendar_or_borrow_old_query():
    old = {"question": "检查北部排名", "answer": "第一批 [[query:1]]",
           "query_results": [{"sql": "SELECT 1234 AS score", **_result(["score"], [[1234]])}]}
    latest = {"question": "检查南部排名", "answer": "没查到",
              "query_results": [{"status": "error"}]}
    assert "1234" not in str(chat_history([old], "查询 1 月销售额"))
    assert "1234" not in str(chat_history([old], "查询 3 月 21 日之前的销售额"))
    assert "1234" not in str(chat_history([old], "Show revenue for the previous month"))
    assert "1234" not in str(chat_history([old, latest], "刚刚查询 1 返回了什么？"))


def test_short_clarification_keeps_the_whole_recent_choice_chain():
    turns = [
        {"question": "查各门店收入走势", "answer": "要按开票还是实收？", "query_results": []},
        {"question": "按实收", "answer": "看哪个时间段？", "query_results": []},
    ]
    packed = chat_history(turns, "今年")
    assert [m["content"] for m in packed] == ["查各门店收入走势", "要按开票还是实收？", "按实收", "看哪个时间段？"]


def test_new_period_short_followup_keeps_the_prior_question_without_old_rows():
    turns = [{"question": "今年各门店销售额是多少", "answer": "已查出全年门店合计",
              "query_results": [{"sql": "SELECT 4321 AS sales_value", **_result(["sales_value"], [[4321]])}]}]
    for question in ("那去年呢？", "What about last year?"):
        messages = chat_history(turns, question)
        assert messages[0]["content"] == turns[0]["question"]
        assert "4321" not in str(messages)
