"""Local, bounded schema facts for model reference checks, not row samples."""
from __future__ import annotations

from contextlib import closing
from pathlib import Path
import re
import sqlite3
from time import perf_counter

_STATUS_NAMES = re.compile(r"(?:^|_)(?:status|state)$|状态$", re.I)
_DATE_NAMES = re.compile(r"(?:^|_)(?:date|day|time|timestamp|at)$|日期$|时间$", re.I)
_KEY_NAMES = re.compile(r"(?:^id$|_id$|编号$)", re.I)
_CODES = tuple(sorted({
    "accepted", "active", "approved", "cancelled", "canceled", "closed", "complete", "completed",
    "confirmed", "delivered", "disabled", "draft", "enabled", "error", "expired", "fail", "failed",
    "fulfilled", "hold", "in_progress", "inactive", "no", "ok", "open", "paid", "partial", "pending",
    "placed", "processing", "rejected", "refunded", "returned", "settled", "shipped", "success",
    "successful", "succeeded", "unpaid", "void", "yes", "true", "false", "0", "1",
    "已付款", "已支付", "已完成", "未完成", "未付款", "待支付", "未支付", "已取消", "处理中", "待审核",
    "失败", "成功", "通过", "拒绝", "已接受", "已退货", "已退款", "已关闭", "已发货", "已签收",
}))
_IDENTIFIER = r'(?:[^\W\d]\w*|"(?:""|[^"])+"|`[^`]+`|\[[^\]]+\])'
_RESERVED = {"as", "on", "where", "left", "right", "outer", "inner", "cross", "group", "order",
             "limit", "having", "join", "union", "window", "offset"}
_TABLE = re.compile(rf"\b(?:FROM|JOIN)\s+({_IDENTIFIER})(?:\s+(?:AS\s+)?(?!JOIN\b)({_IDENTIFIER}))?", re.I)
_EQ = re.compile(rf"(?<![\w.])(?:(?P<alias>{_IDENTIFIER})\s*\.\s*)?"
                 rf"(?P<column>{_IDENTIFIER})\s*=\s*'(?P<value>(?:''|[^'])*)'", re.I)
_LIKE = re.compile(rf"(?<![\w.])(?:(?P<alias>{_IDENTIFIER})\s*\.\s*)?"
                   rf"(?P<column>{_IDENTIFIER})\s+LIKE\s*'(?P<value>(?:''|[^'])*)'", re.I)
_STATUS_FILTER = re.compile(
    rf"\b(?:WHERE|ON|AND|OR)\b\s*(?:\(\s*)*(?:(?P<alias>{_IDENTIFIER})\s*\.\s*)?(?P<column>{_IDENTIFIER})"
    r"\s*(?:[=!<>]+|\b(?:IS|LIKE|(?:NOT\s+)?IN)\b)", re.I,
)
_DIRECTION = re.compile(r"(?<!不)(?<!无需)(?<!不用)(?:降序|升序|[从由](?:大到小|小到大|高到低|低到高))")


def explicit_order(question: str) -> bool:
    return bool(_DIRECTION.search(question))


