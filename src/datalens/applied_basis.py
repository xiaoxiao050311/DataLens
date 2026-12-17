"""Conservative, per-turn display metadata. Never alters or authorizes SQL."""
import re

import sqlparse
from sqlparse import tokens
from sqlparse.exceptions import SQLParseError
from sqlparse.sql import Comment, Comparison, Parenthesis, Where

_STATUS = {
    "settled": "已结算", "paid": "已支付", "completed": "已完成",
    "cancelled": "已取消", "canceled": "已取消", "refunded": "已退款",
    "已结算": "已结算", "已支付": "已支付", "已取消": "已取消", "已退款": "已退款",
}
_STATUS_FIELDS = {"status", "order_status", "订单状态", "状态"}
_PLACE_FIELDS = {"region", "area", "city", "province", "district", "地区", "大区", "区域", "城市", "省份"}
_DATE_FIELDS = {"date", "order_date", "ordered_at", "created_at", "paid_at", "settled_at",
                "shipped_at", "日期", "订单日期", "下单时间", "支付时间", "结算时间"}
_IDENT = r'(?:[^\W\d]\w*|"[^"]+"|\[[^\]]+\]|`[^`]+`)'
_FIELD = rf"(?:(?P<qualifier>{_IDENT})\s*\.\s*)?(?P<field>{_IDENT})"
_COLUMN = re.compile(_FIELD)
_TABLE = re.compile(rf"(?:(?P<schema>{_IDENT})\s*\.\s*)?(?P<name>{_IDENT})"
                    rf"(?:\s+(?:AS\s+)?(?P<alias>{_IDENT}))?", re.I)
_COMPARISON = re.compile(rf"{_FIELD}\s*(?P<op>>=|<=|<>|!=|<|>|=)\s*'(?P<value>[^']+)'")
_LITERAL = r"'[\w-]+'"
_IN_VALUES = re.compile(rf"\(\s*{_LITERAL}(?:\s*,\s*{_LITERAL}){{0,3}}\s*\)")
_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")
_YEAR_EQ = re.compile(rf"strftime\(\s*'%Y'\s*,\s*{_FIELD}\s*\)\s*=\s*'(?P<value>[12][0-9]{{3}})'", re.I)
_NEW_YEAR = re.compile(r"([12][0-9]{3})-01-01")
_PLACE = re.compile(r"[\u3400-\u9fff]{2,10}")


def _keyword(token, *words):
    return token.ttype in tokens.Keyword and token.normalized in words


def _identifier(text):
    if text[:1] in {'"', "[", chr(96)}:
        text = text[1:-1]
    # SQLite identifier case folding is ASCII-only.
    return text.translate(_ASCII_LOWER)


def _table_bindings(statement, where):
    """Read aliases for plain tables only; do not guess derived or self-join roles."""
    sources = {}
    for index, token in enumerate(statement):
        if token is where:
            break
        if not _keyword(token, "FROM") and not (
            token.ttype in tokens.Keyword and token.normalized.endswith("JOIN")
        ):
            continue
        source = next((item for item in statement.tokens[index + 1:] if not item.is_whitespace), None)
        if source is None or not (match := _TABLE.fullmatch(source.value)):
            return {}
        if match["schema"] and _identifier(match["schema"]) != "main":
            return {}
        name = _identifier(match["name"])
        alias = _identifier(match["alias"]) if match["alias"] else name
        if alias in sources or name in sources.values():
            return {}
        sources[alias] = name
    return sources


def _column_key(match, sources):
    if match["qualifier"]:
        table = sources.get(_identifier(match["qualifier"]))
    else:
        table = next(iter(sources.values())) if len(sources) == 1 else None
    return (table, _identifier(match["field"])) if table else None


def _status_label(values):
    if any(value.casefold() not in _STATUS for value in values):
        return None
    present = {_STATUS[value.casefold()] for value in values}
    return "、".join(dict.fromkeys(label for label in _STATUS.values() if label in present))


