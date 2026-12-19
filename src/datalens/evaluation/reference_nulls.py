"""Compile complete, unfiltered requests for per-field missing counts and rates."""
from __future__ import annotations

import re
from itertools import groupby

from ..guardrails import MAX_SQL_CHARS
from .datasets import MAX_CATEGORY, MAX_REFERENCE_DRAFT_BYTES, MAX_ROWS, EvaluationDatasetError
from .reference_facts import _quote


_COUNT = r"(?:数量|个数|记录数|行数|数)"
_MISSING = r"(?:缺失值?|空值|为空)"
_RATE = r"(?:缺失率|缺失占比|空值率|空值占比)"
_REQUEST = re.compile(
    r"(?:请)?(?:帮我)?(?:分别)?(?:统计|检查|计算|查询|列出|给出|核对|看看)?(?:一下)?"
    r"(.+?)(?:的|中)?(?:分别)?"
    rf"(?:(?:SQL)?NULL值?的?{_COUNT}|{_MISSING}的?{_COUNT}(?:[和及与、]{_RATE})?"
    rf"|有?多少[个条行]?(?:记录)?{_MISSING}|{_MISSING}[了有]?多少[个条行]?(?:记录)?|{_RATE})[。？?]?", re.I,
)
_ALL = re.compile(r"(.*?)(?:(?:中|的|中的)\s*)?(?:各个?|每一?个?|所有|全部)\s*(?:字段|列)")
_SEPARATOR = re.compile(r"[、,，]|以及|和|与|及")


def _fields(scope, catalog):
    def table_name(value):
        value = value.strip()
        variants = {value.casefold(), value.removesuffix("表").rstrip().casefold()}
        names = [table for table in catalog if table.casefold() in variants]
        if not names and value in {"订单", "订单表"} and "orders" in catalog:
            return "orders"
        return names[0] if len(names) == 1 else None

    if match := _ALL.fullmatch(scope):
        if match[1].strip() in {"各表", "所有表", "全部表", "每张表", "所有数据表", "各个表"}:
            tables = list(catalog)
        elif not match[1]:
            tables = list(catalog) if len(catalog) == 1 else []
        else:
            tables = [table_name(name) for name in _SEPARATOR.split(match[1])]
        if not tables or not all(tables):
            return []
        return sorted({(table, column) for table in tables for column in catalog[table]})

    # A shared table prefix or fully qualified names; never infer a filter,
    # translate business field names or accept a partial list.
    prefix = re.fullmatch(r"(.+?表)\s*(?:中的|中|的)?(.+)", scope)
    default = table_name(prefix[1]) if prefix else None
    if prefix and not default:
        return []
    selected = set()
    for name in _SEPARATOR.split(prefix[2] if prefix else scope):
        name = name.strip()
        owner, _, field = name.rpartition(".")
        field = field.strip()
        table = table_name(owner) if owner else default
        if default and table != default:
            return []
        if not table and not owner and len(catalog) == 1:
            table = next(iter(catalog))
        matches = [col for col in catalog.get(table, ()) if col.casefold() == field.casefold()]
        if len(matches) != 1:
            if owner and re.fullmatch(r"[A-Za-z_]\w*\.[A-Za-z_]\w*", name, re.ASCII):
                raise EvaluationDatasetError(f"无法唯一核对字段 {name[:80]}，请检查表名和字段名。")
            return []
        selected.add((table, matches[0]))
    return sorted(selected)


def _literal(value):
    return "'" + value.replace("'", "''") + "'"