# A deliberately narrow grammar. Unrecognized entities, filters or measures
# need review rather than substituting a count of a guessed table.
_TOTAL_RECORD_COUNT = re.compile(
    rf"(?:请)?(?:统计|计算|查询|给出)\s*(?P<table>{_IDENTIFIER})\s*表\s*(?:所有|全部)"
    r"(?:订单|记录|实体|数据)?(?:条数|记录数|行数|数量)"
    r"(?:[，,]\s*(?:包括|包含)\s*(?:未填写|缺失)\s*(?:[A-Za-z_]\w{0,24}|[\u4e00-\u9fff]{1,12})"
    r"\s*的(?:订单|记录|实体|行))?[。？?!]?", re.I,
)
_TWO_AGGREGATES = re.compile(r"(?:总和|合计|总额)\s*(?:以及|[与和、及])\s*(?:平均|最高|最低)")
_SEPARATE_METRICS = re.compile(r"^(?:在一份结果)?同时(?:给出|列出|返回)|[，,]\s*分别(?:展示|给出|列出)[。？?]?$")
_UNCLEAR_METRICS = re.compile(r"差|比值|相减|不要|不需要|无需|不必|只要")
_TOP_LIMIT = re.compile(
    r"(?:取|列出|给出|返回)\s*(?P<scope>[^，。？,]{0,32}?)前\s*(?P<n>[1-9]\d{0,2}|[一二两三四五六七八九十])"
    r"\s*[笔行条项](?:[，,]\s*[^，。？,]+?(?:升序|降序))*[。？?]?",
)
_SMALL_NUMBER = dict(zip("一二两三四五六七八九十", (1, 2, 2, 3, 4, 5, 6, 7, 8, 9, 10)))
_NON_GLOBAL_LIMIT = re.compile(r"每|各|分别|分组|并列.*(?:全部|保留|都)|(?:保留|包含|计入).*并列")


def reference_business_check(question, records, count_rows, sql_key):
    """Check explicit obligations only. Return no finding when their meaning is uncertain."""
    if match := _TOTAL_RECORD_COUNT.fullmatch(question):
        if len(records) != 1:
            return None
        table = _identifier(match["table"])
        result = records[0]["expected_result"]
        rows = result["rows"]
        if len(rows) != 1 or len(result["columns"]) != 1 or type(rows[0][0]) not in (int, float):
            return None
        expected = count_rows(f"SELECT COUNT(*) FROM {_quote(table)}")["rows"]
        if rows != expected:
            return "conflict", "entity_count", "结果与题目明确要求的全表记录数不符，空字段记录也应计入。"
        # Equal counts by coincidence do not prove that the query counts all rows.
        exact = re.fullmatch(
            r'SELECT\s+COUNT\s*\(\s*\*\s*\)(?:\s+AS\s+(?:[^\W\d]\w*|"[^"]+"))?\s+FROM\s+'
            rf'(?P<table>{_IDENTIFIER})\s*;?', records[0]["sql"], re.I,
        )
        if exact and _identifier(exact["table"]).casefold() == table.casefold():
            return "verified", "entity_count", None
    if _TWO_AGGREGATES.search(question) and _SEPARATE_METRICS.search(question) and not _UNCLEAR_METRICS.search(question) and (
        len({sql_key(record["sql"]) for record in records}) == 1
        and all(len(record["expected_result"]["columns"]) == 1
                and len(record["expected_result"]["rows"]) == 1
                and type(record["expected_result"]["rows"][0][0]) in (int, float) for record in records)
    ):
        return "conflict", "missing_metric", "题目明确要求不同的指标，同一个数值不能同时覆盖这些指标。"
    if len(records) == 1 and (limit := _TOP_LIMIT.fullmatch(question)) and not _NON_GLOBAL_LIMIT.search(question):
        n = int(limit["n"]) if limit["n"].isascii() else _SMALL_NUMBER[limit["n"]]
        if len(records[0]["expected_result"]["rows"]) > n:
            return "conflict", "top_limit", "查询返回的行数超过题目明确要求的前 N 项。"
    return None


def _identifier(name):
    if name[:1] in {'"', '`', '['}:
        return name[1:-1].replace('""', '"')
    return name


def _quote(name):
    return '"' + name.replace('"', '""') + '"'


