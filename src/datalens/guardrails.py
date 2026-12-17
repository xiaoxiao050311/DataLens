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
from sqlparse.exceptions import SQLParseError

__all__ = [
    "SQLGuardError",
    "check_read_only",
    "is_read_only",
    "make_read_only_authorizer",
    "BLOCKED_FUNCTIONS",
]


MAX_SQL_CHARS = 16_384


class SQLGuardError(ValueError):
    """Rejected SQL with a stable, machine-readable category."""
    def __init__(self, message, code="POLICY_DENIED"):
        super().__init__(message)
        self.code = code


# SQL functions that are read-only in name only. `load_extension` can load and
# execute arbitrary native code, so it is refused even inside a valid SELECT.
BLOCKED_FUNCTIONS = frozenset({"load_extension", "readfile", "writefile", "edit", "fts3_tokenizer"})


def check_read_only(query: str) -> str:
    """Validate `query` and return the normalised (comment-stripped) SQL.

    Raises `SQLGuardError` if the query is not exactly one SELECT statement.
    """
    if not isinstance(query, str) or not query.strip():
        raise SQLGuardError("Empty query. Provide a single SELECT statement.")

    if len(query) > MAX_SQL_CHARS:
        raise SQLGuardError("SQL exceeds the maximum query length; simplify the query.", "RESOURCE_LIMIT")
    if "\x00" in query:
        raise SQLGuardError("SQL contains a null character.")

    try:
        # Strip comments before checking the actual statement, including CTEs.
        stripped = sqlparse.format(query, strip_comments=True).strip()
        if not stripped:
            raise SQLGuardError("Query contains no SQL (comments only).")
        statements = [s for s in sqlparse.split(stripped) if s.strip()]
        if not statements:
            raise SQLGuardError("Query contains no SQL statement.")
        if len(statements) != 1:
            raise SQLGuardError(f"Only one statement per call is allowed; got {len(statements)}. Stacked queries are refused.")
        statement = sqlparse.parse(statements[0])[0]
        kind = statement.get_type()
        if kind != "SELECT":
            raise SQLGuardError(f"Only SELECT statements are permitted; this is {kind} statement. This database is strictly read-only.")
        # Check the actual function token, not substrings in data values or
        # legitimate column aliases. The engine authorizer is still decisive.
        tokens = [t.value for t in statement.flatten() if not t.is_whitespace]
        for name, following in zip(tokens, tokens[1:]):
            name = name.strip(chr(34) + chr(39) + chr(96) + "[]").casefold()
            if following == "(" and name in BLOCKED_FUNCTIONS:
                raise SQLGuardError(f"The function '{name}' is not permitted.")
    except SQLGuardError:
        raise
    except (SQLParseError, RecursionError, ValueError, IndexError) as exc:
        raise SQLGuardError("SQL could not be safely parsed; simplify the query.", "RESOURCE_LIMIT") from None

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


def make_read_only_authorizer(*, allow_schema=False):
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
        if action == sqlite3.SQLITE_READ:
            table = str(arg1 or "").casefold()
            if db_name not in ("main", None):
                return sqlite3.SQLITE_DENY
            if table.startswith(("sqlite_", "pragma_")):
                # Only the dedicated get_schema tool may inspect the catalogue.
                if not (allow_schema and table in ("sqlite_master", "sqlite_schema")):
                    return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK
        if action in _ALLOWED_ACTIONS:
            return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY

    return authorizer