def null_count_plan(question, catalog, answer_format):
    # Ignore formatting spaces in the request grammar, but bind identifiers
    # using their original spelling ("order date" can coexist with "orderdate").
    positions = [i for i, ch in enumerate(question) if not ch.isspace()]
    match = _REQUEST.fullmatch("".join(question[i] for i in positions))
    if not match or not catalog or not all(catalog.values()):
        return []
    start, end = match.span(1)
    fields = _fields(question[positions[start]:positions[end - 1] + 1], catalog)
    if not fields:
        return []
    metrics = match[0][match.end(1):].rstrip("。？?")
    rate = bool(re.search(_RATE + "$", metrics))
    count = not rate or bool(re.search(_COUNT, metrics))
    if answer_format == "scalar" and (len(fields) != 1 or count and rate):
        raise EvaluationDatasetError("多个字段或指标各有一个结果，请改用表格回答。")
    multi = len({table for table, _ in fields}) > 1
    keys = (["表名"] if multi else []) + ["字段名"] if answer_format == "table" else []
    suffix = " ORDER BY 1,2" if multi else " ORDER BY 1" if keys else ""
    separator = " UNION ALL "
    chunks, size = [], 0
    for table, column in fields:
        names = ([table] if multi else []) + [column]
        key = "".join(f"{_literal(name)} AS {alias}, " for name, alias in zip(names, keys))
        source, field = _quote(table), _quote(column)
        missing = f"COUNT(*)-COUNT({field})"
        primary_values, proof_values = [], []
        if count:
            primary_values.append(f"{missing} AS 缺失数量")
            proof_values.append(f"COUNT(CASE WHEN {field} IS NULL THEN 1 END) AS 缺失数量")
        if rate:
            primary_values.append(f"1.0*({missing})/NULLIF(COUNT(*),0) AS 缺失率")
            proof_values.append(f"AVG(CASE WHEN {field} IS NULL THEN 1.0 ELSE 0.0 END) AS 缺失率")
        primary = f"SELECT {key}{', '.join(primary_values)} FROM {source}"
        proof = f"SELECT {key}{', '.join(proof_values)} FROM {source}"
        size += max(len(primary.encode()), len(proof.encode())) + len(separator)
        if size > MAX_REFERENCE_DRAFT_BYTES:
            raise EvaluationDatasetError("字段过多，参考草稿超过预算，请缩小统计范围。")
        chunks.append((table, column, primary, proof))

    def split(rows):
        batch, length = [], len(suffix)
        for row in rows:
            width = max(map(len, row[2:]))
            if width + len(suffix) > MAX_SQL_CHARS:
                raise EvaluationDatasetError("单个字段名过长，无法生成完整参考查询。")
            if len(batch) == MAX_ROWS or length + width > MAX_SQL_CHARS:
                yield batch
                batch, length = [], len(suffix)
            batch.append(row)
            length += width + len(separator)
        yield batch

    batches = list(split(chunks))
    if len(batches) > 1 and multi:
        batches = [batch for _, rows in groupby(chunks, lambda row: row[0]) for batch in split(rows)]
    result = []
    for batch in batches:
        table = batch[0][0]
        title = "各表" if multi and len(batches) == 1 else "订单" if table == "orders" else table.removesuffix("表")
        scope = f"{batch[0][1]} 至 {batch[-1][1]}" if len(batches) > 1 else ""
        title = f"{title}字段缺失统计" + (f"（{scope}）" if scope else "")
        if len(title) > MAX_CATEGORY:
            title = f"{table[:18]}字段缺失统计（{batch[0][1][:14]} 至 {batch[-1][1][:14]}）"
        purpose = "逐字段统计，默认只计未填值（SQL NULL），不计空字符串，保留零缺失字段。"
        if rate:
            purpose += "缺失率按各表总行数计算，空表的缺失率为空（NULL）。"
        purpose += scope
        columns = keys + (["缺失数量"] if count else []) + (["缺失率"] if rate else [])
        result.append({
            "label": title, "purpose": purpose, "sql": separator.join(row[2] for row in batch) + suffix,
            "proof": separator.join(row[3] for row in batch) + suffix,
            "contract": {"columns": columns, "group_by": keys,
                         "population": "各表全部记录", "metrics": [purpose]},
        })
        if len(batches) > 1:
            result[-1]["field_scope"] = {"table": table, "columns": [row[1] for row in batch]}
    return result