def reference_facts(path: Path, *, include_columns=False) -> dict:
    """Only known status codes, ISO date shape/year span and key multiplicity.

    This does not send arbitrary values, IDs, column distributions, date examples,
    or complete rows. Absence of facts means unknown, not empty.
    """
    facts = {"codes": {}, "dates": {}, "non_unique_keys": {}, "primary_keys": {}}
    deadline = perf_counter() + 1.5
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=.5)) as db:
            db.execute("PRAGMA query_only=ON")
            db.execute("PRAGMA trusted_schema=OFF")
            db.set_progress_handler(lambda: int(perf_counter() >= deadline), 1000)
            tables = db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' "
                "AND sql NOT LIKE 'CREATE VIRTUAL TABLE%' ORDER BY name"
            ).fetchall()
            if include_columns:
                # Publish only a complete catalog. A slow data probe below can
                # time out without silently losing a table in an all-fields check.
                facts["table_columns"] = {
                    table: [name for (name,) in db.execute(
                        "SELECT name FROM pragma_table_xinfo(?) WHERE hidden != 1 ORDER BY cid", (table,)
                    )] for (table,) in tables
                }
            markers = ",".join("?" for _ in _CODES)
            for (table,) in tables:
                columns = db.execute("SELECT name,pk FROM pragma_table_info(?)", (table,)).fetchall()
                primary = [column for column, pk in columns if pk]
                if primary:
                    facts["primary_keys"][table] = primary
                quoted_table = _quote(table)
                for column, pk in columns:
                    if perf_counter() >= deadline:
                        return facts
                    quoted = _quote(column)
                    if _STATUS_NAMES.search(column):
                        # WHERE limits possible disclosures to a fixed safe vocabulary.
                        known = db.execute(f"SELECT DISTINCT CAST({quoted} AS TEXT) FROM {quoted_table} "
                                           f"WHERE lower(CAST({quoted} AS TEXT)) IN ({markers}) ORDER BY 1",
                                           _CODES).fetchall()
                        if known:
                            values = [code for (code,) in known]
                            (all_distinct,) = db.execute(
                                f"SELECT count(DISTINCT CAST({quoted} AS TEXT)) FROM {quoted_table}"
                            ).fetchone()
                            facts["codes"].setdefault(table, {})[column] = {
                                "values": values, "complete": len(values) == all_distinct,
                            }
                    if _DATE_NAMES.search(column):
                        date_shape = f"({quoted} GLOB '[12][0-9][0-9][0-9]-[01][0-9]-[0-3][0-9]*' AND date({quoted}) IS NOT NULL)"
                        matched, count, first, last = db.execute(
                            f"SELECT sum(CASE WHEN {date_shape} THEN 1 ELSE 0 END),count({quoted}),"
                            f"min(CASE WHEN {date_shape} THEN CAST(strftime('%Y',{quoted}) AS INTEGER) END),"
                            f"max(CASE WHEN {date_shape} THEN CAST(strftime('%Y',{quoted}) AS INTEGER) END)"
                            f" FROM {quoted_table}"
                        ).fetchone()
                        if matched and matched == count:
                            facts["dates"].setdefault(table, {})[column] = {
                                "format": "ISO-8601", "years": [first, last],
                            }
                    if not pk and _KEY_NAMES.search(column):
                        multi = db.execute(f"SELECT 1 FROM {quoted_table} WHERE {quoted} IS NOT NULL "
                                           f"GROUP BY {quoted} HAVING count(*) > 1 LIMIT 1").fetchone()
                        if multi:
                            facts["non_unique_keys"].setdefault(table, []).append(column)
    except sqlite3.Error:
        # Views or unsupported sources need not provide these optional hints.
        return facts
    return facts


def _filters_order_status(statement):
    """Inspect row filters in each SELECT, excluding CASE and FILTER in projections."""
    from sqlparse import tokens

    orders = {"orders", "order", "订单", "订单表"}
    named = {"order_status", "order_state", "订单状态"}
    statuses = named | {"status", "state", "状态"}
    for token in statement.flatten():
        if token.ttype not in tokens.DML or token.normalized != "SELECT":
            continue
        block = token.parent
        source = []
        for item in block.tokens[block.token_index(token) + 1:]:
            if item.ttype in tokens.Keyword and item.normalized in {"SELECT", "GROUP BY", "ORDER BY", "HAVING", "LIMIT"}:
                break
            if source or item.ttype in tokens.Keyword and item.normalized == "FROM":
                source.extend(" " if t.ttype in tokens.Comment or t.ttype in tokens.String.Single else t.value
                              for t in item.flatten())
        clause = "".join(source)
        aliases = {}
        for match in _TABLE.finditer(clause):
            table = _identifier(match[1]).casefold()
            alias = _identifier(match[2]).casefold() if match[2] else table
            aliases[table if alias in _RESERVED else alias] = table
        for match in _STATUS_FILTER.finditer(clause):
            column = _identifier(match["column"]).casefold()
            if column not in statuses:
                continue
            alias = _identifier(match["alias"]).casefold() if match["alias"] else None
            possible = {aliases.get(alias)} if alias else set(aliases.values())
            if possible & orders and (possible <= orders or column in named):
                return True
    return False


