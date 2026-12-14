import pytest

from fastapi.testclient import TestClient

from sql_agent import agent
from sql_agent.sources import SourceStore
from sql_agent.sql_result import encode_sql_result
from sql_agent.web import create_app
from tests.test_agent_graph import StubClient, StubResponse, TextBlock, ToolUseBlock


def test_successful_query_survives_model_failure_and_summary_resumes_without_sql(tmp_path, monkeypatch):
    source = SourceStore(tmp_path / "sources").import_file("sales.csv", b"paid\n30\n", "Fixture")
    db = tmp_path / "history.db"
    calls = []

    async def mock_mcp(name, args, path):
        calls.append(name)
        if name == "get_schema":
            return "CREATE TABLE sales(paid INTEGER)"
        return encode_sql_result(status="success", duration_ms=1, columns=["total"], rows=[[30]])

    monkeypatch.setattr(agent, "mcp_tool_runner", mock_mcp)
    interrupted = StubClient([
        StubResponse([ToolUseBlock("get_schema", {})], "tool_use"),
        StubResponse([ToolUseBlock("run_sql", {"query": "SELECT sum(paid) FROM sales"})], "tool_use"),
    ])
    original_create = interrupted.messages.create
    def fail_summary(**kwargs):
        if len(interrupted.messages.calls) >= 2:
            raise TimeoutError("fixture summary timeout")
        return original_create(**kwargs)
    interrupted.messages.create = fail_summary
    monkeypatch.setattr(agent, "create_llm_client", lambda *_: interrupted)
    with TestClient(create_app(db), base_url="http://localhost") as api:
        response = api.post("/api/query", json={"question": "销售额是多少", "source_id": source["id"]})
    assert response.status_code == 200, response.text
    partial = response.json()
    assert partial["run_stats"]["partial_analysis"]["status"] == "incomplete"
    assert partial["query_results"][0]["rows"] == [[30]]
    assert calls == ["get_schema", "run_sql"]

    summarizer = StubClient([StubResponse([TextBlock("销售额为 30。[[query:1]]")], "end_turn")])
    monkeypatch.setattr(agent, "create_llm_client", lambda *_: summarizer)
    with TestClient(create_app(db), base_url="http://localhost") as api:
        resumed = api.post(f"/api/history/{partial['id']}/resume-summary", json={})
        assert resumed.status_code == 200, resumed.text
        duplicate = api.post(f"/api/history/{partial['id']}/resume-summary", json={})
        assert duplicate.status_code == 409, duplicate.text
    assert resumed.json()["id"] == partial["id"]
    assert resumed.json()["query_results"] == partial["query_results"]
    assert resumed.json()["answer"] == "销售额为 30。[[query:1]]"
    assert "partial_analysis" not in resumed.json()["run_stats"]
    assert len(summarizer.messages.calls) == 1
    assert not summarizer.messages.calls[0].get("tools")
    assert calls == ["get_schema", "run_sql"]


def test_context_budget_after_sql_still_saves_evidence(tmp_path, monkeypatch):
    from sql_agent.model_settings import ModelSettings, ModelSettingsStore
    source = SourceStore(tmp_path / "sources").import_file("items.csv", b"note\nexample\n", "Fixture")
    settings = ModelSettings("openai", "http://localhost/v1", "fixture", "", context_window=4096)
    monkeypatch.setattr(ModelSettingsStore, "current", lambda _: (settings, "local"))
    stub = StubClient([
        StubResponse([ToolUseBlock("get_schema", {})], "tool_use"),
        StubResponse([ToolUseBlock("run_sql", {"query": "SELECT note FROM items"})], "tool_use"),
    ])
    monkeypatch.setattr(agent, "create_llm_client", lambda *_: stub)
    async def mcp(name, args, path):
        if name == "get_schema":
            return "CREATE TABLE items(note TEXT)"
        return encode_sql_result(status="success", duration_ms=1, columns=["note"],
                                 rows=[["synthetic" * 30] for _ in range(100)])
    monkeypatch.setattr(agent, "mcp_tool_runner", mcp)
    with TestClient(create_app(tmp_path / "history.db"), base_url="http://localhost") as api:
        r = api.post("/api/query", json={"question":"Show item notes", "source_id":source["id"]})
        assert r.status_code == 200, r.text
        assert r.json()["run_stats"]["partial_analysis"]["status"] == "incomplete"
        assert len(r.json()["query_results"][0]["rows"]) == 100
    assert len(stub.messages.calls) == 2


