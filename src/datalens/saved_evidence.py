"""Explicit explanations of saved results, never a cache for fresh questions."""
import json
import re

import sqlparse
from sqlparse import tokens as sql_tokens
from sqlparse.exceptions import SQLParseError
from sqlparse.sql import Comparison, IdentifierList, Where

_VERB = r"(?:解释|解读|说明)(?:一下)?"
_ANCHOR = r"(?:刚才|刚刚|上一轮|上轮|上一条)\s*的?\s*(?:(?:那|这)(?:一)?(?:个|条)\s*)?"
_REQUEST = re.compile(
    rf"(?:(?:请|帮我)?\s*{_VERB}\s*{_ANCHOR}(?P<after>.+?)"
    rf"|{_ANCHOR}(?P<before>.+?)\s*(?:(?:能|可以|请|帮我)?\s*{_VERB}(?:吗|吧)?|是?什么意思))"
    r"[。！？!?.\s]*"
)
_NUMBERED = re.compile(r"查询\s*#?\s*([1-9][0-9]{0,2})(?:\s*的?\s*结果)?")
_RESULT = re.compile(r"(?:(?P<place>[\u3400-\u9fff]{2,10}?)\s*(?:地区)?\s*的?\s*)?"
                     r"(?:查询)?(?:结果|数据|结论)")
_FRESH_WORDING = re.compile(r"最新|当前|现在|重新|重算|重查|再查|再算|新增|换成|核对|对比|更新|下一")
_MAX_BYTES = 3_600
_MAX_RESULTS = 4
_CITATION = re.compile(r"\[\[query:([1-9][0-9]{0,2})\]\]")
_LOCATION_FIELDS = frozenset({
    "region", "area", "city", "province", "district", "county", "state", "country",
    "区域", "地区", "大区", "城市", "省份", "区县", "国家", "省", "市",
})
_IDENTIFIER = r'(?:[^\W\d][\w]*|"[^"]+"|`[^`]+`|\[[^\]]+\])'
_LOCATION = rf"(?:(?:{_IDENTIFIER})\s*\.\s*)?(?P<field>{_IDENTIFIER})"
_DIRECT_FIELD = re.compile(_LOCATION)
_STRING = r"'(?:[^']|'')*'"
_EQUALITY = (
    re.compile(rf"{_LOCATION}\s*=\s*(?P<value>{_STRING})"),
    re.compile(rf"(?P<value>{_STRING})\s*=\s*{_LOCATION}"),
)


def explanation_request(question):
    match = _REQUEST.fullmatch(question.strip())
    if not match:
        return None
    subject = (match["after"] or match["before"]).strip()
    numbered = _NUMBERED.fullmatch(subject)
    if numbered:
        return None, int(numbered[1])
    result = _RESULT.fullmatch(subject)
    if result and not _FRESH_WORDING.search(subject):
        place = result["place"]
        return (None if place in {"这些", "那些", "全部", "所有"} else place), None
    return None


def _keyword(token, *words):
    return token.ttype in sql_tokens.Keyword and token.normalized in words


def _location(field):
    return field.strip('[]"`').casefold() in _LOCATION_FIELDS


def _same_field(left, right):
    if not _DIRECT_FIELD.fullmatch(left) or not _DIRECT_FIELD.fullmatch(right):
        return False
    def parts(value):
        return [part.strip().strip(chr(96) + '[]"').casefold() for part in value.split(".")]
    a, b = parts(left), parts(right)
    return a == b or (min(len(a), len(b)) == 1 and a[-1] == b[-1])


