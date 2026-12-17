from contextlib import closing
from importlib import import_module
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tomllib

import pytest


ROOT = Path(__file__).resolve().parents[1]


def test_canonical_release_and_console():
    config = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    project = config["project"]
    assert project["name"] == "datalens-agent"
    assert project["scripts"] == {"datalens": "datalens.cli:main"}
    assert config["tool"]["setuptools"]["packages"]["find"]["include"] == ["datalens", "datalens.*"]


def test_canonical_module_returns_version(tmp_path):
    proc = subprocess.run(
        [sys.executable, "-m", "datalens", "--version"],
        cwd=tmp_path, env={**os.environ, "PYTHONPATH": str(ROOT / "src"), "PYTHON_DOTENV_DISABLED": "1"},
        capture_output=True, text=True, timeout=30, check=True,
    )
    assert proc.stdout.strip() == "DataLens 1.0.0"


@pytest.mark.parametrize(
    ("module", "expected"),
    [
        ("datalens", ("usage: datalens", "--database", "--version")),
        ("datalens.evaluation", ("DataLens read-only policy regression", "--guardrails-only", "--output")),
    ],
)
def test_canonical_module_help(tmp_path, module, expected):
    proc = subprocess.run(
        [sys.executable, "-m", module, "--help"],
        cwd=tmp_path, env={**os.environ, "PYTHONPATH": str(ROOT / "src"), "PYTHON_DOTENV_DISABLED": "1"},
        capture_output=True, text=True, timeout=30, check=True,
    )
    for text in expected:
        assert text in proc.stdout


def test_canonical_web_app():
    from fastapi import FastAPI

    web = import_module("datalens.web")
    assert isinstance(web.app, FastAPI)
    assert web.app.title == "DataLens"
    assert callable(web.create_app)


def test_mcp_database_env(tmp_path, monkeypatch):
    from fastmcp import Client
    from fastmcp.client.transports import StdioTransport
    from datalens.sql_result import decode_sql_result
    import asyncio

    path = tmp_path / "selected.db"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE metrics(value INTEGER)")
        db.execute("INSERT INTO metrics VALUES (42)")
    monkeypatch.delenv("SQL_AGENT_DB", raising=False)
    monkeypatch.delenv("DATALENS_DB", raising=False)
    monkeypatch.setenv("DATALENS_DB", str(path))

    async def verify():
        transport = StdioTransport(
            command=sys.executable,
            args=["-m", "datalens.server"],
            cwd=str(tmp_path),
            env={**os.environ, "PYTHONPATH": str(ROOT / "src"), "PYTHON_DOTENV_DISABLED": "1"},
        )
        async with Client(transport) as client:
            assert (await client.initialize()).serverInfo.name == "DataLens"
            result = await client.call_tool("run_sql", {"query": "SELECT value FROM metrics"})
            assert decode_sql_result(result.content[0].text)["rows"] == [[42]]

    asyncio.run(verify())


def test_legacy_database_setting_is_ignored(monkeypatch):
    from datalens.compat import configured_database_path

    monkeypatch.setenv("SQL_AGENT_DB", "legacy.db")
    monkeypatch.delenv("DATALENS_DB", raising=False)
    assert configured_database_path() is None
    monkeypatch.setenv("DATALENS_DB", "selected.db")
    assert configured_database_path() == "selected.db"
    monkeypatch.setenv("DATALENS_DB", "")
    assert configured_database_path() == ""


def test_public_release_version_matches_package_and_openapi(tmp_path):
    from fastapi.testclient import TestClient

    from datalens import __version__
    from datalens.web import create_app

    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert project["version"] == __version__ == "1.0.0"
    with TestClient(create_app(tmp_path / "history.db"), base_url="http://127.0.0.1") as client:
        response = client.get("/openapi.json")
        assert response.status_code == 200
        assert response.json()["info"] == {"title": "DataLens", "version": "1.0.0"}