def _conditions(sql):
    if not isinstance(sql, str) or not sql or len(sql) > 6000:
        return set()
    try:
        statements = sqlparse.parse(sql)
    except SQLParseError:
        return set()
    if len(statements) != 1 or statements[0].get_type() != "SELECT":
        return set()
    statement = statements[0]
    flat = list(statement.flatten())
    if (sum(_keyword(t, "SELECT") for t in flat) != 1 or
            any(_keyword(t, "WITH", "UNION", "UNION ALL", "INTERSECT", "EXCEPT") for t in flat)):
        return set()
    where = next((t for t in statement.tokens if isinstance(t, Where)), None)
    if where is None or any(_keyword(t, "OR", "BETWEEN") for t in where.flatten()):
        return set()

    sources = _table_bindings(statement, where)
    if not sources:
        return set()
    candidates = {}
    dates = {}
    years = {}
    group = []
    for token in [*[t for t in where.tokens if not t.is_whitespace][1:], None]:
        if token is not None and not _keyword(token, "AND"):
            group.append(token)
            continue
        core = [t for t in group if t.ttype not in tokens.Comment and not isinstance(t, Comment)]
        group = []
        if core and core[-1].match(tokens.Punctuation, ";"):
            core.pop()
        if (len(core) == 3 and _keyword(core[1], "IN") and isinstance(core[2], Parenthesis)
                and _IN_VALUES.fullmatch(core[2].value)):
            if (match := _COLUMN.fullmatch(core[0].value)) and (key := _column_key(match, sources)):
                if key[1] in _STATUS_FIELDS:
                    values = tuple(sorted(set(re.findall(r"'([^']+)'", core[2].value))))
                    candidates.setdefault(0, set()).add((key, values, _status_label(values)))
            continue
        if len(core) != 1 or not isinstance(core[0], Comparison):
            continue
        expression = core[0].value
        year = _YEAR_EQ.fullmatch(expression)
        comparison = _COMPARISON.fullmatch(expression)
        if not (match := year or comparison) or not (key := _column_key(match, sources)):
            continue
        field = key[1]
        value = match["value"]
        if year and field in _DATE_FIELDS:
            years.setdefault(key, set()).add(value)
        elif comparison:
            op = match["op"]
            if op == "=" and field in _STATUS_FIELDS:
                candidates.setdefault(0, set()).add((key, (value,), _status_label((value,))))
            elif op == "=" and field in _PLACE_FIELDS:
                candidates.setdefault(1, set()).add((key, value, value if _PLACE.fullmatch(value) else None))
            elif field in _DATE_FIELDS:
                dates.setdefault(key, set()).add((op, value))
    for key, values in years.items():
        if len(values) == 1 and key not in dates:
            year = next(iter(values))
            candidates.setdefault(2, set()).add((key, year, f"{year} 年"))
    for key, bounds in dates.items():
        if len(bounds) != 2 or key in years:
            continue
        limits = dict(bounds)
        lower = _NEW_YEAR.fullmatch(limits.get(">=", ""))
        upper = _NEW_YEAR.fullmatch(limits.get("<", ""))
        if lower and upper and int(lower[1]) + 1 == int(upper[1]):
            candidates.setdefault(2, set()).add((key, lower[1], f"{lower[1]} 年"))
    # Multiple different predicates for the same kind do not fit a single badge.
    return {(order, *next(iter(values))) for order, values in candidates.items()
            if len(values) == 1 and next(iter(values))[2] is not None}


def applied_basis(query_results, scope=None, *, temporary=False):
    """Snapshot only predicates common to successful SQL and separately sent rules."""
    queries = [item.get("sql") for item in query_results if item.get("status") == "success"]
    if not queries:
        return None
    common = set.intersection(*(_conditions(sql) for sql in dict.fromkeys(queries)))
    filters = [label for _, _, _, label in sorted(common)]
    snapshot = {}
    if filters:
        snapshot["filters"] = filters
    if temporary:
        snapshot["temporary"] = True
    elif scope:
        rules = [rule for rule in scope.get("rules", []) if isinstance(rule, str) and 0 < len(rule) <= 160]
        if rules:
            snapshot["rules"] = rules[:4]
    return snapshot or None
