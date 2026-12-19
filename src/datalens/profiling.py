"""Bounded, local data profiling and conservative field-semantic inference."""

from __future__ import annotations

import re
import sqlite3
from datetime import date, datetime
from typing import Any

PROFILE_VERSION = 3
AUTO_APPLY_CONFIDENCE = 0.90
CONFIRMATION_CONFIDENCE = 0.60

_IDENTIFIER = re.compile(
    r"^(?:id|.*_id|uuid|guid|identifier|record_id|(?:phone|mobile|telephone|account|card|serial|order|invoice|tracking)_number|phone|mobile|telephone|编号|编码|流水号|手机号|电话号码|电话|账号|卡号|单号)$",
    re.IGNORECASE,
)
_TIME_NAME = re.compile(
    r"(?:^|[_\W])(?:date|time|timestamp|created|updated|modified|event_at)(?:$|[_\W])|日期|时间|时间戳",
    re.IGNORECASE,
)
_STATUS_NAME = re.compile(r"(?:status|status_code|result_code)|状态|状态码|审核状态", re.IGNORECASE)
_GEO_NAME = re.compile(
    r"(?:^|[_\W])(?:country|city|region|province|district|latitude|longitude|lat|lon|lng|address|location|postal|zipcode|zip_code)(?:$|[_\W])|国家|省份|城市|地区|经纬度|地址|邮编",
    re.IGNORECASE,
)
_BOOLEAN_NAME = re.compile(r"(?:^|[_\W])(?:is|has|can)_[a-z0-9_]+$|(?:^|[_\W])(?:enabled|active|deleted|valid|flag)(?:$|[_\W])|是否|启用|有效", re.IGNORECASE)
_TEXT_NAME = re.compile(r"(?:description|message|comment|notes|remark|content|详情|描述|备注|内容)", re.IGNORECASE)
_DIMENSION_NAME = re.compile(
    r"(?:category|type|kind|department|team|endpoint|channel|source|warehouse|product|platform|method|country|city|region|province)|类别|分类|类型|部门|团队|渠道|来源|仓库|产品|平台|方式",
    re.IGNORECASE,
)
_MEASURE_NAME = re.compile(
    r"(?:amount|quantity|count|total|revenue|price|cost|score|rate|ratio|percent|percentage|value|latency|duration|size|weight|stock|inventory|volume|temperature|age)|数量|金额|总额|收入|价格|成本|评分|比例|百分比|耗时|时长|库存|重量|体积|温度|年龄",
    re.IGNORECASE,
)
_SUM_NAME = re.compile(r"(?:quantity|count|total|revenue|stock|inventory)|数量|总额|收入|库存", re.IGNORECASE)
_AVG_NAME = re.compile(r"(?:latency|duration|score|rate|ratio|percent|percentage|price|weight|temperature)|耗时|时长|评分|比例|价格|重量|温度", re.IGNORECASE)

_UNIT_SUFFIXES = (
    (re.compile(r"(?:_ms|毫秒)$", re.IGNORECASE), "ms"),
    (re.compile(r"(?:_seconds|_second|_sec|_s|秒)$", re.IGNORECASE), "s"),
    (re.compile(r"(?:_minutes|_minute|_min|分钟)$", re.IGNORECASE), "min"),
    (re.compile(r"(?:_hours|_hour|_hr|小时)$", re.IGNORECASE), "h"),
    (re.compile(r"(?:_bytes|_byte|字节)$", re.IGNORECASE), "bytes"),
    (re.compile(r"(?:_kb)$", re.IGNORECASE), "KB"),
    (re.compile(r"(?:_mb)$", re.IGNORECASE), "MB"),
    (re.compile(r"(?:_kg|千克)$", re.IGNORECASE), "kg"),
    (re.compile(r"(?:_cm|厘米)$", re.IGNORECASE), "cm"),
    (re.compile(r"(?:_pct|_percent|百分比)$", re.IGNORECASE), "%"),
)