def test_stop_after_sql_returns_the_already_saved_turn(tmp_path, monkeypatch):
    import json
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from sql_agent.history import HistoryStore

    source = SourceStore(tmp_path / "sources").import_file("items.csv", b"note\nexample\n", "Fixture")
    db = tmp_path / "history.db"
    entered, release = threading.Event(), threading.Event()
    stub = StubClient([
        StubResponse([ToolUseBlock("get_schema", {})], "tool_use"),
        StubResponse([ToolUseBlock("run_sql", {"query":"SELECT note FROM items"})], "tool_use"),
    ])
    original = stub.messages.create
    def model(**args):
        if len(stub.messages.calls) == 2:
            entered.set()
            if not release.wait(5):
                raise RuntimeError("test timeout")
        return original(**args)
    stub.messages.create = model
    monkeypatch.setattr(agent, "create_llm_client", lambda *_: stub)

    async def mcp(name, args, path):
        if name == "get_schema":
            return "CREATE TABLE items(note TEXT)"
        return encode_sql_result(status="success", duration_ms=1, columns=["note"], rows=[["example"]])
    monkeypatch.setattr(agent, "mcp_tool_runner", mcp)
    with TestClient(create_app(db), base_url="http://localhost") as api, ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(api.post, "/api/query/stream",
                             json={"question":"Show item notes","source_id":source["id"]})
        try:
            assert entered.wait(6)
            saved = HistoryStore(db).recent()[0]
            run_id = saved["run_stats"]["partial_analysis"]["run_id"]
            stopped = api.post(f"/api/query/stream/{run_id}/cancel", json={})
            assert stopped.status_code == 200, stopped.text
            assert stopped.json()["stopped"]
        finally:
            release.set()
        events = [json.loads(line[6:]) for line in future.result(timeout=6).text.splitlines() if line.startswith("data: ")]
        assert events[-1]["type"] == "finished"
        assert events[-1]["result"]["id"] == saved["id"]
        assert events[-1]["result"]["query_results"][0]["rows"] == [["example"]]
        assert "partial_analysis" in events[-1]["result"]["run_stats"]


def test_complex_plan_stays_paused_with_evidence_until_manual_summary(tmp_path, monkeypatch):
    source = SourceStore(tmp_path / "sources").import_file("sales.csv", b"paid\n30\n", "Fixture")
    db = tmp_path / "history.db"
    calls = []
    async def mock_mcp(name, args, path):
        calls.append(name)
        if name == "get_schema":
            return "CREATE TABLE sales(paid INTEGER)"
        return encode_sql_result(status="success", duration_ms=1, columns=["total"], rows=[[30]])
    monkeypatch.setattr(agent, "mcp_tool_runner", mock_mcp)
    interrupted = StubClient([
        StubResponse([ToolUseBlock("get_schema", {})], "tool_use"),
        StubResponse([ToolUseBlock("run_sql", {"query":"SELECT sum(paid) FROM sales"})], "tool_use"),
    ])
    original = interrupted.messages.create
    def stop_after_sql(**kwargs):
        if len(interrupted.messages.calls) >= 2:
            raise TimeoutError("fixture summary timeout")
        return original(**kwargs)
    interrupted.messages.create = stop_after_sql
    monkeypatch.setattr(agent, "create_llm_client", lambda *_: interrupted)
    with TestClient(create_app(db), base_url="http://localhost") as api:
        reply = api.post("/api/query", json={"question":"帮我分析今年销售额下降的原因，并对比地区和品类", "source_id":source["id"]})
    assert reply.status_code == 200, reply.text
    saved = reply.json()
    plan = saved["run_stats"]["analysis_plan"]
    assert plan["status"] == "paused"
    assert [1] in [step["query_indices"] for step in plan["steps"]]
    assert plan["steps"][-1]["status"] != "completed"
    summary = StubClient([StubResponse([TextBlock("已保存的样本总额为 30。[[query:1]]")], "end_turn")])
    monkeypatch.setattr(agent, "create_llm_client", lambda *_: summary)
    with TestClient(create_app(db), base_url="http://localhost") as api:
        resumed = api.post(f"/api/history/{saved['id']}/resume-summary", json={})
    assert resumed.status_code == 200, resumed.text
    current = resumed.json()["run_stats"]["analysis_plan"]
    assert current["steps"][-1]["status"] == "completed"
    assert [1] in [step["query_indices"] for step in current["steps"]]
    assert calls == ["get_schema","run_sql"]


def test_known_failure_before_sql_explicitly_says_no_queries(tmp_path, monkeypatch):
    fixture = SourceStore(tmp_path / "sources").import_file("items.csv", b"amount\n10\n", "Fixture")
    stub = StubClient([])
    def fail_before_tools(**kwargs):
        raise TimeoutError("fixture model timeout")
    stub.messages.create = fail_before_tools
    monkeypatch.setattr(agent, "create_llm_client", lambda *_: stub)
    with TestClient(create_app(tmp_path / "history.db"), base_url="http://localhost") as api:
        r = api.post("/api/query", json={"question":"统计金额", "source_id":fixture["id"]})
        assert r.status_code == 502, r.text
        assert "本轮尚未执行 SQL" in r.json()["detail"]
        assert api.get("/api/history").json() == []


