"""
guardrails.py -- read-only SQL enforcement.

This module is the *policy* layer of a three-layer safety model. It answers one
question and nothing else: "is this string a single, read-only SELECT?"

Design note: this is an ALLOWLIST, not a denylist. We do not try to enumerate
the dangerous keywords (DELETE, DROP, ATTACH, PRAGMA, VACUUM, ...) -- that game
is unwinnable, and the previous version of this project lost it. Instead we
parse the statement and refuse anything that is not positively identified as a
single SELECT. Anything new, weird, or vendor-specific fails closed.

The other two layers live in `server.py`:
  Layer 2 -- a sqlite3 authorizer that denies every action except SELECT/READ/
             FUNCTION/RECURSIVE, so even a statement that slipped past the
             parser cannot write.
  Layer 3 -- the connection itself is opened `file:...?mode=ro`, so the OS-level
             handle is incapable of writing.
"""

from __future__ import annotations

import sqlite3

import sqlparse

__all__ = [
    "SQLGuardError",
    "check_read_only",
    "is_read_only",
    "make_read_only_authorizer",
    "BLOCKED_FUNCTIONS",
]


class SQLGuardError(ValueError):
    """Raised when a query is not a single read-only SELECT statement."""


# SQL functions that are read-only in name only. `load_extension` can load and
# execute arbitrary native code, so it is refused even inside a valid SELECT.
BLOCKED_FUNCTIONS = frozenset({"load_extension", "readfile", "writefile", "edit", "fts3_tokenizer"})


def check_read_only(query: str) -> str:
    """Validate `query` and return the normalised (comment-stripped) SQL.

    Raises `SQLGuardError` if the query is not exactly one SELECT statement.
    """
    if not isinstance(query, str) or not query.strip():
        raise SQLGuardError("Empty query. Provide a single SELECT statement.")

    # Strip comments first. `/* c */ DELETE FROM sales` must not be able to
    # hide its real verb behind a comment.
    stripped = sqlparse.format(query, strip_comments=True).strip()
    if not stripped:
        raise SQLGuardError("Query contains no SQL (comments only).")

    statements = [s for s in sqlparse.split(stripped) if s.strip()]
    if len(statements) == 0:
        raise SQLGuardError("Query contains no SQL statement.")
    if len(statements) > 1:
        # Blocks `SELECT 1; DROP TABLE sales`. A trailing semicolon on a single
        # statement is fine -- sqlparse.split does not produce an empty tail.
        raise SQLGuardError(
            f"Only one statement per call is allowed; got {len(statements)}. "
            "Stacked queries are refused."
        )

    statement = sqlparse.parse(statements[0])[0]
    statement_type = statement.get_type()

    # The allowlist. sqlparse resolves CTEs to the verb they actually drive, so
    # `WITH x AS (SELECT 1) DELETE FROM sales` reports DELETE, not SELECT.
    if statement_type != "SELECT":
        label = statement_type if statement_type != "UNKNOWN" else "an unrecognised"
        raise SQLGuardError(
            f"Only SELECT statements are permitted; this is {label} statement. "
            "This database is strictly read-only."
        )

    lowered = stripped.lower()
    for name in BLOCKED_FUNCTIONS:
        if name in lowered:
            raise SQLGuardError(f"The function '{name}' is not permitted.")

    return stripped


def is_read_only(query: str) -> bool:
    """Boolean convenience wrapper around `check_read_only`."""
    try:
        check_read_only(query)
    except SQLGuardError:
        return False
    return True


# Actions the authorizer permits. SQLITE_SELECT and SQLITE_READ cover reading
# rows and columns; SQLITE_FUNCTION covers scalar/aggregate functions such as
# SUM() and UPPER(); SQLITE_RECURSIVE covers WITH RECURSIVE, which is read-only
# but is reported as its own action code and would otherwise be denied.
_ALLOWED_ACTIONS = frozenset(
    {
        sqlite3.SQLITE_SELECT,
        sqlite3.SQLITE_READ,
        sqlite3.SQLITE_FUNCTION,
        getattr(sqlite3, "SQLITE_RECURSIVE", 33),
    }
)


def make_read_only_authorizer():
    """Build a `sqlite3.Connection.set_authorizer` callback that denies writes.

    Everything is denied by default; only the four read-only action codes above
    are allowed through, and named functions on the blocklist are denied even
    though SQLITE_FUNCTION is otherwise permitted.
    """

    def authorizer(action, arg1, arg2, db_name, trigger_or_view):
        if action == sqlite3.SQLITE_FUNCTION:
            if arg2 and str(arg2).lower() in BLOCKED_FUNCTIONS:
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK
        if action in _ALLOWED_ACTIONS:
            return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY

    return authorizer