def _matches_location(sql, columns, rows, place):
    # This is a conservative relevance test, not the execution safety gate.
    # Never treat an arbitrary SQL literal or a projected constant as a place.
    try:
        statements = sqlparse.parse(sql)
    except SQLParseError:
        return False
    if len(statements) != 1 or statements[0].get_type() != "SELECT":
        return False
    stmt = statements[0]
    flat = list(stmt.flatten())
    if (sum(_keyword(t, "SELECT") for t in flat) != 1
            or any(_keyword(t, "WITH", "UNION", "UNION ALL", "INTERSECT", "EXCEPT") for t in flat)):
        return False
    tokens = [t for t in stmt.tokens if not t.is_whitespace]
    from_index = next((i for i, t in enumerate(tokens) if _keyword(t, "FROM")), None)
    if from_index is None:
        return False
    projection = tokens[1:from_index]
    if projection and _keyword(projection[0], "DISTINCT", "ALL"):
        projection = projection[1:]
    if len(projection) == 1:
        fields = projection[0]
        items = list(fields.get_identifiers()) if isinstance(fields, IdentifierList) else [fields]
        group_at = next((i for i, t in enumerate(tokens) if _keyword(t, "GROUP BY")), None)
        grouping = []
        if group_at is not None and group_at + 1 < len(tokens):
            expr = tokens[group_at + 1]
            grouping = list(expr.get_identifiers()) if isinstance(expr, IdentifierList) else [expr]
        direct = [_DIRECT_FIELD.fullmatch(item.value) for item in items]
        if len(items) == len(columns):
            for i, field in enumerate(direct):
                if not field or not _location(field["field"]):
                    continue
                # SQLite allows a bare projected column on an ungrouped
                # aggregate. Its value does not scope that aggregate.
                grouped_by_field = any(_same_field(item.value, items[i].value) for item in grouping)
                if (grouped_by_field or (group_at is None and all(direct))) and any(
                    i < len(row) and row[i] == place for row in rows if isinstance(row, list)
                ):
                    return True

    where = next((t for t in tokens if isinstance(t, Where)), None)
    # BETWEEN owns its own AND, which is not a conjunction boundary.
    if where is None or any(_keyword(t, "OR", "BETWEEN") for t in where.flatten()):
        return False
    # Only a direct affirmative comparison at the WHERE level. In particular,
    # comparisons nested inside NOT or other expressions are not scope proof.
    predicates = [t for t in where.tokens if not t.is_whitespace][1:]
    group = []
    for token in [*predicates, None]:
        if token is None or _keyword(token, "AND"):
            if len(group) == 1 and isinstance(group[0], Comparison):
                for pattern in _EQUALITY:
                    bound = pattern.fullmatch(group[0].value)
                    if bound and _location(bound["field"]) and bound["value"][1:-1].replace("''", "'") == place:
                        return True
            group = []
        else:
            group.append(token)
    return False


def _size(value):
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf8"))


def explanation_payload(target, requested):
    """Return complete, bounded evidence from one exact saved turn."""
    if not target or not requested or target["run_stats"].get("partial_analysis", {}).get("status") == "incomplete":
        return None
    place, explicit = requested
    candidates = []
    relevant = []
    cited = {int(i) for i in _CITATION.findall(target.get("answer") or "")}
    for i, q in enumerate(target["query_results"], 1):
        if explicit is not None and i != explicit:
            continue
        if q.get("status") != "success":
            continue
        sql, columns, rows = q.get("sql"), q.get("columns"), q.get("rows")
        if place and not (isinstance(sql, str) and len(sql) <= _MAX_BYTES and columns
                          and isinstance(rows, list) and _matches_location(sql, columns, rows, place)):
            continue
        relevant.append(i)
        if q.get("truncated") is not False or not isinstance(sql, str) or not columns or not isinstance(rows, list):
            continue
        entry = {"historical_query": i, "sql": sql, "columns": columns, "rows": rows}
        size = _size(entry)
        if size < _MAX_BYTES:
            candidates.append((i not in cited, size, i, entry))

    selected = {}

    def packet(entries):
        omitted = [i for i in relevant if i not in entries]
        evidence = {"turn_id": target["id"], "queried_at": target["created_at"],
                    "historical_results": [entries[i] for i in sorted(entries)]}
        if omitted:
            evidence.update(omitted_queries=omitted[:8], omitted_count=len(omitted))
        return evidence

    for _, _, i, entry in sorted(candidates):
        if len(selected) == _MAX_RESULTS:
            break
        trial = {**selected, i: entry}
        if _size(packet(trial)) <= _MAX_BYTES:
            selected = trial
    if not selected:
        return None
    return {"context": packet(selected), "ref": {"turn_id": target["id"], "queries": sorted(selected)}}