@pytest.mark.parametrize("delete_origin", [False, True])
def test_resume_keeps_original_effective_rules_after_user_edits_default_scope(tmp_path, monkeypatch, delete_origin):
    from sql_agent.history import HistoryStore

    source = SourceStore(tmp_path / "sources").import_file("sales.csv", b"paid\n30\n", "Fixture")
    db = tmp_path / "history.db"
    store = HistoryStore(db)
    store.initialize()
    goal = "分析实际成交额，以万元展示，保留两位小数"
    _, _, _, starter = store.chat_request_context(None, goal)
    first = store.append(None, None, goal, "无关旧回答不应发送", [], [], source_id=source["id"],
                         source_name=source["name"], run_stats={"working_context":starter["next"]})
    sid = first["session_id"]
    old = store.set_analysis_scope(sid, expected_id=None, topic="实际成交额", rules=["排除取消单", "按实付金额"])

    db_calls = []
    async def mcp(name, args, path):
        db_calls.append(name)
        if name == "get_schema":
            return "CREATE TABLE sales(paid INTEGER)"
        return encode_sql_result(status="success", duration_ms=1, columns=["total"], rows=[[300000]])
    monkeypatch.setattr(agent, "mcp_tool_runner", mcp)

    interrupted = StubClient([
        StubResponse([ToolUseBlock("get_schema", {})], "tool_use"),
        StubResponse([ToolUseBlock("run_sql", {"query":"SELECT sum(paid) FROM sales"})], "tool_use"),
    ])
    original = interrupted.messages.create
    def fail_summary(**kwargs):
        if len(interrupted.messages.calls) == 2:
            raise TimeoutError("fixture")
        return original(**kwargs)
    interrupted.messages.create = fail_summary
    monkeypatch.setattr(agent, "create_llm_client", lambda *_: interrupted)
    with TestClient(create_app(db), base_url="http://localhost") as api:
        failed = api.post("/api/query", json={"question":"那2025年呢？", "session_id":sid})
    assert failed.status_code == 200, failed.text
    turn = failed.json()
    assert "summary_context" not in turn["run_stats"]["partial_analysis"]
    assert "排除取消单" in str(interrupted.messages.calls[-1]["messages"])
    store.set_analysis_scope(sid, expected_id=old["id"], topic="实际成交额", rules=["按美元展示", "包含取消单"])

    if delete_origin:
        assert store.delete(first["id"])
    retry = StubClient([StubResponse([TextBlock("2025 年成交额为 30.00 万元。[[query:1]]")], "end_turn")])
    monkeypatch.setattr(agent, "create_llm_client", lambda *_: retry)
    with TestClient(create_app(db), base_url="http://localhost") as api:
        response = api.post(f"/api/history/{turn['id']}/resume-summary", json={})
    if delete_origin:
        assert response.status_code == 409, response.text
        assert not retry.messages.calls
        saved, _, _ = store.recovery_entry(turn["id"])
        assert "summary_context" not in saved["run_stats"]["partial_analysis"]
        assert saved["query_results"] == turn["query_results"]
        return
    assert response.status_code == 200, response.text
    assert len(retry.messages.calls) == 1
    payload = str(retry.messages.calls[0]["messages"])
    assert all(fragment in payload for fragment in ("那2025年呢？","排除取消单","按实付金额","以万元展示","保留两位小数"))
    assert all(fragment not in payload for fragment in ("按美元展示","包含取消单","无关旧回答"))
    assert not retry.messages.calls[0].get("tools")
    assert db_calls == ["get_schema", "run_sql"]
    assert response.json()["id"] == turn["id"]


