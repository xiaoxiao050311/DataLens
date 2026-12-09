"""
server.py -- FastMCP server exposing an explicitly selected SQLite database over stdio.

Two tools are published to the agent:
  get_schema()      -> the CREATE TABLE statements for every user table
  run_sql(query)    -> up to 100 rows from a single read-only SELECT

This process is the security boundary. The agent is an LLM and can be talked
into asking for anything; the server is the thing that says no. All three
safety layers are enforced here, in this order:

  Layer 1 (policy)  guardrails.check_read_only -- parse the statement and refuse
                    anything that is not exactly one SELECT.
  Layer 2 (engine)  a sqlite3 authorizer that denies every action code except
                    SELECT / READ / FUNCTION / RECURSIVE.
  Layer 3 (handle)  the connection is opened with the URI `?mode=ro`, so the
                    file handle itself cannot write.

The server never creates or modifies a database. A database path must be
provided explicitly through SQL_AGENT_DB or by the calling agent process.
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from time import perf_counter

from fastmcp import FastMCP

from .guardrails import SQLGuardError, check_read_only, make_read_only_authorizer, MAX_SQL_CHARS
from .sql_result import encode_sql_result, encoded_row_bytes

# The caller must supply SQL_AGENT_DB. Resolve it before opening the read-only
# connection so the subprocess working directory cannot change its meaning.
DB_PATH = Path(os.environ["SQL_AGENT_DB"]).expanduser().resolve() if os.environ.get("SQL_AGENT_DB") else None

MAX_ROWS = 100
MAX_RESULT_BYTES = 256 * 1024
MAX_SCHEMA_BYTES = 64 * 1024
MAX_SQLITE_LENGTH = 512 * 1024
QUERY_TIMEOUT_SECONDS = 8
BUSY_TIMEOUT_SECONDS = 1

mcp = FastMCP("SQL-Agent")


def _connect(*, allow_schema=False, deadline=None) -> sqlite3.Connection:
    """Read-only connection with bounded execution and defence in depth."""
    if DB_PATH is None or not DB_PATH.is_file():
        raise FileNotFoundError("Selected database is unavailable. Set SQL_AGENT_DB to an existing SQLite file.")
    conn = sqlite3.connect(DB_PATH.resolve().as_uri() + "?mode=ro", uri=True,
                           timeout=BUSY_TIMEOUT_SECONDS)
    try:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("PRAGMA trusted_schema=OFF")
        conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, MAX_SQLITE_LENGTH)
        # SQLite may parse stored CREATE TABLE text while loading sqlite_schema.
        # Permit that only for the schema tool; run_sql keeps its tighter limit.
        sql_limit = MAX_SQLITE_LENGTH if allow_schema else MAX_SQL_CHARS * 4
        conn.setlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH, sql_limit)
        conn.setlimit(sqlite3.SQLITE_LIMIT_COLUMN, 200)
        conn.set_authorizer(make_read_only_authorizer(allow_schema=allow_schema))
        if deadline is None:
            deadline = perf_counter() + QUERY_TIMEOUT_SECONDS
        conn.set_progress_handler(lambda: int(perf_counter() >= deadline), 1000)
        return conn
    except Exception:
        conn.close()
        raise


def _classify(exc):
    """Classify SQLite errors by primary code, not guessed model prose."""
    if isinstance(exc, SQLGuardError):
        return exc.code, exc.code == "RESOURCE_LIMIT", str(exc)
    if isinstance(exc, FileNotFoundError):
        return "DB_UNAVAILABLE", False, "Selected database is unavailable."
    code = (getattr(exc, "sqlite_errorcode", 0) or 0) & 0xff
    if code in (sqlite3.SQLITE_AUTH, sqlite3.SQLITE_PERM, sqlite3.SQLITE_READONLY) or str(exc).lower().startswith(("not authorized", "authorization denied")):
        return "POLICY_DENIED", False, "Query denied by the read-only database policy."
    if code == sqlite3.SQLITE_INTERRUPT:
        return "TIMEOUT", True, "Query exceeded the execution time limit; reduce its scope."
    if code in (sqlite3.SQLITE_TOOBIG, sqlite3.SQLITE_NOMEM):
        return "RESOURCE_LIMIT", True, "Query exceeds the result or SQLite resource limit; reduce its scope."
    if code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
        return "DB_BUSY", True, "Database is temporarily busy; try a simpler query or retry later."
    if code in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB, sqlite3.SQLITE_CANTOPEN, sqlite3.SQLITE_IOERR):
        return "DB_UNAVAILABLE", False, "Selected database is unavailable or damaged."
    return "QUERY_INVALID", True, str(exc)[:300] or "Invalid SQL query."


@mcp.tool
def get_schema() -> str:
    """Return the schema of the database: every table's CREATE TABLE statement with column names and types."""
    try:
        conn = _connect(allow_schema=True)
    except (FileNotFoundError, sqlite3.Error):
        return "Schema Error: Selected database is unavailable."
    try:
        rows = conn.execute(
            "SELECT name, sql FROM sqlite_master "
            "WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        )
        parts = []
        schema_bytes = 0
        for _, definition in rows:
            if not definition:
                continue
            definition_bytes = len(definition.encode("utf-8"))
            next_size = schema_bytes + (2 if parts else 0) + definition_bytes
            if next_size > MAX_SCHEMA_BYTES:
                return (
                    "Schema Error: Database schema exceeds the 64 KiB prompt limit. "
                    "Reduce the number or complexity of table definitions before analysis."
                )
            parts.append(definition)
            schema_bytes = next_size
        schema = "\n\n".join(parts)
        # Never hand the model an empty string -- it will invent column names.
        return schema or "No tables found in the selected database."
    except sqlite3.Error as exc:
        code = (getattr(exc, "sqlite_errorcode", 0) or 0) & 0xff
        if code == sqlite3.SQLITE_TOOBIG or "too big" in str(exc).lower() or "too long" in str(exc).lower():
            return (
                "Schema Error: Database schema exceeds the 64 KiB prompt limit. "
                "Reduce the number or complexity of table definitions before analysis."
            )
        return "Schema Error: Could not read database schema."
    finally:
        conn.close()


@mcp.tool
def run_sql(query: str) -> str:
    """Execute one read-only SELECT and return JSON with columns, up to 100 rows,
    truncation status and elapsed milliseconds. Errors have a SQL Error: prefix.

    Write statements of any kind are refused. Only SELECT (including CTEs,
    UNION and subqueries) is accepted.
    """
    started = perf_counter()

    def elapsed() -> float:
        # Includes validation, opening the read-only connection and fetching rows;
        # excludes LLM and MCP subprocess startup time.
        return round((perf_counter() - started) * 1000, 3)

    def failed(exc: Exception) -> str:
        code, retryable, message = _classify(exc)
        return encode_sql_result(status="error", duration_ms=elapsed(), error=message,
                                 error_code=code, retryable=retryable)

    deadline = started + QUERY_TIMEOUT_SECONDS
    try:
        safe_query = check_read_only(query)
    except SQLGuardError as exc:
        return failed(exc)
    try:
        conn = _connect(deadline=deadline)
    except (FileNotFoundError, sqlite3.Error) as exc:
        return failed(exc)

    try:
        cursor = conn.execute(safe_query)
        columns = [description[0] for description in cursor.description]
        # Reserve envelope metadata and separators using the exact JSON encoding
        # for rows; never silently clip a value or return a false zero-row result.
        base = encode_sql_result(status="success", duration_ms=elapsed(),
                                 columns=columns, rows=[], truncated=True,
                                 truncation_reason="byte_limit")
        size = len(base.encode("utf-8")) + 128
        if size > MAX_RESULT_BYTES:
            raise SQLGuardError("Result metadata exceeds the response budget; select fewer columns.", "RESOURCE_LIMIT")
        rows = []
        reason = None
        for row in cursor:
            if perf_counter() >= deadline:
                return encode_sql_result(status="error", duration_ms=elapsed(),
                    error="Query exceeded the execution time limit; reduce its scope.",
                    error_code="TIMEOUT", retryable=True)
            if len(rows) >= MAX_ROWS:
                reason = "row_limit"
                break
            cost = encoded_row_bytes(row) + 2
            if size + cost > MAX_RESULT_BYTES:
                if not rows:
                    raise SQLGuardError("A result row exceeds the response budget; select fewer or smaller values.", "RESOURCE_LIMIT")
                reason = "byte_limit"
                break
            rows.append(row)
            size += cost
        return encode_sql_result(status="success", duration_ms=elapsed(),
                                 columns=columns, rows=rows, truncated=reason is not None,
                                 truncation_reason=reason)
    except (SQLGuardError, sqlite3.Error) as exc:
        return failed(exc)
    finally:
        conn.close()


if __name__ == "__main__":
    # No banner or update lookup: local SQL/MCP must work offline.
    mcp.run(show_banner=False)