def reference_contradictions(sql: str, facts: dict, question: str, *, ordered=False, result=None) -> list[str]:
    """Flag clear literal predicates inconsistent with scoped observed facts.

    Not a general SQL semantic proof. Ambiguous alias/table associations are
    intentionally left to the independent coverage review.
    """
    aliases = {}
    table_names = {name.casefold(): name for key in ("codes", "dates") for name in facts[key]}
    for match in _TABLE.finditer(sql):
        table = _identifier(match[1]).casefold()
        alias = _identifier(match[2]).casefold() if match[2] else table
        if alias in _RESERVED:
            alias = table
        aliases.setdefault(alias, set()).add(table)
    reasons = []

    def facts_for(match, group):
        alias = _identifier(match["alias"]).casefold() if match["alias"] else None
        possible = aliases.get(alias, set()) if alias else {table for items in aliases.values() for table in items}
        column = _identifier(match["column"]).casefold()
        if len(possible) != 1:
            return None
        table = table_names.get(next(iter(possible)))
        match_metadata = [(table, field, value) for field, value in facts[group].get(table, {}).items()
                          if field.casefold() == column]
        return match_metadata[0] if len(match_metadata) == 1 else None

    for match in _EQ.finditer(sql):
        if state := facts_for(match, "codes"):
            table, column, values = state
            value = match["value"].replace("''", "'")
            if (value and values["complete"] and value.casefold() not in {code.casefold() for code in values["values"]}
                    and value.casefold() not in question.casefold()):
                reasons.append(f"{table}.{column} 未观察到状态 {value[:32]}；核对本数据源实际编码。")
    for match in _LIKE.finditer(sql):
        if state := facts_for(match, "dates"):
            table, column, data = state
            value = match["value"]
            if ("月" in question and (re.fullmatch(r"%\d{1,2}%?", value) or re.fullmatch(r"%?-\d{1,2}-", value))):
                reasons.append(f"{table}.{column} 是完整日期，不能用日期尾部匹配月份。")
            elif year := re.match(r"([12]\d{3})-\d\d", value):
                if not data["years"][0] <= int(year[1]) <= data["years"][1] and year[1] not in question:
                    reasons.append(f"{table}.{column} 使用了题目与数据都不支持的年份。")
    reasons.extend(_left_join_scope(sql, facts, question))
    reasons.extend(_query_conflicts(sql, facts, question, ordered, result))
    return list(dict.fromkeys(reasons))


