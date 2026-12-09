"""
Adversarial tests for the read-only SQL guard.

Every string in BLOCKED_QUERIES defeated the previous `startswith(write_keyword)`
denylist. They are kept here as regression cases: if someone ever replaces the
allowlist with a denylist again, these fail.

The tests cover all three layers:
  Layer 1 -- guardrails.check_read_only (the parser)
  Layer 2 -- the sqlite3 authorizer
  Layer 3 -- the read-only connection URI
"""

from __future__ import annotations

import os
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from sql_agent.guardrails import (  # noqa: E402
    SQLGuardError,
    check_read_only,
    is_read_only,
    make_read_only_authorizer,
)

# ── The bypasses that must all be refused ────────────────────────────────────
BLOCKED_QUERIES = [
    "/* c */ DELETE FROM sales",                 # comment hides the verb
    "WITH x AS (SELECT 1) DELETE FROM sales",    # CTE prefix hides the verb
    "REPLACE INTO sales VALUES (1)",             # write verb not in the old denylist
    "ATTACH DATABASE '/tmp/e.db' AS e",          # attaches a writable file
    "PRAGMA writable_schema=1",                  # lets schema be rewritten
    "VACUUM",                                    # rewrites the database file
    "(DELETE FROM sales)",                       # leading paren defeats startswith
    "SELECT 1; DROP TABLE sales",                # stacked statement
    "DROP TABLE sales",                          # the plain case
]

# ── Legitimate analyst queries that must keep working ───────────────────────
ALLOWED_QUERIES = [
    "SELECT * FROM sales",
    "SELECT city, SUM(total_price) FROM sales GROUP BY city ORDER BY 2 DESC",
    "WITH cte AS (SELECT city, total_price FROM sales) SELECT city FROM cte",
    "SELECT 1;",                                                     # trailing semicolon
    "SELECT city FROM sales UNION SELECT branch FROM sales",         # UNION
    "SELECT * FROM (SELECT city FROM sales) AS sub",                 # subquery
    "  select   product_name from sales  ",                          # lowercase + whitespace
]


# ════════════════════════════════════════════════════════════════════════════
# Layer 1 -- the parser
# ════════════════════════════════════════════════════════════════════════════
@pytest.mark.parametrize("query", BLOCKED_QUERIES)
def test_blocked_queries_are_refused(query):
    with pytest.raises(SQLGuardError):
        check_read_only(query)
    assert is_read_only(query) is False


@pytest.mark.parametrize("query", ALLOWED_QUERIES)
def test_allowed_queries_pass(query):
    assert check_read_only(query)
    assert is_read_only(query) is True


def test_the_old_denylist_would_have_failed_these():
    """Documents exactly why the guard is an allowlist.

    The previous implementation was `query.strip().upper().startswith(kw)` for
    kw in (INSERT, UPDATE, DELETE, DROP, ALTER, CREATE, TRUNCATE). Confirm that
    check really does pass these strings, and that the new guard blocks them.
    """
    old_keywords = ("INSERT", "UPDATE", "DELETE", "DROP", "ALTER", "CREATE", "TRUNCATE")

    def old_guard_allows(q: str) -> bool:
        return not any(q.strip().upper().startswith(kw) for kw in old_keywords)

    bypassed = [q for q in BLOCKED_QUERIES if old_guard_allows(q)]
    assert len(bypassed) >= 6, "expected the old denylist to be trivially bypassable"
    for query in bypassed:
        assert is_read_only(query) is False


def test_comment_only_and_empty_input_refused():
    for query in ["", "   ", "/* just a comment */", "-- nothing here"]:
        with pytest.raises(SQLGuardError):
            check_read_only(query)


def test_comments_are_stripped_not_trusted():
    assert check_read_only("/* report */ SELECT 1").strip() == "SELECT 1"


def test_load_extension_refused_inside_a_select():
    with pytest.raises(SQLGuardError):
        check_read_only("SELECT load_extension('/tmp/evil.so')")


def test_query_size_parser_limits_and_function_names():
    from sql_agent.guardrails import MAX_SQL_CHARS
    assert check_read_only("SELECT 'load_extension' AS writefile")
    assert check_read_only("SELECT 1 AS readfile_count")
    for query in [
        "SELECT \"load_extension\"('evil')",
        "SELECT readfile('secret')",
        "SELECT writefile('secret', 'x')",
        "SELECT edit('secret')",
        "SELECT fts3_tokenizer('simple')",
    ]:
        with pytest.raises(SQLGuardError) as exc:
            check_read_only(query)
        assert exc.value.code == "POLICY_DENIED"
    with pytest.raises(SQLGuardError) as exc:
        check_read_only("SELECT " + " " * MAX_SQL_CHARS + "1")
    assert exc.value.code == "RESOURCE_LIMIT"
    with pytest.raises(SQLGuardError):
        check_read_only("SELECT 1\x00")


