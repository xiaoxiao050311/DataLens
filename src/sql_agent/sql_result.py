"""JSON wire format for read-only SQL results, shared by the MCP server and agent."""

from __future__ import annotations

import json
import math
from typing import Any

ERROR_PREFIX = "SQL Error: "


def _json_cell(value: Any) -> Any:
    # SQLite may return bytes and non-finite floats, neither of which is a
    # portable JSON value. Keep them explicit rather than silently losing data.
    if isinstance(value, bytes):
        return "0x" + value.hex()
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    return value


def encoded_row_bytes(row) -> int:
    """Exact UTF-8 size of the JSON row representation (without outer comma)."""
    return len(json.dumps([_json_cell(value) for value in row], ensure_ascii=False, allow_nan=False).encode("utf-8"))


def encode_sql_result(*, status: str, duration_ms: float | None,
                      columns: list[str] | None = None, rows: list | None = None,
                      truncated: bool = False, error: str | None = None,
                      error_code: str | None = None, retryable: bool | None = None,
                      truncation_reason: str | None = None) -> str:
    payload = {
        "status": status,
        "duration_ms": duration_ms,
        "columns": columns if columns is not None else [],
        "rows": [[_json_cell(value) for value in row] for row in (rows or [])],
        "truncated": truncated,
        "error": error,
    }
    if error_code is not None:
        payload["error_code"] = error_code
        payload["retryable"] = retryable
    if truncation_reason is not None:
        payload["truncation_reason"] = truncation_reason
    # Retain the error prefix expected by the existing Agent retry loop.
    return (ERROR_PREFIX if status == "error" else "") + json.dumps(
        payload, ensure_ascii=False, allow_nan=False)


def decode_sql_result(text: str) -> dict:
    """Check the envelope before recording it as database evidence."""
    if not isinstance(text, str):
        raise ValueError("Expected a text SQL result")
    is_error = text.startswith(ERROR_PREFIX)
    result = json.loads(text[len(ERROR_PREFIX):] if is_error else text)
    if not isinstance(result, dict):
        raise ValueError("Invalid SQL result")
    status = result.get("status")
    columns, rows = result.get("columns"), result.get("rows")
    duration, error = result.get("duration_ms"), result.get("error")
    if (status != ("error" if is_error else "success")
            or not isinstance(columns, list) or not all(isinstance(c, str) for c in columns)
            or not isinstance(rows, list)
            or not all(isinstance(row, list) and len(row) == len(columns) for row in rows)
            or not isinstance(result.get("truncated"), bool)
            or (duration is not None and (type(duration) not in (int, float)
                                          or not math.isfinite(duration) or duration < 0))
            or (is_error and (not isinstance(error, str) or not error or columns or rows
                              or result["truncated"]))
            or (not is_error and (error is not None or duration is None or not columns))):
        raise ValueError("Invalid SQL result envelope")
    for row in rows:
        for value in row:
            if value is not None and type(value) not in (str, int, float):
                raise ValueError("Invalid SQL cell")
            if isinstance(value, float) and not math.isfinite(value):
                raise ValueError("Invalid numeric SQL cell")
    normalized = {key: result[key] for key in ("status", "duration_ms", "columns", "rows", "truncated", "error")}
    if "error_code" in result or "retryable" in result:
        if not is_error or result.get("error_code") not in (
                "POLICY_DENIED", "QUERY_INVALID", "RESOURCE_LIMIT", "TIMEOUT", "DB_UNAVAILABLE",
                "DB_BUSY", "TOOL_UNAVAILABLE", "INVALID_TOOL_RESPONSE") or type(result.get("retryable")) is not bool:
            raise ValueError("Invalid SQL error metadata")
        normalized.update(error_code=result["error_code"], retryable=result["retryable"])
    if "truncation_reason" in result:
        if is_error or not result["truncated"] or result["truncation_reason"] not in ("row_limit", "byte_limit"):
            raise ValueError("Invalid SQL truncation metadata")
        normalized["truncation_reason"] = result["truncation_reason"]
    return normalized