def _left_join_scope(sql, facts, question):
    """Recognize a small set of unambiguous conditional LEFT JOIN pitfalls."""
    if re.search(r"\b(?:UNION|INTERSECT|EXCEPT)\b", sql, re.I):
        return []
    # Grouped table joins and complex boolean clauses go to semantic review;
    # only a direct named table + qualified status predicate is caught here.
    left_join = re.compile(
        rf"\bLEFT\s+(?:OUTER\s+)?JOIN\s+({_IDENTIFIER})\s+(?:AS\s+)?({_IDENTIFIER})\s+ON\s+"
        r"(.*?)(?=\b(?:LEFT|RIGHT|INNER|CROSS|JOIN|WHERE|GROUP\s+BY|ORDER\s+BY|HAVING)\b|$)",
        re.I | re.S,
    )
    status_terms = r"(?:成功|失败|有效|无效|已接受|未接受|已完成|未完成)"
    has_total = any(not re.search(status_terms, match[0])
                    for match in re.finditer(r"(?<!没)(?:有|至少一|是否有|存在).{0,15}?(?:记录|活动|操作|明细)", question))
    status_only_membership = re.search(
        rf"(?:列出|仅保留|只保留|只统计|筛出).{{0,30}}(?<!不)(?:存在|曾有|至少).{{0,18}}?{status_terms}.{{0,15}}的",
        question,
    )
    reasons = []
    for match in left_join.finditer(sql):
        table = _identifier(match[1])
        alias = _identifier(match[2])
        clause, after = match[3], sql[match.end():]
        if table not in facts["codes"] or not any(
            item["alias"] is not None and _identifier(item["alias"]).casefold() == alias.casefold()
            and _identifier(item["column"]) in facts["codes"][table]
            for item in _EQ.finditer(clause)
        ):
            continue
        qualified = rf"(?:{re.escape(alias)}|{re.escape(_quote(alias))})\s*\.\s*{_IDENTIFIER}"
        if has_total and re.search(status_terms, question) and re.search(
            rf"\bCOUNT\s*\(\s*(?:DISTINCT\s+)?{qualified}\s*\)", sql, re.I
        ):
            reasons.append("连接时先按状态过滤，会把只含其它状态、但确实有记录的对象从总口径排除。")
        if status_only_membership and not re.search(
            rf"\b(?:EXISTS\s*\(|{qualified}\s+IS\s+NOT\s+NULL\b|"
            rf"COUNT\s*\(\s*(?:DISTINCT\s+)?{qualified}\s*\)\s*>\s*0\b)", after, re.I,
        ):
            reasons.append("题目要求只保留有指定记录的对象，但左连接仍保留没有对应记录的对象。")
    return reasons



def _order_terms(items):
    """Keep commas and keywords in nested expressions out of the outer sort."""
    from sqlparse import tokens

    depth, term = 0, []
    for token in (t for item in items for t in item.flatten()):
        if token.ttype in tokens.Comment:
            continue
        if not depth and token.ttype in tokens.Keyword and token.normalized in {"LIMIT", "OFFSET", "FETCH"}:
            break
        if not depth and token.value == ",":
            yield "".join(term).strip()
            term = []
            continue
        depth += (token.value == "(") - (token.value == ")")
        term.append(token.value)
    yield "".join(term).rstrip("; ").strip()


def _ambiguous_ties(terms, result):
    """Check ties only for keys that bind directly to visible result columns."""
    columns = [name.casefold() for name in result["columns"]]
    keys = []
    for term in terms:
        if term.isdecimal() and 1 <= int(term) <= len(columns):
            keys.append(int(term) - 1)
        elif field := re.fullmatch(rf"(?:{_IDENTIFIER}\s*\.\s*)?({_IDENTIFIER})", term):
            name = _identifier(field[1]).casefold()
            if name not in columns:
                return False
            keys.append(columns.index(name))
        else:
            return False
    rows = set(map(tuple, result["rows"]))
    return len({tuple(row[i] for i in keys) for row in rows}) < len(rows)


def _query_conflicts(sql, facts, question, ordered, result):
    """Inspect row filters and the final result's ordering and grouping."""
    import sqlparse
    from sqlparse import tokens

    parsed = sqlparse.parse(sql)
    if len(parsed) != 1:
        return []
    if re.search(r"不(?:限制|限|区分|筛选)订单状态|订单状态不限", question) and _filters_order_status(parsed[0]):
        return ["题目不限制订单状态，查询却按订单状态筛选了记录。"]
    outer = [token for token in parsed[0].tokens if not token.is_whitespace]
    directions = _DIRECTION.findall(question) if ordered else []
    if directions:
        order = next((i for i, item in enumerate(outer)
                      if item.ttype in tokens.Keyword and item.normalized == "ORDER BY"), None)
        if order is None:
            return ["题目要求排序，结果查询没有指定行顺序。"]
        terms, descending = [], []
        for term in _order_terms(outer[order + 1:]):
            term = re.sub(r"\s+NULLS\s+(?:FIRST|LAST)$", "", term, flags=re.I)
            descending.append(bool(re.search(r"\s+DESC$", term, re.I)))
            terms.append(re.sub(r"\s+(?:ASC|DESC)$", "", term, flags=re.I))
        if descending[:len(directions)] != [value.endswith(("降序", "大到小", "高到低")) for value in directions]:
            return ["查询的排序方向或先后次序与题目要求不一致。"]
        if result and _ambiguous_ties(terms, result):
            return ["排序后仍有不同记录并列，请指定并列时的排序规则。"]
    return _bare_group_projection(outer, facts)


