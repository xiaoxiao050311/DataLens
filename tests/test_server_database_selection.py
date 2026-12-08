"""Runtime database selection must never fall back to a bundled business fixture."""

import importlib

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
