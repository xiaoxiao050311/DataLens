"""Runtime database selection must never fall back to a bundled business fixture."""

import importlib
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
    assert schema.startswith("Schema Error:")
    assert "64 KiB" in schema