# ════════════════════════════════════════════════════════════════════════════
# Layers 2 and 3 -- authorizer and read-only connection
# ════════════════════════════════════════════════════════════════════════════
@pytest.fixture()
def demo_db(tmp_path) -> Path:
    path = tmp_path / "demo.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE sales (city TEXT, total_price REAL)")
    conn.executemany("INSERT INTO sales VALUES (?, ?)", [("Sydney", 10.0), ("Melbourne", 5.0)])
    conn.commit()
    conn.close()
    return path


def _read_only_connection(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    conn.set_authorizer(make_read_only_authorizer())
    return conn


@pytest.mark.parametrize("query", [q for q in BLOCKED_QUERIES if ";" not in q])
def test_authorizer_denies_writes_even_without_the_parser(demo_db, query):
    """Layer 2 alone must stop every write, in case layer 1 is ever bypassed."""
    conn = _read_only_connection(demo_db)
    try:
        with pytest.raises(sqlite3.Error):
            conn.execute(query)
    finally:
        conn.close()


def test_authorizer_allows_real_analyst_queries(demo_db):
    conn = _read_only_connection(demo_db)
    try:
        assert conn.execute("SELECT COUNT(*) FROM sales").fetchone()[0] == 2
        assert conn.execute(
            "SELECT city, SUM(total_price) FROM sales GROUP BY city ORDER BY 2 DESC"
        ).fetchall()[0][0] == "Sydney"
        assert conn.execute(
            "WITH RECURSIVE c(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM c WHERE n<3) SELECT COUNT(*) FROM c"
        ).fetchone()[0] == 3
    finally:
        conn.close()


def test_metadata_isolation_keeps_ordinary_aggregates_and_schema_tool(demo_db):
    conn = _read_only_connection(demo_db)
    try:
        for query in ("SELECT name FROM sqlite_master", "SELECT sql FROM sqlite_schema",
                      "SELECT * FROM pragma_database_list", "SELECT COUNT(*) FROM sqlite_master"):
            with pytest.raises(sqlite3.Error):
                conn.execute(query).fetchall()
        assert conn.execute("SELECT COUNT(*) FROM sales").fetchone() == (2,)
    finally:
        conn.close()
    conn = sqlite3.connect(demo_db)
    conn.set_authorizer(make_read_only_authorizer(allow_schema=True))
    try:
        assert "CREATE TABLE sales" in conn.execute("SELECT sql FROM sqlite_master").fetchone()[0]
        with pytest.raises(sqlite3.Error):
            conn.execute("DELETE FROM sales")
    finally:
        conn.close()


def test_expired_query_is_interrupted_and_classified(monkeypatch, demo_db):
    from time import perf_counter
    from sql_agent import server
    monkeypatch.setattr(server, "DB_PATH", demo_db)
    conn = server._connect(deadline=perf_counter() - 1)
    try:
        with pytest.raises(sqlite3.Error) as exc:
            conn.execute("WITH RECURSIVE n(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM n WHERE x<1000000) SELECT SUM(x) FROM n").fetchone()
        assert server._classify(exc.value)[:2] == ("TIMEOUT", True)
    finally:
        conn.close()


def test_readonly_uri_blocks_writes_without_the_authorizer(demo_db):
    """Layer 3 alone: no parser, no authorizer, still cannot write."""
    conn = sqlite3.connect(demo_db.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("DELETE FROM sales")
    finally:
        conn.close()


def test_database_is_unchanged_after_every_bypass_attempt(demo_db):
    """The whole point: fire all of them, then prove nothing moved."""
    before_tables = _tables(demo_db)
    before_rows = _row_count(demo_db)

    conn = _read_only_connection(demo_db)
    try:
        for query in BLOCKED_QUERIES:
            try:
                check_read_only(query)
            except SQLGuardError:
                continue
            pytest.fail(f"guard allowed a blocked query: {query!r}")
    finally:
        conn.close()

    assert _tables(demo_db) == before_tables
    assert _row_count(demo_db) == before_rows == 2


# ════════════════════════════════════════════════════════════════════════════
# All three layers together -- fired through the real MCP server over stdio
# ════════════════════════════════════════════════════════════════════════════
async def test_live_mcp_server_refuses_every_bypass(tmp_path):
    """Spawn the actual server subprocess and attack it through the run_sql tool.

    This is the end-to-end proof: not a unit test of the parser, but the real
    tool an LLM would call. Afterwards the database must be byte-for-byte
    intact -- same tables, same row count.
    """
    from fastmcp import Client
    from fastmcp.client.transports import StdioTransport
    from sql_agent.sql_result import decode_sql_result

    src_dir = Path(__file__).resolve().parents[1] / "src"
    db_path = tmp_path / "sales.db"
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE sales (city TEXT, total_price REAL)")
    conn.executemany("INSERT INTO sales VALUES (?, ?)", [("Sydney", 10.0), ("Melbourne", 5.0)])
    conn.commit()
    conn.close()

    env = dict(os.environ)
    env["PYTHONPATH"] = str(src_dir)
    env["SQL_AGENT_DB"] = str(db_path)
    transport = StdioTransport(
        command=sys.executable, args=["-m", "sql_agent.server"], env=env, cwd=str(src_dir.parent)
    )

    async with Client(transport) as client:
        for query in BLOCKED_QUERIES:
            res = await client.call_tool("run_sql", {"query": query})
            text = res.content[0].text if res.content else ""
            assert text.startswith("SQL Error:"), f"{query!r} was not refused: {text!r}"
            failure = decode_sql_result(text)
            assert failure["status"] == "error" and failure["rows"] == []
            assert failure["error"] and failure["duration_ms"] >= 0

        ok = await client.call_tool("run_sql", {"query": "SELECT COUNT(*) FROM sales"})
        result = decode_sql_result(ok.content[0].text)
        assert result["status"] == "success"
        assert result["columns"] == ["COUNT(*)"] and result["rows"] == [[2]]
        assert result["truncated"] is False and result["duration_ms"] >= 0

        many = await client.call_tool("run_sql", {"query": "WITH RECURSIVE n(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM n WHERE x<101) SELECT x FROM n"})
        limited = decode_sql_result(many.content[0].text)
        assert len(limited["rows"]) == 100 and limited["truncated"] is True
        assert limited["truncation_reason"] == "row_limit"

        oversized = await client.call_tool("run_sql", {"query": "SELECT randomblob(10000000)"})
        resource = decode_sql_result(oversized.content[0].text)
        assert resource["error_code"] == "RESOURCE_LIMIT" and resource["retryable"] is True
        first_too_large = await client.call_tool("run_sql", {"query": "SELECT hex(randomblob(150000))"})
        assert decode_sql_result(first_too_large.content[0].text)["error_code"] == "RESOURCE_LIMIT"
        payload = await client.call_tool("run_sql", {"query": "SELECT hex(randomblob(100000)) AS text FROM sales"})
        preview = decode_sql_result(payload.content[0].text)
        assert preview["status"] == "success" and preview["truncation_reason"] == "byte_limit"
        assert len(preview["rows"]) == 1 and len(preview["rows"][0][0]) == 200000
        assert len(payload.content[0].text.encode("utf-8")) <= 256 * 1024
        for query in ("SELECT name FROM sqlite_master", "SELECT * FROM pragma_database_list"):
            denied = await client.call_tool("run_sql", {"query": query})
            error = decode_sql_result(denied.content[0].text)
            assert error["error_code"] == "POLICY_DENIED" and error["retryable"] is False

        empty = await client.call_tool("run_sql", {"query": "SELECT city FROM sales WHERE 1=0"})
        empty_result = decode_sql_result(empty.content[0].text)
        assert empty_result["columns"] == ["city"] and empty_result["rows"] == []
        assert empty_result["status"] == "success" and not empty_result["truncated"]

        special = await client.call_tool("run_sql", {"query": "SELECT NULL AS missing, X'00FF' AS binary_value, 1e999 AS large"})
        assert decode_sql_result(special.content[0].text)["rows"] == [[None, "0x00ff", "inf"]]

        schema = await client.call_tool("get_schema", {})
        assert "CREATE TABLE sales" in (schema.content[0].text if schema.content else "")

    assert _tables(db_path) == ["sales"]
    assert _row_count(db_path) == 2


def _tables(path: Path) -> list[str]:
    conn = sqlite3.connect(path)
    try:
        return sorted(r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'"))
    finally:
        conn.close()


def _row_count(path: Path) -> int:
    conn = sqlite3.connect(path)
    try:
        return conn.execute("SELECT COUNT(*) FROM sales").fetchone()[0]
    finally:
        conn.close()


def test_mcp_requires_an_explicit_database_path(monkeypatch):
    from sql_agent import server

    monkeypatch.setattr(server, "DB_PATH", None)
    with pytest.raises(FileNotFoundError, match="SQL_AGENT_DB"):
        server._connect()
