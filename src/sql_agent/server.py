"""
server.py -- FastMCP server exposing the sales database over stdio.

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

The server never creates or modifies the database. The dashboard initializes
the separate ecommerce demo database on first startup. The original sales.db
and its CSV builder remain available independently.
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

from fastmcp import FastMCP

from .guardrails import SQLGuardError, check_read_only, make_read_only_authorizer

# Paths are resolved relative to this file, never the current working
# directory, so the server behaves identically however it is launched.
# SQL_AGENT_DB overrides the location, which the test suite uses to point the
# real server at a throwaway copy of the database.
PROJECT_ROOT = Path(__file__).resolve().parents[2]
DB_PATH = Path(os.environ.get("SQL_AGENT_DB") or PROJECT_ROOT / "data" / "ecommerce.db")

MAX_ROWS = 100

mcp = FastMCP("SQL-Agent")


def _connect() -> sqlite3.Connection:
    """Open the database read-only with the authorizer attached (layers 2 and 3)."""
    if not DB_PATH.exists():
        raise FileNotFoundError(
            f"Database not found at {DB_PATH}. Start the web app to create the demo database."
        )
    conn = sqlite3.connect(f"file:{DB_PATH.as_posix()}?mode=ro", uri=True)
    conn.set_authorizer(make_read_only_authorizer())
    return conn


@mcp.tool
def get_schema() -> str:
    """Return the schema of the database: every table's CREATE TABLE statement with column names and types."""
    try:
        conn = _connect()
    except FileNotFoundError as exc:
        return f"Schema Error: {exc}"
    try:
        rows = conn.execute(
            "SELECT sql FROM sqlite_master "
            "WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
        schema = "\n\n".join(r[0] for r in rows if r[0])
        # Never hand the model an empty string -- it will invent column names.
        return schema or "No tables found in database. The database may not have been built yet."
    except sqlite3.Error as exc:
        return f"Schema Error: {exc}"
    finally:
        conn.close()


@mcp.tool
def run_sql(query: str) -> str:
    """Execute a single read-only SELECT query and return up to 100 result rows as text.

    Write statements of any kind are refused. Only SELECT (including CTEs,
    UNION and subqueries) is accepted.
    """
    # Layer 1: refuse anything that is not a single SELECT.
    try:
        safe_query = check_read_only(query)
    except SQLGuardError as exc:
        return f"SQL Error: {exc}"

    try:
        conn = _connect()
    except FileNotFoundError as exc:
        return f"SQL Error: {exc}"

    try:
        # Layers 2 and 3 apply to this execution.
        cursor = conn.execute(safe_query)
        result = cursor.fetchmany(MAX_ROWS)
        truncated = cursor.fetchone() is not None
        output = str(result)
        if truncated:
            output += f"\n[Result truncated to {MAX_ROWS} rows]"
        return output
    except sqlite3.Error as exc:
        return f"SQL Error: {exc}"
    finally:
        conn.close()


if __name__ == "__main__":
    mcp.run()