def test_buffered_provider_truncation_keeps_checkpoint_incomplete(tmp_path, monkeypatch):
    import httpx
    import json
    from sql_agent.openai_compat import OpenAICompatibleClient

    source = SourceStore(tmp_path / "sources").import_file("sales.csv", b"paid\n30\n", "Fixture")
    db = tmp_path / "history.db"
    calls = []
    def provider(request):
        payload = json.loads(request.content)
        calls.append(payload)
        if len(calls) <= 2:
            name, arguments = (("get_schema", {}) if len(calls) == 1
                               else ("run_sql", {"query": "SELECT sum(paid) FROM sales"}))
            msg = {"content":None, "tool_calls":[{"id":str(len(calls)), "type":"function",
                   "function":{"name":name,"arguments":json.dumps(arguments)}}]}
            finish = "tool_calls"
        else:
            msg, finish = {"content":"被截断的结论片段"}, "length"
        return httpx.Response(200, json={"choices":[{"message":msg, "finish_reason":finish}]})

    async def mcp(name, args, path):
        if name == "get_schema":
            return "CREATE TABLE sales(paid INTEGER)"
        return encode_sql_result(status="success", duration_ms=1, columns=["total"], rows=[[30]])
    client = OpenAICompatibleClient("http://localhost/v1", "", "fixture", transport=httpx.MockTransport(provider))
    monkeypatch.setattr(agent, "create_llm_client", lambda *_: client)
    monkeypatch.setattr(agent, "mcp_tool_runner", mcp)
    with TestClient(create_app(db), base_url="http://localhost") as api:
        first = api.post("/api/query", json={"question":"统计销售额", "source_id":source["id"]})
        assert first.status_code == 200, first.text
        partial = first.json()
        assert partial["query_results"][0]["rows"] == [[30]]
        assert "被截断" not in partial["answer"]
        assert partial["run_stats"]["partial_analysis"]["status"] == "incomplete"
        resumed = api.post(f"/api/history/{partial['id']}/resume-summary", json={})
        assert resumed.status_code == 502, resumed.text
        assert not calls[-1].get("tools")
        saved = api.get("/api/history").json()[0]
        assert saved["id"] == partial["id"]
        assert saved["query_results"] == partial["query_results"]
        assert saved["run_stats"]["partial_analysis"]["status"] == "incomplete"


def test_recovered_short_choice_keeps_pending_pair_and_real_source_unit(tmp_path, monkeypatch):
    source = SourceStore(tmp_path / "sources").import_file(
        "sales.csv", b"paid_cents,status\n1200,completed\n", "Fixture"
    )
    db = tmp_path / "history.db"
    profile = {"tables":[{"name":"sales","columns":[
        {"name":"paid_cents","storage_type":"INTEGER","semantic":{"role":"measure","status":"confirmed","unit":"CNY分"}},
        {"name":"status","storage_type":"TEXT","semantic":{"role":"dimension","status":"confirmed","unit":"无关字段单位"}},
    ]}]}
    monkeypatch.setattr(SourceStore, "profile", lambda *_a, **_kw: profile)
    asked = "按已结算订单还是所有下单记录？"
    first = StubClient([StubResponse([ToolUseBlock("ask_clarification", {"question":asked})], "tool_use")])
    monkeypatch.setattr(agent, "create_llm_client", lambda *_: first)
    with TestClient(create_app(db), base_url="http://localhost") as api:
        start = api.post("/api/query", json={"question":"今年销售额是多少？","source_id":source["id"]})
    assert start.status_code == 200, start.text
    sid = start.json()["session_id"]
    db_calls = []
    async def mcp(name, args, path):
        db_calls.append(name)
        if name == "get_schema":
            return "CREATE TABLE sales(paid_cents INTEGER,status TEXT)"
        return encode_sql_result(status="success",duration_ms=1,columns=["total"],rows=[[1200]])
    monkeypatch.setattr(agent, "mcp_tool_runner", mcp)
    broken = StubClient([
        StubResponse([ToolUseBlock("get_schema", {})],"tool_use"),
        StubResponse([ToolUseBlock("run_sql",{"query":"SELECT SUM(paid_cents) AS total FROM sales WHERE status='completed'"})],"tool_use")
    ])
    create = broken.messages.create
    def fail(**kwargs):
        if len(broken.messages.calls) >= 2:
            raise TimeoutError("fixture truncation")
        return create(**kwargs)
    broken.messages.create = fail
    monkeypatch.setattr(agent, "create_llm_client", lambda *_: broken)
    with TestClient(create_app(db), base_url="http://localhost") as api:
        response = api.post("/api/query", json={"question":"第一个","session_id":sid})
    assert response.status_code == 200, response.text
    partial = response.json()
    assert partial["run_stats"]["partial_analysis"]["status"] == "incomplete"
    recovered = StubClient([StubResponse([TextBlock("已结算订单金额为 1200 分。[[query:1]]")],"end_turn")])
    monkeypatch.setattr(agent,"create_llm_client",lambda *_:recovered)
    with TestClient(create_app(db), base_url="http://localhost") as api:
        done = api.post(f"/api/history/{partial['id']}/resume-summary",json={})
    assert done.status_code == 200, done.text
    body = str(recovered.messages.calls[-1]["messages"])
    assert asked in body and "第一个" in body
    assert "CNY分" in body and "无关字段单位" not in body
    assert db_calls == ["get_schema","run_sql"]
    from sql_agent.history import HistoryStore
    _, _, _, next_plan = HistoryStore(db).chat_request_context(sid, "那去年呢？")
    assert next_plan["send"]
    assert next_plan["send"]["pending"] is None
    assert any(d["text"] == "第一个" for d in next_plan["send"]["decisions"])
