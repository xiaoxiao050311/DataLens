"""
server.py -- FastMCP server exposing an explicitly selected SQLite database over stdio.

Two tools are published to the agent:
  get_schema(...)   -> small-source DDL or a bounded catalog and selected-table columns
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
provided explicitly through DATALENS_DB or by the calling agent process.
"""

from __future__ import annotations

from .platform_support import require_native_windows

require_native_windows()

import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from time import perf_counter

from fastmcp import FastMCP

from .guardrails import SQLGuardError, check_read_only, make_read_only_authorizer, MAX_SQL_CHARS
from .sql_result import encode_sql_result, encoded_row_bytes

# The caller must supply DATALENS_DB. Resolve it before opening the read-only
# connection so the subprocess working directory cannot change its meaning.
from .compat import configured_database_path

_selected_db = configured_database_path()
DB_PATH = Path(_selected_db).expanduser().resolve() if _selected_db else None

MAX_ROWS = 100
MAX_RESULT_BYTES = 256 * 1024
MAX_SCHEMA_BYTES = 64 * 1024
MAX_SQLITE_LENGTH = 512 * 1024
QUERY_TIMEOUT_SECONDS = 8
BUSY_TIMEOUT_SECONDS = 1

mcp = FastMCP("DataLens")


def _connect(*, allow_schema=False, deadline=None) -> sqlite3.Connection:
    """Read-only connection with bounded execution and defence in depth."""
    if DB_PATH is None or not DB_PATH.is_file():
        raise FileNotFoundError("Selected database is unavailable. Set DATALENS_DB to an existing SQLite file.")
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


_SCHEMA_TABLES = "type='table' AND substr(name, 1, 7) <> 'sqlite_' AND sql IS NOT NULL"
_SCHEMA_CATALOG_PREFIX = "Schema catalog:\n"
_SCHEMA_REQUEST_ERROR = "Schema Request Error: "
_MAX_CATALOG_NAMES = 64
_MAX_SCHEMA_TABLE_NAMES = 4
_MAX_TABLE_NAME_BYTES = 512
_MAX_CATALOG_OFFSET = 100_000
_MODEL_SCHEMA_BYTES = min(4096, MAX_SCHEMA_BYTES)
_SELECTED_SCHEMA_BYTES = min(6144, MAX_SCHEMA_BYTES)


def _schema_json(prefix: str, payload: dict) -> str:
    return prefix + json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _schema_catalog(conn: sqlite3.Connection, offset: int) -> str:
    names: list[str] = []
    omitted = 0
    for index, (name,) in enumerate(conn.execute(
        f"SELECT name FROM sqlite_master WHERE {_SCHEMA_TABLES} ORDER BY name LIMIT ? OFFSET ?",
        (_MAX_CATALOG_NAMES + 1, offset),
    ), start=offset):
        if index == offset + _MAX_CATALOG_NAMES:
            next_offset = index
            break
        # Do not emit names the bounded selective interface cannot accept.
        if len(name.encode("utf-8")) > _MAX_TABLE_NAME_BYTES:
            omitted += 1
            continue
        names.append(name)
        candidate = _schema_json(_SCHEMA_CATALOG_PREFIX, {
            "tables": names, "next_offset": _MAX_CATALOG_OFFSET, "oversized_names": omitted,
        })
        if len(candidate.encode("utf-8")) + 8 > _MODEL_SCHEMA_BYTES:
            names.pop()
            next_offset = index
            break
    else:
        next_offset = None
    if next_offset is not None and next_offset > _MAX_CATALOG_OFFSET:
        next_offset = None
    return _schema_json(_SCHEMA_CATALOG_PREFIX, {
        "tables": names, "next_offset": next_offset, "oversized_names": omitted,
    })


def _selected_schema(conn: sqlite3.Connection, tables: list[str]) -> str:
    # Every identifier is matched exactly using a bound value before the fixed
    # read-only metadata operation. No SQL from the model reaches this path.
    catalog = make_read_only_authorizer(allow_schema=True)
    schemas = []
    for name in tables:
        if not conn.execute(
            f"SELECT 1 FROM sqlite_master WHERE {_SCHEMA_TABLES} AND name = ?", (name,),
        ).fetchone():
            return _SCHEMA_REQUEST_ERROR + "An exact table name from the catalogue is required."

        def scoped_authorizer(action, arg1, arg2, database, origin):
            if (action == sqlite3.SQLITE_PRAGMA and arg1 == "table_xinfo" and arg2 == name
                    and database == "main" and origin is None):
                return sqlite3.SQLITE_OK
            return catalog(action, arg1, arg2, database, origin)

        conn.set_authorizer(scoped_authorizer)
        try:
            quoted = "'" + name.replace("'", "''") + "'"
            cursor = conn.execute(f"PRAGMA main.table_xinfo({quoted})")
            # Do not send defaults, CHECK expressions, comments or hidden
            # virtual-table columns. Include generated, queryable columns.
            columns = [
                [column, declared_type] if not pk else [column, declared_type, "PK"]
                for _, column, declared_type, _, _, pk, hidden in cursor
                if hidden != 1
            ]
        finally:
            conn.set_authorizer(catalog)
        schemas.append({"table": name, "columns": columns})
        result = _schema_json("Selected schema:\n", {"tables": schemas})
        if len(result.encode("utf-8")) > _SELECTED_SCHEMA_BYTES:
            return _SCHEMA_REQUEST_ERROR + "Selected table structures exceed the schema budget; request fewer tables."
    return result


@mcp.tool
def get_schema(tables: list[str] | None = None, offset: int = 0) -> str:
    """Read selected SQLite schema. No arguments: all DDL for small sources or a table-name
    catalog for wide sources. After a catalog, pass tables (up to four exact names) to see
    their columns before SQL. To read another catalog page, pass its next_offset as offset.
    """
    if (type(offset) is not int or not 0 <= offset <= _MAX_CATALOG_OFFSET
            or (tables is not None and (
                offset != 0 or not isinstance(tables, list) or not 1 <= len(tables) <= _MAX_SCHEMA_TABLE_NAMES
                or any(not isinstance(name, str) or not name or "\x00" in name
                       or len(name.encode("utf-8")) > _MAX_TABLE_NAME_BYTES for name in tables)
                or len(set(tables)) != len(tables)
            ))):
        return _SCHEMA_REQUEST_ERROR + "Use up to four distinct exact names, or a catalog offset, not both."
    try:
        conn = _connect(allow_schema=True)
    except (FileNotFoundError, sqlite3.Error):
        return "Schema Error: Selected database is unavailable."
    try:
        if tables is not None:
            return _selected_schema(conn, tables)
        if offset:
            return _schema_catalog(conn, offset)
        parts: list[str] = []
        used = 0
        with closing(conn.execute(
            f"SELECT sql FROM sqlite_master WHERE {_SCHEMA_TABLES} ORDER BY name"
        )) as rows:
            for (definition,) in rows:
                used += (2 if parts else 0) + len(definition.encode("utf-8"))
                if used > _MODEL_SCHEMA_BYTES:
                    break
                parts.append(definition)
            else:
                return "\n\n".join(parts) or "No tables found in the selected database."
        return _schema_catalog(conn, 0)
    except sqlite3.Error:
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


def main():
    require_native_windows()
    # No banner or update lookup: local SQL/MCP must work offline.
    mcp.run(show_banner=False)


if __name__ == "__main__":
    main()
