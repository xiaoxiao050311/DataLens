"""Runtime database selection must never fall back to a bundled business fixture."""

import importlib
import json
import sqlite3

import pytest

from sql_agent import server


def test_mcp_server_has_no_implicit_database_when_environment_is_unset(monkeypatch):
    original_path = server.DB_PATH
    monkeypatch.delenv("SQL_AGENT_DB", raising=False)
    try:
        importlib.reload(server)

        assert server.DB_PATH is None
        with pytest.raises(FileNotFoundError, match="Set SQL_AGENT_DB"):
            server._connect()
        assert server.get_schema() == "Schema Error: Selected database is unavailable."
    finally:
        # Keep the imported module stable for other tests in this process.
        server.DB_PATH = original_path


def test_mcp_schema_response_has_a_strict_prompt_size_limit(monkeypatch, tmp_path):
    from sql_agent import server

    db_path = tmp_path / "oversized-schema.db"
    connection = sqlite3.connect(db_path)
    # Keep each CREATE TABLE statement below SQLite's SQL length limit while
    # making the aggregate schema exceed the prompt budget.
    for index in range(1600):
        connection.execute(
            f'CREATE TABLE "schema_table_{index:04d}" ("id" INTEGER)'
        )
    connection.commit()
    connection.close()

    monkeypatch.setattr(server, "DB_PATH", db_path)
    schema = server.get_schema()
    assert schema.startswith("Schema catalog:")
    assert len(schema.encode("utf-8")) <= 4096
    page = json.loads(schema.split("\n", 1)[1])
    assert len(page["tables"]) == page["next_offset"] == 64
    next_page = server.get_schema(offset=page["next_offset"])
    assert len(next_page.encode("utf-8")) <= 4096
    next_names = json.loads(next_page.split("\n", 1)[1])["tables"]
    assert next_names[0] == "schema_table_0064"
    assert set(next_names).isdisjoint(page["tables"])
    selected = server.get_schema(tables=["schema_table_1599"])
    assert selected.startswith("Selected schema:")
    assert json.loads(selected.split("\n", 1)[1])["tables"] == [
        {"table": "schema_table_1599", "columns": [["id", "INTEGER"]]}
    ]

@pytest.mark.asyncio
async def test_mcp_advertises_datalens_without_changing_tool_names(tmp_path):
    from fastmcp import Client

    from sql_agent.agent import _stdio_transport
    from sql_agent.sql_result import decode_sql_result

    db_path = tmp_path / "brand-probe.db"
    sqlite3.connect(db_path).close()

    async with Client(_stdio_transport(db_path)) as client:
        handshake = await client.initialize()
        assert handshake.serverInfo.name == "DataLens"
        assert {tool.name for tool in await client.list_tools()} == {"get_schema", "run_sql"}
        reply = await client.call_tool("run_sql", {"query": "SELECT 1"})
        result = decode_sql_result(reply.content[0].text)
        assert result["status"] == "success"
        assert result["rows"] == [[1]]