def _bare_group_projection(outer, facts):
    """Reject SQLite's arbitrary choice of a non-grouped, non-aggregate column."""
    from sqlparse import tokens
    from sqlparse.sql import Identifier, IdentifierList

    select = next((i for i, item in enumerate(outer) if item.ttype in tokens.DML and item.normalized == "SELECT"), None)
    group = next((i for i, item in enumerate(outer) if item.ttype in tokens.Keyword and item.normalized == "GROUP BY"), None)
    source = next((i for i, item in enumerate(outer) if item.ttype in tokens.Keyword and item.normalized == "FROM"), None)
    if select is None or group is None or source is None or not select < source < group:
        return []

    def members(items):
        for item in items:
            if item.ttype in tokens.Keyword or item.value == ",":
                continue
            yield from item.get_identifiers() if isinstance(item, IdentifierList) else [item]

    projection = list(members(outer[select + 1:source]))
    end = next((i for i in range(group + 1, len(outer))
                if outer[i].ttype in tokens.Keyword and
                outer[i].normalized in {"HAVING", "ORDER BY", "LIMIT", "UNION", "UNION ALL", "WINDOW"}), len(outer))
    keys = list(members(outer[group + 1:end]))
    slots = {item.get_alias().casefold(): item for item in projection
             if isinstance(item, Identifier) and item.get_alias()}
    field = re.compile(rf"(?:(?P<table>{_IDENTIFIER})\s*\.\s*)?(?P<column>{_IDENTIFIER})"
                       rf"(?:\s+(?:AS\s+)?{_IDENTIFIER})?\s*\Z", re.I)

    def parts(item):
        text_value = item.value.strip()
        if found := field.fullmatch(text_value):
            name = _identifier(found["column"]).casefold()
            if name not in {"null", "true", "false", "current_date", "current_time", "current_timestamp"}:
                return (_identifier(found["table"]).casefold() if found["table"] else None, name)
        return None

    grouped = set()
    for item in keys:
        raw = item.value.strip()
        if raw.isdecimal() and 1 <= int(raw) <= len(projection):
            item = projection[int(raw) - 1]
        elif raw.casefold() in slots:
            item = slots[raw.casefold()]
        if identity := parts(item):
            grouped.add(identity)
    sources = {}
    for match in _TABLE.finditer(" ".join(item.value for item in outer[source:group])):
        table = _identifier(match[1]).casefold()
        alias = _identifier(match[2]).casefold() if match[2] else table
        sources[table if alias in _RESERVED else alias] = table
    primary = {key.casefold(): {column.casefold() for column in value}
               for key, value in facts.get("primary_keys", {}).items() if value}
    errors = []
    for item in projection:
        if not (identity := parts(item)):
            continue
        alias, column = identity
        if identity in grouped or (None, column) in grouped or (alias is None and any(key == column for _, key in grouped)):
            continue
        table = sources.get(alias) if alias else None
        if alias is None and len(sources) == 1:
            alias, table = next(iter(sources.items()))
        if table in primary and all((alias, key) in grouped or (None, key) in grouped for key in primary[table]):
            continue
        errors.append(f"结果列 {column} 没有按当前分组聚合，SQLite 可能任取组内一行。")
    return errors
