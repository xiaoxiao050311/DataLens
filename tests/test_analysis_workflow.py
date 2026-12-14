"""End-to-end analysis continuity through SSE, real read-only MCP and saved reports."""
import json

from fastapi.testclient import TestClient

from sql_agent import agent
from sql_agent.sources import SourceStore
from sql_agent.web import create_app
from tests.test_agent_graph import StubClient, StubResponse, TextBlock, ToolUseBlock


def test_clarify_then_analyze_and_export_saved_evidence(tmp_path, monkeypatch):
    initial = "Compare revenue for the last period"
    clarify = "Use paid amount or gross amount?"
    followup = "Use paid amount"
    sql = "SELECT SUM(paid) AS total_paid FROM metrics"
    model = StubClient([
        StubResponse([ToolUseBlock("ask_clarification", {"question": clarify}, "clarify")], "tool_use"),
        StubResponse([ToolUseBlock("get_schema", {}, "schema")], "tool_use"),
        StubResponse([ToolUseBlock("run_sql", {"query": sql}, "query")], "tool_use"),
        StubResponse([TextBlock("Total paid was 30 [[query:1]].")], "end_turn"),
        StubResponse([TextBlock("The earlier total was 30.")], "end_turn"),
    ])
    monkeypatch.setattr(agent, "create_llm_client", lambda *args, **kwargs: model)
    source_id = SourceStore(tmp_path / "sources").import_file(
        "metrics.csv", b"city,paid,gross\nA,10,15\nB,20,24\n", "Fixture"
    )["id"]

    def send(client, **payload):
        reply = client.post("/api/query/stream", json={"source_id": source_id, **payload})
        assert reply.status_code == 200, reply.text
        events = [json.loads(line.removeprefix("data: ")) for line in reply.text.splitlines()
                  if line.startswith("data: ")]
        assert events[-1]["type"] == "finished", events[-1]
        return events[-1]["result"], events

    cached_profile = tmp_path / "sources" / source_id / "profile.json"
    cached_profile.unlink()
    with TestClient(create_app(tmp_path / "history.db"), base_url="http://localhost") as client:
        saved = client.put("/api/model-catalog/provider", json={
            "name": "Fixture", "protocol": "openai", "base_url": "http://127.0.0.1:3425/v1",
            "models": ["local-fixture"]
        })
        assert saved.status_code == 200, saved.text
        provider_id = saved.json()["providers"][0]["id"]
        selection = {"model_provider_id": provider_id, "model_id": "local-fixture"}
        first, events = send(client, question=initial, **selection)
        assert first["answer"] == clarify
        assert first["query_results"] == []
        assert not any(event.get("tool") == "run_sql" for event in events)
        assert len(model.messages.calls) == 1
        assert not cached_profile.exists()
        model_context = next(e["context"] for e in events if e["type"] == "model_start")
        assert model_context["history_turns"] == 0
        assert model_context["schema_results"] == 0
        assert model_context["field_context"] is False
        assert model_context["tools"] == ["get_schema", "run_sql", "ask_clarification"]

        final, query_events = send(client, session_id=first["session_id"], question=followup, **selection)
        assert final["session_id"] == first["session_id"]
        assert final["answer"] == "Total paid was 30 [[query:1]]."
        assert final["query_results"][0]["rows"] == [[30]]
        assert final["query_results"][0]["sql"] == sql
        assert cached_profile.is_file()
        after_schema = model.messages.calls[2]["messages"]
        assert "Selected data-source field metadata" in str(after_schema[-1]["content"])
        stages = [event["type"] for event in query_events]
        assert stages.index("model_start") < stages.index("tool_start")
        assert "schema_start" not in stages
        contexts = [e["context"] for e in query_events if e["type"] == "model_start"]
        assert [c["schema_results"] for c in contexts] == [0, 1, 1]
        assert [c["field_context"] for c in contexts] == [False, True, True]
        assert [c["sql_rows"] for c in contexts] == [0, 0, 1]
        assert all(c["history_turns"] == 1 for c in contexts)
        assert "gross" not in json.dumps(contexts)
        assert "CREATE TABLE" not in json.dumps(contexts)
        messages = model.messages.calls[1]["messages"]
        assert any(initial in str(item["content"]) for item in messages)
        assert any(clarify in str(item["content"]) for item in messages)
        assert any(followup in str(item["content"]) for item in messages)
        session = client.get(f"/api/conversations/{final['session_id']}").json()
        assert [turn["answer"] for turn in session["turns"]] == [clarify, final["answer"]]
        assert [e["context"] for e in session["turns"][1]["run_stats"]["steps"]
                if e["type"] == "model_start"] == contexts
        report = client.get(f"/api/conversations/{final['session_id']}/turns/{final['id']}/export/html")
        assert report.status_code == 200
        assert "Total paid was 30 \uFF08\u67E5\u8BE2 1\uFF09." in report.text

        def unexpected_connection(*args):
            raise AssertionError("The follow-up launched a database process")

        monkeypatch.setattr(agent, "_stdio_transport", unexpected_connection)
        answer, events = send(client, session_id=final["session_id"], question="What was that total again?", **selection)
        assert answer["answer"] == "The earlier total was 30."
        assert answer["query_results"] == []
        assert not any(e["type"] in {"schema_start", "tool_start"} for e in events)
        assert "Historical database result samples" in str(model.messages.calls[-1]["messages"])