def _quote(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def _parse_datetime(value: Any) -> bool:
    if isinstance(value, datetime):
        return True
    if isinstance(value, date):
        return True
    if not isinstance(value, str):
        return False
    text = value.strip()
    if len(text) < 8 or not (re.search(r"[-/.:年]", text) or re.fullmatch(r"\d{8}", text)):
        return False
    candidate = text.replace("Z", "+00:00")
    try:
        datetime.fromisoformat(candidate)
        return True
    except ValueError:
        pass
    for pattern in (
        "%Y/%m/%d",
        "%Y-%m-%d",
        "%Y.%m.%d",
        "%Y%m%d",
        "%Y-%m-%d %H:%M:%S",
        "%Y/%m/%d %H:%M:%S",
        "%m/%d/%Y",
        "%d/%m/%Y",
        "%Y年%m月%d日",
    ):
        try:
            datetime.strptime(text, pattern)
            return True
        except ValueError:
            continue
    return False


def _unit_hint(name: str) -> str | None:
    for pattern, unit in _UNIT_SUFFIXES:
        if pattern.search(name):
            return unit
    return None


def _normal_values(values: list[Any]) -> set[str]:
    return {str(value).strip().casefold() for value in values if value is not None}


def _infer_semantic(
    name: str,
    storage_type: str,
    row_count: int,
    non_null_count: int,
    distinct_count: int,
    distinct_ratio: float | None,
    boolean_values: list[Any],
    date_parse_count: int,
    date_parse_ratio: float | None,
) -> dict[str, Any]:
    normalized = name.strip().casefold()
    is_numeric = storage_type.upper() in {"INTEGER", "REAL", "NUMERIC"}
    is_text = storage_type.upper() in {"TEXT", "VARCHAR", "CHAR"}
    values = _normal_values(boolean_values)
    bool_tokens = {"0", "1", "true", "false", "yes", "no", "y", "n", "是", "否"}
    boolean_values = bool_tokens.issuperset(values) and bool(values)
    is_boolean = non_null_count > 0 and (
        (distinct_count == 2 and boolean_values)
        or (distinct_count == 1 and boolean_values and _BOOLEAN_NAME.search(normalized))
    )

    role = "unknown"
    confidence = 0.25
    evidence: list[str] = []
    recommended_aggregation = None

    if non_null_count == 0:
        evidence.append("字段没有非空值，无法可靠推断语义")
    elif _IDENTIFIER.fullmatch(normalized):
        role, confidence = "identifier", 0.99
        evidence.append("字段名符合常见标识符命名规则")
    elif _TIME_NAME.search(normalized) and is_text and date_parse_ratio is not None and date_parse_ratio >= 0.80:
        role, confidence = "time", 0.98 if date_parse_ratio >= 0.95 else 0.91
        evidence.extend(("字段名包含时间关键词", "非空值具有较高日期时间解析成功率"))
    elif is_text and date_parse_ratio is not None and date_parse_ratio >= 0.95 and non_null_count >= 3:
        role, confidence = "time", 0.88
        evidence.append("大多数非空文本值符合日期时间格式")
    elif _GEO_NAME.search(normalized):
        role, confidence = "geo", 0.95
        evidence.append("字段名包含地理位置关键词")
    elif normalized in {"state", "state_code", "state_name"}:
        role, confidence = "geo", 0.72
        evidence.append("state 可能表示地理州/省，也可能表示业务状态，需要确认")
    elif _STATUS_NAME.search(normalized):
        role, confidence = "status", 0.96
        evidence.append("字段名包含状态或结果编码关键词")
    elif is_boolean:
        role, confidence = "boolean", 0.96
        evidence.append("字段值仅包含常见布尔值")
        if _BOOLEAN_NAME.search(normalized):
            confidence = 0.99
            evidence.append("字段名也符合布尔标记命名规则")
    elif _TEXT_NAME.search(normalized):
        role, confidence = "text", 0.96
        evidence.append("字段名表明其主要用于描述性文本")
    elif is_numeric and _MEASURE_NAME.search(normalized):
        role, confidence = "measure", 0.95
        evidence.append("数值字段名包含常见指标关键词")
        if _SUM_NAME.search(normalized):
            recommended_aggregation = "sum"
        elif _AVG_NAME.search(normalized):
            recommended_aggregation = "avg"
    elif is_numeric and _TIME_NAME.search(normalized):
        role, confidence = "time", 0.72
        evidence.append("字段名包含时间关键词，但数值时间单位尚未确认")
    elif is_text and _DIMENSION_NAME.search(normalized):
        role, confidence = "dimension", 0.91
        evidence.append("字段名包含常见分类维度关键词")
    elif is_numeric and distinct_count <= 12 and distinct_count > 1:
        role, confidence = "dimension", 0.72
        evidence.append("数值字段的取值种类较少，可能是枚举维度")
    elif is_text and distinct_count > 0 and distinct_count <= 30 and (distinct_ratio or 0) <= 0.25:
        role, confidence = "dimension", 0.76
        evidence.append("文本字段基数较低，可能适合作为分类维度")
    elif is_numeric and distinct_count > 12:
        role, confidence = "measure", 0.68
        evidence.append("数值字段具有一定变化范围，但缺少明确业务指标命名")
    elif is_text and distinct_ratio is not None and distinct_ratio >= 0.80:
        role, confidence = "text", 0.70
        evidence.append("文本字段唯一值比例较高，不宜默认作为分组维度")
    else:
        evidence.append("现有字段名和数据特征不足以确定业务角色")

    inferred_unit = _unit_hint(normalized) if role == "measure" else None
    status = (
        "auto" if confidence >= AUTO_APPLY_CONFIDENCE
        else "needs_confirmation" if confidence >= CONFIRMATION_CONFIDENCE
        else "unclassified"
    )
    return {
        "role": role if status == "auto" else None,
        "suggested_role": role if role != "unknown" else None,
        "confidence": round(confidence, 2),
        "status": status,
        "source": "auto" if status == "auto" else "none",
        "confirmed": False,
        "aggregation": None,
        "recommended_aggregation": recommended_aggregation,
        "unit": None,
        "inferred_unit": inferred_unit,
        "evidence": evidence,
    }


def profile_table(db: sqlite3.Connection, table: dict[str, Any]) -> dict[str, Any]:
    table_name = table["name"]
    quoted_table = _quote(table_name)
    row_count = int(db.execute(f"SELECT COUNT(*) FROM {quoted_table}").fetchone()[0])
    columns: list[dict[str, Any]] = []
    null_cells = 0

    for column in table.get("columns", []):
        name = column["name"]
        quoted_column = _quote(name)
        total, non_null, distinct = db.execute(
            f"SELECT COUNT(*), COUNT({quoted_column}), COUNT(DISTINCT {quoted_column}) FROM {quoted_table}"
        ).fetchone()
        total, non_null, distinct = int(total), int(non_null), int(distinct)
        null_count = max(0, total - non_null)
        null_cells += null_count
        distinct_ratio = round(distinct / non_null, 4) if non_null else None
        null_ratio = round(null_count / total, 4) if total else None
        storage_type = str(column.get("type") or "TEXT").upper()
        boolean_values: list[Any] = []
        if distinct <= 2 and non_null:
            boolean_values = [
                row[0] for row in db.execute(
                    f"SELECT DISTINCT {quoted_column} FROM {quoted_table} WHERE {quoted_column} IS NOT NULL LIMIT 3"
                )
            ]

        date_parse_count = 0
        date_parse_ratio = None
        if storage_type == "TEXT" and non_null:
            for (value,) in db.execute(
                f"SELECT {quoted_column} FROM {quoted_table} WHERE {quoted_column} IS NOT NULL"
            ):
                if _parse_datetime(value):
                    date_parse_count += 1
            date_parse_ratio = round(date_parse_count / non_null, 4)

        semantic = _infer_semantic(
            name=name,
            storage_type=storage_type,
            row_count=total,
            non_null_count=non_null,
            distinct_count=distinct,
            distinct_ratio=distinct_ratio,
            boolean_values=boolean_values,
            date_parse_count=date_parse_count,
            date_parse_ratio=date_parse_ratio,
        )
        if column.get('primary_key'):
            semantic.update(role='identifier', suggested_role='identifier', confidence=0.99,
                            status='auto', source='auto', confirmed=False,
                            recommended_aggregation=None, inferred_unit=None,
                            evidence=['SQLite Schema 声明为主键'])
        # Numeric ranges are exposed only for confidently applied measures.
        # Identifiers and ambiguous numeric fields may contain personal codes.
        minimum = maximum = None
        if storage_type in {"INTEGER", "REAL", "NUMERIC"} and semantic.get("role") == "measure" and non_null:
            minimum, maximum = db.execute(
                f"SELECT MIN({quoted_column}), MAX({quoted_column}) FROM {quoted_table}"
            ).fetchone()
        columns.append({
            "name": name,
            "original_name": column.get("original_name", name),
            "storage_type": storage_type,
            "non_null_count": non_null,
            "null_count": null_count,
            "null_ratio": null_ratio,
            "distinct_count": distinct,
            "distinct_ratio": distinct_ratio,
            "minimum": minimum,
            "maximum": maximum,
            "date_parse_count": date_parse_count if storage_type == "TEXT" else None,
            "date_parse_ratio": date_parse_ratio,
            "semantic": semantic,
        })

    total_cells = row_count * len(columns)
    return {
        "name": table_name,
        "original_name": table.get("original_name", table_name),
        "row_count": row_count,
        "column_count": len(columns),
        "null_cells": null_cells,
        "null_ratio": round(null_cells / total_cells, 4) if total_cells else None,
        "columns": columns,
    }


def profile_database(db: sqlite3.Connection, tables: list[dict[str, Any]]) -> dict[str, Any]:
    profiles = [profile_table(db, table) for table in tables]
    return {
        "version": PROFILE_VERSION,
        "tables": profiles,
    }
