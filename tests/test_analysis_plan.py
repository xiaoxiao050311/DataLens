"""Only recorded schema, successful evidence and a final response advance the plan."""
import json

import pytest
from fastapi.testclient import TestClient

from sql_agent import agent
from sql_agent.execution import ExecutionTrace
from sql_agent.sources import SourceStore
from sql_agent.sql_result import encode_sql_result
from sql_agent.web import create_app
from tests.test_agent_graph import StubClient, StubResponse, TextBlock, ToolUseBlock


WHY = "为什么今年销售额下降了？"
QUERY = "SELECT sum(paid) FROM sales"


def _tool(name, args):
    return StubResponse([ToolUseBlock(name, args)], "tool_use")


def _text(answer, reason="end_turn"):
    return StubResponse([TextBlock(answer)], reason)


def _source(tmp_path):
    return SourceStore(tmp_path / "sources").import_file("sales.csv", b"paid\n30\n", "Fixture")["id"]


def _stub(monkeypatch, responses):
    db_calls = []
    model = StubClient(responses)
    monkeypatch.setattr(agent, "create_llm_client", lambda *_: model)

    async def mcp(name, args, path):
        db_calls.append(name)
        if name == "get_schema":
            if args.get("offset"):
                return "Schema catalog:\nsales"
            return "CREATE TABLE sales(paid INTEGER)"
        if "missing" in args["query"]:
            return encode_sql_result(status="error", duration_ms=1, error="Missing column",
                                     error_code="QUERY_INVALID", retryable=True)
        return encode_sql_result(status="success", duration_ms=1,
                                 columns=["private_column"], rows=[[87654321]])

    monkeypatch.setattr(agent, "mcp_tool_runner", mcp)
    return model, db_calls


def _stream(api, source, question):
    response = api.post("/api/query/stream", json={"question": question, "source_id": source})
    assert response.status_code == 200, response.text
    return [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]


def _states(snapshot):
    return [s["status"] for s in snapshot["steps"]]


def test_plan_precedes_model_and_is_bound_to_real_query_indices(tmp_path, monkeypatch):
    source = _source(tmp_path)
    model, calls = _stub(monkeypatch, [
        _tool("get_schema", {"offset": 1}), _tool("get_schema", {"tables": ["sales"]}),
        _tool("run_sql", {"query": "SELECT missing FROM sales"}),
        _tool("run_sql", {"query": QUERY}),
        _text("没有足够的对照期数据，不能判断下降原因。[[query:2]]"),
    ])
    with TestClient(create_app(tmp_path / "history.db"), base_url="http://localhost") as api:
        events = _stream(api, source, WHY)
        plans = [e["plan"] for e in events if e["type"] == "analysis_plan"]
        assert plans
        assert events[1]["type"] == "analysis_plan"
        assert [s["id"] for s in plans[0]["steps"]] == ["scope", "evidence", "summary"]
        assert _states(plans[0]) == ["running", "pending", "pending"]
        assert _states(plans[-1]) == ["completed"] * 3
        assert plans[-1]["status"] == "completed"
        assert plans[-1]["steps"][1]["query_indices"] == [2]
        assert all("归因已验证" not in p["steps"][1]["title"] for p in plans)
        assert any(_states(p) == ["completed", "completed", "running"] for p in plans)
        schema_starts = [i for i, e in enumerate(events) if e["type"] == "tool_start" and e["tool"] == "get_schema"]
        first_scope_complete = next(i for i, e in enumerate(events)
                                    if e["type"] == "analysis_plan" and _states(e["plan"])[0] == "completed")
        assert first_scope_complete > schema_starts[1]  # A list of table names is not field evidence.
        assert not any(s in str(plans) for s in [WHY, QUERY, "private_column", "87654321"])
        turn = events[-1]["result"]
        stats = turn["run_stats"]
        assert stats["analysis_plan"] == plans[-1]
        assert stats["tool_calls"] == 4 and stats["model_calls"] == 5
        assert not any(step["type"] == "analysis_plan" for step in stats["steps"])
        saved = api.get(f"/api/conversations/{turn['session_id']}").json()["turns"][-1]
        assert saved["run_stats"]["analysis_plan"] == plans[-1]
    assert len(model.messages.calls) == 5
    assert calls == ["get_schema"] * 2 + ["run_sql"] * 2


@pytest.mark.parametrize("question", [
    "hi", "今年销售额是多少？", "查一下本月订单总数", "What was total revenue?",
    "为什么我登录不了？", "销售额同比下降多少？", "什么是同比增长率？",
])
def test_simple_questions_do_not_receive_a_plan_or_extra_calls(monkeypatch, question):
    model, calls = _stub(monkeypatch, [_text("OK")])
    import asyncio

    trace = ExecutionTrace()
    asyncio.run(agent.run_agent(question, llm_client=model, interactive=True, event_sink=trace.record, verbose=False))
    assert "analysis_plan" not in trace.summary()
    assert len(model.messages.calls) == 1 and not calls


@pytest.mark.parametrize(("q", "responses"), [
    (WHY, [_tool("ask_clarification", {"question": "与哪个期间对比？"})]),
    ("Why did revenue decline this month?", [_text("No source evidence.")]),
    ("分析各地区销售额的差异，并找出主要原因", [
        _tool("get_schema", {}), _tool("run_sql", {"query": "SELECT missing FROM sales"}), _text("无数据")
    ]),
    (WHY, [_tool("get_schema", {}), _tool("run_sql", {"query": QUERY}), _text("未完成", "max_tokens")]),
])
async def test_no_false_completion_for_clarification_or_incomplete_evidence(monkeypatch, q, responses):
    model, _ = _stub(monkeypatch, responses)
    trace = ExecutionTrace()
    await agent.run_agent(q, llm_client=model, interactive=True, event_sink=trace.record, verbose=False)
    plan = trace.summary()["analysis_plan"]
    assert plan["status"] == "paused"
    assert _states(plan)[-1] != "completed"


def test_partial_plan_resumes_summary_from_saved_evidence_only(tmp_path, monkeypatch):
    source = _source(tmp_path)
    model, calls = _stub(monkeypatch, [_tool("get_schema", {}), _tool("run_sql", {"query": QUERY})])
    original = model.messages.create

    def fail_summary(**kwargs):
        if len(model.messages.calls) == 2:
            raise TimeoutError("offline simulated timeout")
        return original(**kwargs)

    model.messages.create = fail_summary
    path = tmp_path / "history.db"
    with TestClient(create_app(path), base_url="http://localhost") as api:
        data = api.post("/api/query", json={"question": WHY, "source_id": source}).json()
    paused = data["run_stats"]["analysis_plan"]
    assert paused["status"] == "paused"
    assert _states(paused) == ["completed", "completed", "paused"]
    assert paused["steps"][1]["query_indices"] == [1]
    summary = StubClient([_text("仅凭本次数据不能判定原因。[[query:1]]")])
    monkeypatch.setattr(agent, "create_llm_client", lambda *_: summary)
    with TestClient(create_app(path), base_url="http://localhost") as api:
        result = api.post(f"/api/history/{data['id']}/resume-summary", json={}).json()
    recovered = result["run_stats"]["analysis_plan"]
    assert recovered["status"] == "completed"
    assert _states(recovered) == ["completed"] * 3
    assert recovered["steps"][1]["query_indices"] == [1]
    assert calls == ["get_schema", "run_sql"]
    assert len(summary.messages.calls) == 1 and not summary.messages.calls[0].get("tools")