def test_chat_only_with_missing_profile_never_connects(tmp_path, monkeypatch):
    from sql_agent import sources

    source = SourceStore(tmp_path / "sources").import_file(
        "metrics.csv", b"paid\n30\n", "Fixture"
    )
    (tmp_path / "sources" / source["id"] / "profile.json").unlink()
    model = StubClient([
        StubResponse([TextBlock("Hello!")], "end_turn"),
        StubResponse([ToolUseBlock("ask_clarification", {"question": "Which period?"})], "tool_use"),
    ])
    monkeypatch.setattr(agent, "create_llm_client", lambda *args, **kwargs: model)
    accesses = []

    def blocked(*args, **kwargs):
        accesses.append(args)
        raise AssertionError("The chat opened a data connection")

    monkeypatch.setattr(agent, "_stdio_transport", blocked)
    monkeypatch.setattr(sources, "readonly_connection", blocked)

    with TestClient(create_app(tmp_path / "history.db"), base_url="http://localhost") as api:
        payload = {"question": "hi", "source_id": source["id"]}
        first = api.post("/api/query", json=payload)
        assert first.status_code == 200, first.text
        sid = first.json()["session_id"]
        cached = api.get(f"/api/sources/{source['id']}/profile?cached_only=true")
        assert cached.status_code == 200 and cached.json() is None
        third = api.post("/api/query/stream", json={**payload, "question": "Compare periods", "session_id": sid})
        assert "Which period?" in third.text
        events = [json.loads(line.removeprefix("data: ")) for line in third.text.splitlines()
                  if line.startswith("data: ")]
        assert not any(event["type"] in {"schema_start", "tool_start"} for event in events)
        assert events[-1]["result"]["answer"] == "Which period?"
    assert accesses == []


def test_chat_without_source_can_reply_and_save_without_offering_database_tools(tmp_path, monkeypatch):
    model = StubClient([
        StubResponse([TextBlock("Hello!")], "end_turn"),
        StubResponse([TextBlock("Import a data source first.")], "end_turn"),
    ])
    monkeypatch.setattr(agent, "create_llm_client", lambda *args, **kwargs: model)

    with TestClient(create_app(tmp_path / "history.db"), base_url="http://localhost") as api:
        first = api.post("/api/query", json={"question": "hi"})
        assert first.status_code == 200, first.text
        sid = first.json()["session_id"]
        detail = api.get(f"/api/conversations/{sid}").json()
        assert not detail["source_id"]
        follow = api.post("/api/query", json={"question": "Total sales?", "session_id": sid})
        assert follow.status_code == 200, follow.text
        assert follow.json()["session_id"] == sid
        assert follow.json()["query_results"] == []

    assert all(not call.get("tools") for call in model.messages.calls)


def test_context_payload_is_selected_by_task(tmp_path, monkeypatch):
    from sql_agent.history import HistoryStore
    from sql_agent.sql_result import decode_sql_result, encode_sql_result

    source = SourceStore(tmp_path / "sources").import_file(
        "metrics.csv", b"paid,region\n30,West\n", "Fixture"
    )
    history = HistoryStore(tmp_path / "history.db")
    history.initialize()
    sql = "SELECT 30 AS old_paid"
    old = decode_sql_result(encode_sql_result(status="success", duration_ms=1,
                                              columns=["old_paid"], rows=[[30]]))
    saved = history.append(None, None, "Total paid last month?", "Paid was 30 [[query:1]].",
                           [sql], [{"sql": sql, **old}], source_id=source["id"], source_name=source["name"])
    model = StubClient([
        StubResponse([TextBlock("Hello!")], "end_turn"),
        StubResponse([TextBlock("The earlier number was 30.")], "end_turn"),
        StubResponse([TextBlock("A different topic.")], "end_turn"),
        StubResponse([TextBlock("Fresh request.")], "end_turn"),
    ])
    monkeypatch.setattr(agent, "create_llm_client", lambda *args, **kwargs: model)
    with TestClient(create_app(tmp_path / "history.db"), base_url="http://localhost") as api:
        for question, session in [
            ("hi", saved["session_id"]),
            ("What was the earlier total again?", saved["session_id"]),
            ("Explain inventory turnover for inbound shipments.", saved["session_id"]),
            ("Hi, what was total paid?", None),
        ]:
            response = api.post("/api/query", json={"question": question, "source_id": source["id"],
                                                   "session_id": session})
            assert response.status_code == 200, response.text
    greeting, followup, new_topic, mixed = model.messages.calls
    assert greeting["messages"] == [{"role": "user", "content": "hi"}]
    assert not greeting.get("tools")
    assert "Selected data-source field metadata" not in greeting["system"]
    assert "old_paid" in str(followup["messages"])
    assert "Historical database result samples" in str(followup["messages"])
    assert "old_paid" not in str(new_topic["messages"])
    assert "Selected data-source field metadata" not in mixed["system"]
    assert "get_schema" in {tool["name"] for tool in mixed["tools"]}
    assert mixed["messages"][-1]["content"] == "Hi, what was total paid?"
