"""Selective schema requests through the real read-only MCP server."""

import json
import sqlite3
from types import SimpleNamespace

import pytest

from sql_agent.agent import mcp_tool_runner, run_agent
from sql_agent.model_settings import ModelSettings
from sql_agent.sql_result import decode_sql_result


def _fixture(path):
    with sqlite3.connect(path) as db:
        # Approx. 33 KiB on purpose: below the old 64 KiB limit, but much
        # larger than this question needs and too large for small contexts.
        columns = ", ".join(f"field_{i:02d}_long_name INTEGER" for i in range(20))
        for index in range(58):
            db.execute(f"CREATE TABLE filler_{index:02d} ({columns})")
        db.execute("""CREATE TABLE "sales' verified" (id INTEGER PRIMARY KEY, total INTEGER)""")
        db.execute("""INSERT INTO "sales' verified" VALUES (1, 23), (2, 51)""")
        schema_bytes, = db.execute("SELECT SUM(length(sql)) FROM sqlite_master").fetchone()
        assert 32 * 1024 < schema_bytes < 36 * 1024


@pytest.mark.asyncio
async def test_wide_schema_is_bounded_and_selectively_inspected(tmp_path, monkeypatch):
    monkeypatch.setenv("PYTHON_DOTENV_DISABLED", "1")
    db_path = tmp_path / "wide.db"
    _fixture(db_path)
    before = db_path.read_bytes()
    name = "sales' verified"
    seen = []
    events = []
    successful = []

    def tool_reply(tool, arguments, uid):
        return SimpleNamespace(stop_reason="tool_use", content=[
            SimpleNamespace(type="tool_use", name=tool, input=arguments, id=uid)
        ])

    def create(**request):
        seen.append(request)
        if len(seen) == 1:
            definition = next(tool for tool in request["tools"] if tool["name"] == "get_schema")
            assert "tables" in definition["input_schema"]["properties"]
            return tool_reply("get_schema", {}, "directory")
        reply, = request["messages"][-1]["content"]
        if len(seen) == 2:
            catalog = json.loads(reply["content"].split("\n", 1)[1])
            assert name in catalog["tables"]
            assert "field_01_long_name" not in reply["content"]
            assert len(reply["content"].encode()) <= 4096
            return tool_reply("run_sql", {"query": "SELECT 123"}, "blocked")
        if len(seen) == 3:
            assert reply["is_error"] and "get_schema" in reply["content"]
            return tool_reply("get_schema", {"tables": [name]}, "selected")
        if len(seen) == 4:
            assert name in reply["content"] and "total" in reply["content"]
            assert "filler_" not in reply["content"]
            assert len(reply["content"].encode()) <= 6144
            return tool_reply("run_sql", {"query": """SELECT SUM(total) FROM "sales' verified" """}, "query")
        assert len(seen) == 5
        assert json.loads(reply["content"])["rows"] == [[74]]
        return SimpleNamespace(stop_reason="end_turn", content=[SimpleNamespace(type="text", text="74")])

    async def evidence_sink(index, outcomes):
        successful.append((index, list(outcomes)))

    result = await run_agent("What is the total in sales?", db_path=db_path, verbose=False,
                             llm_client=SimpleNamespace(messages=SimpleNamespace(create=create)),
                             model_settings=ModelSettings("anthropic", "https://api.anthropic.com", "stub",
                                                          context_window=8000),
                             interactive=True, stream_output=False, event_sink=events.append,
                             evidence_sink=evidence_sink)
    assert len(seen) == 5
    assert any(event.get("error_code") == "SCHEMA_REQUIRED" for event in events)
    assert result["query_results"][0]["rows"] == [[74]]
    assert successful == [(1, result["query_results"])]
    assert db_path.read_bytes() == before


@pytest.mark.asyncio
async def test_selected_schema_rejects_unknown_tables_without_relaxing_sql_permissions(tmp_path, monkeypatch):
    monkeypatch.setenv("PYTHON_DOTENV_DISABLED", "1")
    db_path = tmp_path / "small.db"
    with sqlite3.connect(db_path) as db:
        db.execute("CREATE TABLE sales (id INTEGER PRIMARY KEY)")
    full = await mcp_tool_runner("get_schema", {}, db_path)
    assert full == "CREATE TABLE sales (id INTEGER PRIMARY KEY)"
    unknown = await mcp_tool_runner("get_schema", {"tables": ["Sales"]}, db_path)
    assert unknown.startswith("Schema Request Error:")
    denied = await mcp_tool_runner("run_sql", {"query": "SELECT * FROM pragma_table_xinfo('sales')"}, db_path)
    assert decode_sql_result(denied)["error_code"] == "POLICY_DENIED"
