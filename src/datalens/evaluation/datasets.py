"""User-owned evaluation datasets and explicitly confirmed reference results.

A dataset is bound to one imported source. Reference SQL is parsed through the
same read-only allowlist as the Agent and executed with a SQLite authorizer on
a read-only connection. A preview is not a scoring baseline until the user
confirms the exact server-side result.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
import time
from contextlib import ExitStack, closing, contextmanager
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from threading import RLock
from uuid import uuid4

from sqlparse import tokens as sql_tokens
from sqlparse.lexer import tokenize

from ..guardrails import MAX_SQL_CHARS, SQLGuardError, check_read_only, make_read_only_authorizer
from ..sources import SourceDeleted, SourceError, SourceNotFound
from .reference_facts import explicit_order, reference_business_check, reference_contradictions, reference_facts

MAX_DATASETS = 100
MAX_CASES = 100
MAX_NAME = 80
MAX_DESCRIPTION = 500
MAX_QUESTION = 2000
MAX_CATEGORY = 60
MAX_CHECK_PURPOSE = 240
MAX_ROWS = 100
MAX_COLUMNS = 5
MAX_PREVIEW_COLUMNS = 20
MAX_RESULT_BYTES = 256 * 1024
MAX_REFERENCE_DRAFT_BYTES = 256 * 1024
REFERENCE_TIMEOUT_SECONDS = 8
PREVIEW_TTL_SECONDS = 15 * 60
MAX_PREVIEWS = 128
DEFAULT_TOLERANCE = 1e-6
SUPPORTED_SCORING_VERSIONS = frozenset({1, 2, 3})
DEFAULT_SCORING_VERSION = 3
_ID = re.compile(r"^[a-f0-9]{32}$")
_COLUMN_NAME_ERROR = "结果列名不能为空或重复，请用 AS 设置唯一的列名。"
_COLUMN_EXPRESSION_ERROR = "表格的结果列需要明确的字段名。请用 AS 为常量或表达式设置列名。"
_BARE_SQL_VALUES = {"null", "true", "false", "current_date", "current_time", "current_timestamp"}


class EvaluationDatasetError(ValueError):
    """Invalid dataset, reference SQL, or evaluation case."""


class DatasetNotFound(LookupError):
    """Dataset or case does not exist."""


class DatasetStale(EvaluationDatasetError):
    """The source or edited case changed."""


class ReferencePreviewExpired(EvaluationDatasetError):
    """The confirmation preview is no longer available."""


def has_scoring_version(case: dict) -> bool:
    """Return True whenever a case explicitly carries a scoring_version field."""
    return isinstance(case, dict) and "scoring_version" in case


def validate_scoring_version(version) -> int:
    """Validate an explicit scoring version value, rejecting bool/float/str/None."""
    if type(version) is not int or version not in SUPPORTED_SCORING_VERSIONS:
        raise EvaluationDatasetError("测试题评分版本不受支持（仅支持 1、2 或 3）。")
    return version


def resolve_scoring_version(case: dict) -> int:
    """Resolve scoring version: missing field means historical V1; explicit field must be exact 1 or 2."""
    if not isinstance(case, dict):
        raise EvaluationDatasetError("测试题数据格式无效。")
    if "scoring_version" not in case:
        return 1
    return validate_scoring_version(case["scoring_version"])


def reference_scoring_version(case: dict | None, requested: int | None) -> int:
    current = resolve_scoring_version(case) if case is not None else DEFAULT_SCORING_VERSION
    if requested is None:
        return current
    if validate_scoring_version(requested) not in (current, DEFAULT_SCORING_VERSION):
        raise EvaluationDatasetError("只能保留原评分版本或升级至 V3。")
    return requested


def effective_reference_config(case, question, *, scoring_version=None, answer_format=None, ordered=None, tolerance=None):
    """Resolve omitted comparison options identically for generation and preview."""
    version = reference_scoring_version(case, scoring_version)
    if case is not None:
        if answer_format is None and case.get("answer_format") in ("scalar", "table"):
            answer_format = case["answer_format"]
        requires_config = resolve_scoring_version(case) in (2, 3)
        if ordered is None and (requires_config or "ordered" in case):
            ordered = case.get("ordered")
            if type(ordered) is not bool:
                raise EvaluationDatasetError("已有基准题缺少有效的结果顺序配置，请显式指定后重新预览。")
        if tolerance is None and (requires_config or "tolerance" in case):
            tolerance = case.get("tolerance")
            if type(tolerance) not in (int, float) or not 0 <= tolerance <= 1:
                raise EvaluationDatasetError("已有基准题缺少有效的数值容差配置，请显式指定后重新预览。")
    return {"scoring_version": version, "answer_format": answer_format,
            "ordered": explicit_order(question) if ordered is None else ordered,
            "tolerance": DEFAULT_TOLERANCE if tolerance is None else float(tolerance),
            "case_revision": None if case is None else case["revision"]}


def validate_case_scoring_config(case: dict, *, require_ordered: bool = True,
                                 validate_baseline: bool = False) -> int:
    """Validate version and configuration, including saved evidence at run entry points."""
    version = resolve_scoring_version(case)
    expected = case.get("expected_result")
    checks = case.get("reference_checks")
    if validate_baseline and checks is not None and not isinstance(checks, list):
        raise EvaluationDatasetError("参考检查项列表无效，请重新预览并确认。")
    if expected is None:
        if version in (2, 3) or (validate_baseline and (case.get("reference_sql") or case.get("reference_checks"))):
            raise EvaluationDatasetError("基准题缺少已确认的参考结果，请重新预览并确认。")
        return version
    if version in (2, 3):
        if case.get("answer_format") not in ("scalar", "table"):
            raise EvaluationDatasetError("基准题缺少有效的回答格式配置。")
        if "ordered" in case:
            if type(case["ordered"]) is not bool:
                raise EvaluationDatasetError("基准题的结果顺序配置无效。")
        elif require_ordered:
            raise EvaluationDatasetError("基准题缺少结果顺序配置。")
        if "tolerance" not in case:
            raise EvaluationDatasetError("基准题缺少数值容差配置。")
        tol = case["tolerance"]
        if type(tol) not in (int, float) or not 0 <= tol <= 1:
            raise EvaluationDatasetError("基准题的数值容差配置无效。")
    if validate_baseline:
        _validate_saved_baseline(case, expected, version)
    return version


def _validate_saved_baseline(case: dict, expected: dict, version: int) -> None:
    def validate_result(result, location, *, named=False, scalar=False):
        columns = result.get("columns") if isinstance(result, dict) else None
        rows = result.get("rows") if isinstance(result, dict) else None
        if (
            not isinstance(columns, list) or not 1 <= len(columns) <= MAX_PREVIEW_COLUMNS
            or not all(isinstance(column, str) for column in columns)
            or (named and not _has_named_columns(result))
            or not isinstance(rows, list) or len(rows) > MAX_ROWS
            or any(not isinstance(row, (list, tuple)) or len(row) != len(columns) for row in rows)
            or (scalar and (len(columns) != 1 or len(rows) != 1))
            or result.get("status") != "success" or result.get("truncated") is not False
            or any(type(value) not in (str, int, float, type(None))
                   or (type(value) is float and not math.isfinite(value)) for row in rows for value in row)
        ):
            raise EvaluationDatasetError(f"{location}的参考结果无效，请重新预览并确认。")

    checks = case.get("reference_checks")
    scalar = case.get("answer_format") == "scalar"
    named = version in (2, 3) and case.get("answer_format") == "table"
    sql = case.get("reference_sql")
    if version == 3 and (not isinstance(sql, str) or not sql.strip() or len(sql) > MAX_SQL_CHARS):
        raise EvaluationDatasetError("主参考查询无效，请重新预览并确认。")
    validate_result(expected, "测试题", named=named, scalar=version in (2, 3) and scalar)
    if named and (problem := reference_column_error(expected, sql)):
        raise EvaluationDatasetError(problem)
    used = set()
    for position, part in enumerate(checks or [], 1):
        check_id = part.get("id") if isinstance(part, dict) else None
        if (not isinstance(check_id, str) or not _ID.fullmatch(check_id) or check_id in used
                or not isinstance(part.get("label"), str) or not part["label"].strip()
                or not isinstance(part.get("sql"), str) or not part["sql"].strip()):
            raise EvaluationDatasetError(f"参考检查项 {position} 的结构或标识无效，请重新预览并确认。")
        used.add(check_id)
        validate_result(part.get("expected_result"), f"参考检查项 {position}",
                        named=named or len(checks) > 1)
        if named and (problem := reference_column_error(part["expected_result"], part["sql"])):
            raise EvaluationDatasetError(problem)
    if checks and version in (2, 3) and (
        (scalar and len(checks) > 1) or checks[0]["sql"] != case.get("reference_sql")
        or checks[0]["expected_result"]["columns"] != expected["columns"]
        or json.dumps(checks[0]["expected_result"]["rows"]) != json.dumps(expected["rows"])
    ):
        raise EvaluationDatasetError("主参考结果与首个检查项不一致，请重新预览并确认。")


def reference_sql_key(sql: str) -> tuple:
    """Keep token boundaries, identifiers, literals and comments intact."""
    return tuple(
        (kind, value.upper() if kind in sql_tokens.Keyword else value)
        for kind, value in tokenize(sql.strip()) if kind not in sql_tokens.Whitespace
    )


def duplicate_reference_groups(checks: list[dict]) -> list[list[str]]:
    groups = {}
    for part in checks:
        if part["sql"]:
            groups.setdefault(reference_sql_key(part["sql"]), []).append(part["id"])
    return [ids for ids in groups.values() if len(ids) > 1]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def database_fingerprint(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def schema_fingerprint(path: Path) -> str:
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=1)) as db:
        rows = db.execute(
            "SELECT type,name,tbl_name,sql FROM sqlite_master "
            "WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name"
        ).fetchall()
    payload = json.dumps(rows, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def execute_reference_sql(path: Path, sql: str, *, deadline: float | None = None) -> dict:
    """Execute one bounded SELECT with parser, authorizer, and OS read-only mode."""
    try:
        safe_sql = check_read_only(sql)
    except SQLGuardError as exc:
        message = str(exc).lower()
        if "function" in message and "not permitted" in message:
            raise EvaluationDatasetError("参考 SQL 使用了不允许的函数。") from None
        raise EvaluationDatasetError("参考 SQL 未通过只读安全检查，只允许执行单条 SELECT。") from None

    uri = Path(path).resolve().as_uri() + "?mode=ro"
    deadline = deadline if deadline is not None else time.perf_counter() + REFERENCE_TIMEOUT_SECONDS
    if time.perf_counter() >= deadline:
        raise EvaluationDatasetError("参考 SQL 预览已达到执行时间限制。")
    db = sqlite3.connect(uri, uri=True, timeout=1)
    try:
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        if hasattr(db, "setlimit"):  # Python 3.11+; the read-only authorizer remains active on 3.10.
            db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 512 * 1024)
            db.setlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH, MAX_SQL_CHARS * 4)
            db.setlimit(sqlite3.SQLITE_LIMIT_COLUMN, 200)
        db.set_authorizer(make_read_only_authorizer())
        db.set_progress_handler(lambda: int(time.perf_counter() >= deadline), 1000)
        cursor = db.execute(safe_sql)
        if cursor.description is None:
            raise EvaluationDatasetError("参考 SQL 没有返回结果集，请使用 SELECT 查询。")
        columns = [str(item[0]) for item in cursor.description]
        rows = cursor.fetchmany(MAX_ROWS + 1)
        if not 1 <= len(columns) <= MAX_PREVIEW_COLUMNS:
            raise EvaluationDatasetError("预览结果最多支持 20 列。")
        if len(rows) > MAX_ROWS:
            raise EvaluationDatasetError("参考结果超过 100 行，请在 SQL 中增加筛选或聚合。")
        normalized = []
        for row in rows:
            values = []
            for value in row:
                if isinstance(value, bytes):
                    raise EvaluationDatasetError("参考结果包含二进制字段，暂不支持将其作为评分基准。")
                if isinstance(value, float) and not math.isfinite(value):
                    raise EvaluationDatasetError("参考结果包含非有限数值，无法建立可靠基准。")
                values.append(value)
            normalized.append(values)
        result = {"status": "success", "columns": columns, "rows": normalized, "truncated": False}
        encoded = json.dumps(result, ensure_ascii=False, allow_nan=False).encode("utf-8")
        if len(encoded) > MAX_RESULT_BYTES:
            raise EvaluationDatasetError("参考结果超过保存限制，请减少查询结果。")
        return result
    except EvaluationDatasetError:
        raise
    except sqlite3.Error as exc:
        message = str(exc)
        if "not authorized" in message.lower() or "authorization denied" in message.lower():
            raise EvaluationDatasetError("参考 SQL 被只读安全策略拒绝。") from None
        if "interrupted" in message.lower():
            raise EvaluationDatasetError("参考 SQL 超过 8 秒执行限制，请缩小查询范围。") from None
        raise EvaluationDatasetError("参考 SQL 执行失败，请检查表名、字段名和查询语法。") from None
    finally:
        db.close()


def _has_named_columns(result):
    columns = [column.strip().casefold() for column in result["columns"]]
    return all(columns) and len(set(columns)) == len(columns)


def reference_column_error(result: dict, sql: str | None) -> str | None:
    """Reject SQLite-generated expression labels before sharing output names."""
    if not _has_named_columns(result):
        return _COLUMN_NAME_ERROR

    # SQLite preserves spaces, punctuation and quoted keywords in intentional
    # names. Require a matching SQL identifier or explicit alias for these.
    needs_quoting = {column for column in result["columns"] if not column.isidentifier()
                     or column.casefold() in _BARE_SQL_VALUES}
    if not needs_quoting:
        return None
    if not sql or any(not column.isprintable() for column in needs_quoting):
        return _COLUMN_EXPRESSION_ERROR
    end_quotes = {'"': '"', '`': '`', '[': ']', "'": "'"}
    after_as = False
    for kind, token in tokenize(sql):
        if kind in sql_tokens.Whitespace or kind in sql_tokens.Comment:
            continue
        opening = token[0]
        ending = end_quotes.get(opening)
        if ending and token.endswith(ending) and len(token) >= 2 and (opening != "'" or after_as):
            needs_quoting.discard(token[1:-1].replace(ending * 2, ending))
        elif after_as:
            needs_quoting.discard(token)
        after_as = kind in sql_tokens.Keyword and token.upper() == "AS"
        if not needs_quoting:
            return None
    return _COLUMN_EXPRESSION_ERROR


def reference_check_label(position: int, columns=(), reserved=()) -> str:
    """Name obvious checks from result columns; never infer coverage from the title."""
    text = " ".join(str(column).casefold().replace("_", " ").replace("-", " ") for column in columns)
    matches = [
        label for pattern, label in (
            (r"\b(?:missing|null)(?:[_ ](?:count|rate|rows|cells))?\b|缺失|空值", "缺失值统计"),
            (r"\b(?:duplicate[s]?|dup)(?:[_ ](?:count|rows))?\b|重复", "重复记录统计"),
            (r"\b(?:outlier[s]?|anomal(?:y|ies))(?:[_ ](?:count|rows))?\b|异常", "异常值统计"),
        ) if re.search(pattern, text)
    ]
    fallback = f"检查项 {position}"
    label = matches[0] if len(matches) == 1 else fallback
    i = 1
    while label.casefold() in reserved:
        label = fallback if i == 1 and label != fallback else f"{fallback}（{i}）"
        i += 1
    return label


def _suggestion_manifest(answer: str) -> list[dict]:
    """Read one checklist even if the model wraps it in an explanation."""
    raw = answer.strip()
    if len(raw) > 32768:
        return []
    decoder = json.JSONDecoder()

    def checks(value):
        rows = value.get("checks") if isinstance(value, dict) else None
        return rows if isinstance(rows, list) and all(isinstance(item, dict) for item in rows) else None

    try:
        rows = checks(json.loads(raw))
        if rows is not None:
            return rows
    except (ValueError, RecursionError):
        pass

    matches = []
    for match in re.finditer(r'\{\s*"checks"\s*:', raw):
        try:
            value, _ = decoder.raw_decode(raw, match.start())
        except (ValueError, RecursionError):
            continue
        if (rows := checks(value)) is not None:
            matches.append(rows)
            if len(matches) > 1:
                return []
    return matches[0] if matches else []


def _suggested_query_index(value) -> int | None:
    if type(value) is int:
        return value
    if isinstance(value, str) and (match := re.fullmatch(
        r"(?:\[\[query:([1-9][0-9]{0,5})\]\]|([1-9][0-9]{0,5}))", value.strip(), re.I,
    )):
        return int(match[1] or match[2])
    return None


def reference_suggestions(response: dict, existing: list[dict] | None = None) -> dict:
    """Keep all candidate evidence separate from the checks a user confirms."""
    sql_items = response.get("executed_sql") or []
    query_results = response.get("query_results") or []
    queries, aliases = {}, {}
    failed_attempts = 0
    for index, sql in enumerate(sql_items, 1):
        result = query_results[index - 1] if index <= len(query_results) else {}
        usable = (isinstance(sql, str) and bool(sql.strip()) and len(sql) <= MAX_SQL_CHARS
                  and isinstance(result, dict) and result.get("status") == "success"
                  and result.get("truncated") is not True)
        if not usable:
            failed_attempts += 1
        if not isinstance(sql, str) or not sql.strip() or len(sql) > MAX_SQL_CHARS:
            continue
        queries[index] = {"sql": sql.strip(), "status": "candidate" if usable else "failed"}
        columns = result.get("columns") if isinstance(result, dict) else None
        aliases[index] = columns if isinstance(columns, list) else []
    rows = _suggestion_manifest(str(response.get("answer") or ""))
    claimed, used_names = set(), set()
    output = []
    incomplete = bool(response.get("analysis_incomplete")) or not rows

    def clean_label(value):
        return value.strip()[:MAX_CATEGORY] if isinstance(value, str) else ""

    supplied = {clean_label(item.get("label")).casefold() for item in [*(existing or []), *rows]}

    def append(check_id, label, index, *, keep_label=False):
        index = _suggested_query_index(index)
        candidate = queries.get(index)
        if candidate is not None:
            key = reference_sql_key(candidate["sql"])
            if key in claimed:
                candidate = None
            elif candidate["status"] == "candidate":
                claimed.add(key)
        label = clean_label(label)
        if not label or (not keep_label and label.casefold() in used_names):
            label = reference_check_label(
                len(output) + 1, aliases[index] if candidate is not None else [], supplied | used_names,
            )
        used_names.add(label.casefold())
        output.append({"id": check_id or uuid4().hex, "label": label,
                       **(candidate or {"sql": "", "status": "missing"})})
    if existing:
        if len({item["id"] for item in existing}) != len(existing):
            raise EvaluationDatasetError("参考检查项标识重复。")
        by_id = {}
        for item in rows:
            if isinstance(item.get("id"), str) and item["id"]:
                by_id.setdefault(item["id"], []).append(item)
        expected_ids = {item["id"] for item in existing}
        for check in existing:
            matches = by_id.get(check["id"], [])
            planned = matches[0] if len(matches) == 1 else {}
            manual = clean_label(check.get("label"))
            append(check["id"], manual or planned.get("label"), planned.get("query"), keep_label=bool(manual))
        for item in rows:
            if not item.get("id"):
                append(None, item.get("label"), item.get("query"))
            elif not isinstance(item["id"], str) or item["id"] not in expected_ids:
                incomplete = True
    elif rows:
        for item in rows:
            append(None, item.get("label"), item.get("query"))
    pool = []
    for index, item in queries.items():
        key = reference_sql_key(item["sql"])
        if item["status"] != "candidate" or key in claimed:
            continue
        claimed.add(key)
        pool.append({**item, "label": reference_check_label(index, aliases[index])})
    return {"checks": output, "unassigned": pool, "coverage_unverified": incomplete,
            "failed_attempts": failed_attempts, "generation_incomplete": bool(response.get("analysis_incomplete"))}


def check_reference_draft_budget(checks: list[dict]) -> None:
    size = len(json.dumps(checks, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    if size > MAX_REFERENCE_DRAFT_BYTES:
        raise EvaluationDatasetError("参考草稿总大小超过 256 KiB；请简化个别 SQL，当前草稿未保存。")


def validate_reference_check_ids(checks: list[dict]) -> None:
    ids = [item.get("id") for item in checks]
    if any(not isinstance(value, str) or not _ID.fullmatch(value) for value in ids) or len(set(ids)) != len(ids):
        raise EvaluationDatasetError("参考检查项标识无效或重复。")


class EvaluationDatasetStore:
    """Atomic JSON persistence for user-authored test sets and confirmed baselines."""

    def __init__(self, root: Path, sources):
        self.root = Path(root)
        self.sources = sources
        self.lock = RLock()
        self._previews: dict[str, dict] = {}
        self._draft_generations: dict[tuple[str, str], int] = {}
        self._draft_in_flight: dict[tuple[str, str], int] = {}
        self._draft_seq: int = 0
        self._source_generations: dict[str, int] = {}
        self._source_in_flight: dict[str, int] = {}

    def _path(self, dataset_id: str) -> Path:
        if not isinstance(dataset_id, str) or not _ID.fullmatch(dataset_id):
            raise DatasetNotFound("自定义测试集不存在。")
        return self.root / f"{dataset_id}.json"

    def _read(self, dataset_id: str) -> dict:
        path = self._path(dataset_id)
        try:
            if path.stat().st_size > 5 * 1024 * 1024:
                raise EvaluationDatasetError("测试集文件超过读取限制。")
            data = json.loads(path.read_text(encoding="utf-8"))
        except EvaluationDatasetError:
            raise
        except (OSError, ValueError, TypeError):
            raise DatasetNotFound("自定义测试集不存在或无法读取。") from None
        if (
            not isinstance(data, dict)
            or data.get("id") != dataset_id
            or not isinstance(data.get("source_id"), str)
            or not _ID.fullmatch(data.get("source_id", ""))
            or not isinstance(data.get("name"), str)
            or not isinstance(data.get("cases"), list)
            or len(data["cases"]) > MAX_CASES
            or not isinstance(data.get("source_fingerprint"), str)
            or not re.fullmatch(r"[a-f0-9]{64}", data["source_fingerprint"])
            or not isinstance(data.get("schema_fingerprint"), str)
            or not re.fullmatch(r"[a-f0-9]{64}", data["schema_fingerprint"])
            or any(
                not isinstance(case, dict)
                or not isinstance(case.get("id"), str)
                or not _ID.fullmatch(case.get("id", ""))
                or not isinstance(case.get("question"), str)
                or type(case.get("revision", 0)) is not int
                or case.get("revision", 0) < 0
                for case in data["cases"]
            )
        ):
            raise EvaluationDatasetError("测试集文件结构无效。")
        for case in data["cases"]:
            case.setdefault("revision", 0)
        return data

    def _write(self, dataset: dict) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        path = self._path(dataset["id"])
        temp = path.with_name(path.name + "." + uuid4().hex + ".tmp")
        try:
            payload = json.dumps(dataset, ensure_ascii=False, indent=2, allow_nan=False)
            if len(payload.encode("utf-8")) > 5 * 1024 * 1024:
                raise EvaluationDatasetError("测试集超过 5 MiB 保存限制。")
            temp.write_text(payload, encoding="utf-8")
            temp.replace(path)
        finally:
            try:
                temp.unlink(missing_ok=True)
            except OSError:
                pass

    def _resolve_current(self, dataset: dict):
        try:
            path, meta = self.sources.resolve(dataset["source_id"], allow_archived=True)
        except (SourceError, SourceNotFound):
            raise EvaluationDatasetError("绑定的数据源已不存在，不能继续使用该测试集。") from None
        if meta.get("archived"):
            raise EvaluationDatasetError("绑定的数据源已归档，不能创建或运行评估。")
        try:
            file_digest = database_fingerprint(path)
            schema_digest = schema_fingerprint(path)
        except (OSError, sqlite3.Error):
            raise EvaluationDatasetError("绑定的数据源不可读或已损坏。") from None
        if (file_digest != dataset.get("source_fingerprint")
                or schema_digest != dataset.get("schema_fingerprint")):
            raise DatasetStale("数据源内容或结构已变化，原参考结果已过期。请先复制测试集，再在副本中重新预览并确认参考 SQL。")
        return path, meta, file_digest, schema_digest

    def _decorate(self, dataset: dict) -> dict:
        result = deepcopy(dataset)
        result["reference_protocol"] = 2
        result["reference_rules_version"] = 2
        result["default_scoring_version"] = DEFAULT_SCORING_VERSION
        result["reference_auto_labels"] = True
        result["reference_uncapped_checks"] = True
        result["reference_one_click"] = True
        cases = result.get("cases", [])
        result["case_count"] = len(cases)
        result["needs_confirmation_count"] = sum(
            bool(case.get("needs_confirmation")
                 or (case.get("reference_sql") and case.get("expected_result") is None))
            for case in cases
        )
        result["confirmed_count"] = sum(
            not case.get("needs_confirmation") and bool(case.get("reference_sql"))
            and case.get("expected_result") is not None
            for case in cases
        )
        result["exploration_count"] = sum(
            not case.get("needs_confirmation") and not case.get("reference_sql")
            and case.get("expected_result") is None
            for case in cases
        )
        result["stale"] = False
        result["source_archived"] = False
        result["source_deleted"] = False
        result["source_available"] = True
        try:
            with self.sources.lease(result["source_id"], allow_archived=True, purpose="dataset_read") as (path, meta):
                result["source_archived"] = bool(meta.get("archived"))
                result["source_name"] = meta.get("name", result.get("source_name"))
                if not result["source_archived"]:
                    result["stale"] = (
                        database_fingerprint(path) != result.get("source_fingerprint")
                        or schema_fingerprint(path) != result.get("schema_fingerprint")
                    )
        except SourceDeleted as exc:
            result["source_deleted"] = True
            result["source_name"] = exc.meta.get("name") or result.get("source_name")
            result["source_available"] = False
            result["stale"] = True
        except (SourceError, SourceNotFound, OSError, sqlite3.Error):
            result["source_available"] = False
            result["stale"] = True
        return result

    def list(self) -> list[dict]:
        with self.lock:
            if not self.root.exists():
                return []
            items = []
            for path in self.root.glob("*.json"):
                if not _ID.fullmatch(path.stem):
                    continue
                try:
                    dataset = self._read(path.stem)
                    item = self._decorate(dataset)
                    item.pop("cases", None)
                    items.append(item)
                except (DatasetNotFound, EvaluationDatasetError, OSError, ValueError, TypeError, KeyError):
                    continue
            items.sort(key=lambda item: item.get("updated_at", ""), reverse=True)
            return items[:MAX_DATASETS]

    def get(self, dataset_id: str) -> dict:
        with self.lock:
            return self._decorate(self._read(dataset_id))

    @staticmethod
    def _clean_text(value, label, maximum, *, required=False):
        if not isinstance(value, str):
            raise EvaluationDatasetError(f"{label}格式不正确。")
        value = value.strip()
        if required and not value:
            raise EvaluationDatasetError(f"请填写{label}。")
        if len(value) > maximum:
            raise EvaluationDatasetError(f"{label}不能超过 {maximum} 个字符。")
        if any(ord(char) < 32 and char not in "\n\t" for char in value):
            raise EvaluationDatasetError(f"{label}包含无效字符。")
        return value

    @staticmethod
    def _case_at_revision(dataset, case_id, expected_revision, *, require_revision=False, preview_revision=None):
        if expected_revision is not None and (type(expected_revision) is not int or expected_revision < 0):
            raise EvaluationDatasetError("测试题版本无效。")
        case = next((item for item in dataset["cases"] if item["id"] == case_id), None)
        if expected_revision is not None and (case is None or case["revision"] != expected_revision):
            raise DatasetStale("这道测试题已在别处修改或删除，请查看最新版本。")
        if preview_revision is not None and (case is None or case["revision"] != preview_revision):
            raise DatasetStale("这道测试题在预览后已修改或删除，请查看最新版本并重新预览。")
        if case is None:
            raise DatasetNotFound("测试题不存在。")
        if expected_revision is None and (require_revision or has_scoring_version(case)):
            raise DatasetStale("缺少编辑时读取的测试题版本，请重新打开测试题。")
        return case

    @staticmethod
    def _validate_comparison_options(ordered, tolerance):
        if ordered is not None and type(ordered) is not bool:
            raise EvaluationDatasetError("结果顺序配置不正确。")
        if tolerance is not None and (
            type(tolerance) not in (int, float) or not 0 <= tolerance <= 1
        ):
            raise EvaluationDatasetError("数值容差必须在 0 到 1 之间。")

    def create(self, source_id: str, name: str, description: str = "") -> dict:
        name = self._clean_text(name, "测试集名称", MAX_NAME, required=True)
        description = self._clean_text(description, "测试集说明", MAX_DESCRIPTION)
        with self.lock:
            if len(self.list()) >= MAX_DATASETS:
                raise EvaluationDatasetError("最多保存 100 个自定义测试集。")
            try:
                with self.sources.lease(source_id, purpose="dataset") as (path, meta):
                    dataset = {
                        "id": uuid4().hex, "name": name, "description": description,
                        "source_id": source_id, "source_name": meta.get("name", "用户数据源"),
                        "source_fingerprint": database_fingerprint(path),
                        "schema_fingerprint": schema_fingerprint(path),
                        "cases": [], "created_at": _now(), "updated_at": _now(),
                    }
                    self._write(dataset)
                    return self._decorate(dataset)
            except SourceDeleted:
                raise EvaluationDatasetError("原数据源已永久删除，不能再创建测试集。") from None
            except (SourceError, SourceNotFound):
                raise EvaluationDatasetError("请选择一个有效且未归档的数据源。") from None

    def source_dependencies(self, source_id: str) -> dict:
        """Count persisted test sets that remain as historical records after source deletion."""
        names = []
        if not self.root.exists():
            return {"count": 0, "names": names}
        for path in self.root.glob("*.json"):
            if not _ID.fullmatch(path.stem):
                continue
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict) and data.get("id") == path.stem and data.get("source_id") == source_id:
                    names.append(data.get("name") or "未命名测试集")
            except (OSError, ValueError, TypeError):
                continue
        return {"count": len(names), "names": names}

    def invalidate_source_previews(self, source_id: str) -> None:
        with self.lock:
            if self._source_in_flight.get(source_id, 0) > 0:
                self._source_generations[source_id] = self._source_generations.get(source_id, 0) + 1
            self._previews = {
                key: value for key, value in self._previews.items()
                if value.get("source_id") != source_id
            }


    def duplicate(self, dataset_id: str, name: str | None = None) -> dict:
        """Copy a set onto the current source version; stale baselines require re-confirmation."""
        with self.lock:
            original = self._read(dataset_id)
            if len(self.list()) >= MAX_DATASETS:
                raise EvaluationDatasetError("最多保存 100 个自定义测试集。")
            try:
                with self.sources.lease(original["source_id"], purpose="dataset") as (path, meta):
                    current_file = database_fingerprint(path)
                    current_schema = schema_fingerprint(path)
                    stale = (
                        current_file != original.get("source_fingerprint")
                        or current_schema != original.get("schema_fingerprint")
                    )
                    cloned_name = name
                    if cloned_name is None:
                        cloned_name = (original["name"][:75] + " 副本").strip()
                    cloned_name = self._clean_text(cloned_name, "测试集名称", MAX_NAME, required=True)
                    cloned = {
                        "id": uuid4().hex, "name": cloned_name,
                        "description": original.get("description", ""),
                        "source_id": original["source_id"],
                        "source_name": meta.get("name", original.get("source_name")),
                        "source_fingerprint": current_file,
                        "schema_fingerprint": current_schema,
                        "cases": [], "created_at": _now(), "updated_at": _now(),
                    }
                    for old_case in original.get("cases", []):
                        case = deepcopy(old_case)
                        case["id"] = uuid4().hex
                        case["revision"] = 1
                        if stale and case.get("reference_sql"):
                            case["expected_result"] = None
                            case.pop("reference_review", None)
                            for part in case.get("reference_checks", []):
                                part.pop("expected_result", None)
                            case["confirmed_at"] = None
                            case["needs_confirmation"] = True
                        else:
                            case["needs_confirmation"] = False
                        cloned["cases"].append(case)
                    self._write(cloned)
                    return self._decorate(cloned)
            except SourceDeleted:
                raise EvaluationDatasetError("原数据源已永久删除，不能复制这个测试集。") from None
            except (SourceError, SourceNotFound):
                raise EvaluationDatasetError("原测试集绑定的数据源不可用或已归档。") from None

    def update(self, dataset_id: str, *, name=None, description=None) -> dict:
        with self.lock:
            dataset = self._read(dataset_id)
            if name is not None:
                dataset["name"] = self._clean_text(name, "测试集名称", MAX_NAME, required=True)
            if description is not None:
                dataset["description"] = self._clean_text(description, "测试集说明", MAX_DESCRIPTION)
            if name is None and description is None:
                raise EvaluationDatasetError("没有提供需要修改的内容。")
            dataset["updated_at"] = _now()
            self._write(dataset)
            return self._decorate(dataset)

    def delete(self, dataset_id: str) -> bool:
        with self.lock:
            path = self._path(dataset_id)
            if not path.is_file():
                raise DatasetNotFound("自定义测试集不存在。")
            path.unlink()
            self._previews = {key: value for key, value in self._previews.items()
                              if value.get("dataset_id") != dataset_id}
            return True

    @contextmanager
    def reference_request(self, dataset_id, draft_id):
        """Own the draft across all previews of one request, without holding the lock."""
        if draft_id is None:
            yield None
            return
        if not isinstance(draft_id, str) or not _ID.fullmatch(draft_id):
            raise EvaluationDatasetError("参考结果草稿标识无效。")
        key = (dataset_id, draft_id)
        with self.lock:
            self._draft_seq += 1
            generation = self._draft_seq
            self._draft_generations[key] = generation
            self._draft_in_flight[key] = self._draft_in_flight.get(key, 0) + 1
            self._previews = {
                token: value for token, value in self._previews.items()
                if (value["dataset_id"], value.get("draft_id")) != key
            }
        try:
            yield generation
        finally:
            with self.lock:
                self._draft_in_flight[key] -= 1
                if not self._draft_in_flight[key]:
                    del self._draft_in_flight[key]
                    self._draft_generations.pop(key, None)

    def preview(
        self, dataset_id: str, question: str, reference_sql: str | None = None, *,
        checks: list[dict] | None = None, draft_id: str | None = None,
        answer_format: str | None = None, case_id: str | None = None,
        issue_confirmation: bool = True, expected_revision: int | None = None,
        ordered: bool | None = None, tolerance: float | None = None,
        scoring_version: int | None = None, draft_generation: int | None = None,
        recalculation: str = "not_checked", local_verified: bool = False,
        semantic_conflict: str | None = None, verify_agreement=None,
    ) -> dict:
        if draft_id is not None and (not isinstance(draft_id, str) or not _ID.fullmatch(draft_id)):
            raise EvaluationDatasetError("参考结果草稿标识无效。")
        self._validate_comparison_options(ordered, tolerance)
        explicit_ordered = ordered is not None
        explicit_tolerance = tolerance is not None
        explicit_new_rules = explicit_ordered or explicit_tolerance or scoring_version is not None
        if scoring_version is not None:
            validate_scoring_version(scoring_version)
        answer_format_was_auto = answer_format == "auto"
        if answer_format not in (None, "scalar", "table", "auto"):
            raise EvaluationDatasetError("请选择单值回答或表格回答。")
        if case_id is None and expected_revision is not None:
            raise EvaluationDatasetError("请提供要编辑的测试题。")

        draft_key = (dataset_id, draft_id) if draft_id is not None else None
        source_id = None
        source_registered = False

        try:
            with ExitStack() as lease_stack:
                # Phase 1: short critical section under self.lock to validate, snapshot,
                # record draft generation, and acquire the source lease before releasing self.lock.
                with self.lock:
                    dataset = self._read(dataset_id)
                    case = None if case_id is None else self._case_at_revision(
                        dataset, case_id, expected_revision, require_revision=explicit_new_rules,
                    )
                    if draft_generation is not None and self._draft_generations.get(draft_key) != draft_generation:
                        raise DatasetStale("已有更新的预览请求，请以最新预览结果为准。")
                    self._expire_previews()
                    question = self._clean_text(question, "测试问题", MAX_QUESTION, required=True)
                    config = effective_reference_config(case, question, scoring_version=scoring_version,
                                                       answer_format=answer_format, ordered=ordered, tolerance=tolerance)
                    answer_format, target_version = config["answer_format"], config["scoring_version"]
                    resolved_ordered, resolved_tolerance = config["ordered"], config["tolerance"]
                    if checks is None:
                        if not isinstance(reference_sql, str) or not reference_sql.strip() or len(reference_sql) > MAX_SQL_CHARS:
                            raise EvaluationDatasetError("请填写不超过 16,384 个字符的参考 SQL。")
                    elif reference_sql is not None or not checks:
                        raise EvaluationDatasetError("请提交参考检查项，不能同时提交两种参考格式。")
                    else:
                        if not isinstance(checks, list) or not all(isinstance(item, dict) for item in checks):
                            raise EvaluationDatasetError("参考检查项列表格式无效。")
                        check_reference_draft_budget(checks)
                        validate_reference_check_ids(checks)

                    dataset_snapshot = deepcopy(dataset)
                    source_id = dataset_snapshot["source_id"]
                    source_fingerprint = dataset_snapshot["source_fingerprint"]
                    schema_fingerprint_expected = dataset_snapshot["schema_fingerprint"]
                    case_revision = config["case_revision"]
                    legacy_case_revisions = (
                        {item["id"]: item["revision"] for item in dataset_snapshot["cases"]}
                        if case is None and draft_id is None else None
                    )
                    try:
                        lease_stack.enter_context(self.sources.lease(source_id, purpose="reference_sql"))
                    except SourceDeleted:
                        raise EvaluationDatasetError("原数据源已永久删除，不能再预览参考 SQL。") from None
                    except (SourceError, SourceNotFound):
                        raise EvaluationDatasetError("测试集绑定的数据源不可用或已归档。") from None
                    if draft_generation is None:
                        draft_generation = lease_stack.enter_context(self.reference_request(dataset_id, draft_id))
                    source_generation = self._source_generations.get(source_id, 0)
                    self._source_in_flight[source_id] = self._source_in_flight.get(source_id, 0) + 1
                    source_registered = True

                # Phase 2: lock-free SQL execution and source verification (source lease remains held).
                try:
                    path, meta, file_digest, schema_digest = self._resolve_current(dataset_snapshot)
                    check_results = None
                    if checks is None:
                        result = execute_reference_sql(path, reference_sql)
                        reference_sql = reference_sql.strip()
                        ready = True
                    else:
                        check_results = self._preview_checks(path, checks)
                        first = check_results[0]
                        result, reference_sql = first.get("expected_result"), first["sql"]
                        ready = all(item["status"] == "success" for item in check_results)
                    if ready and check_results:
                        self._retain_check_metadata(case, question, check_results)
                    duplicates = duplicate_reference_groups(check_results) if check_results and target_version == 3 else []
                    reason = None
                    single_value = (
                        len(check_results or []) <= 1 and result is not None
                        and len(result["columns"]) == 1 and len(result["rows"]) == 1
                    )
                    if answer_format == "auto":
                        answer_format = "scalar" if ready and single_value else "table"
                    if answer_format == "table":
                        if check_results is not None:
                            for part in check_results:
                                if part["status"] == "success":
                                    if problem := reference_column_error(part["expected_result"], part["sql"]):
                                        part.update(status="failed", error=problem)
                                        ready = False
                        else:
                            reason = reference_column_error(result, reference_sql)
                            ready = reason is None
                    if answer_format == "scalar" and (len(check_results or []) > 1 or (result is not None and not single_value)):
                        ready = False
                        reason = "单值回答只能使用一项 1 行 1 列的参考结果；请改用表格回答。"
                    review = {"execution_success": all(part.get("execution_success", False) for part in check_results)
                              if check_results is not None else result is not None,
                              "recalculation": recalculation, "semantic_status": "pending",
                              "basis": ("local_null_plan" if local_verified else
                                        "model_agreement" if recalculation == "matched" else "executed_sql"),
                              "reason": reason or next((part["error"] for part in check_results or [] if part.get("error")), None)}
                    if ready and issue_confirmation and not semantic_conflict:
                        if verify_agreement is not None:
                            semantic_conflict = verify_agreement({"checks": check_results})
                            if semantic_conflict:
                                review["recalculation"] = "conflict"
                        if not semantic_conflict and local_verified and recalculation == "matched":
                            review.update(semantic_status="verified", basis="local_null_plan")
                        elif not semantic_conflict:
                            records = check_results or [{"sql": reference_sql, "expected_result": result}]
                            if recalculation == "not_checked":
                                facts = reference_facts(path)
                                for record in records:
                                    conflicts = reference_contradictions(
                                        record["sql"], facts, question, ordered=resolved_ordered,
                                        result=record["expected_result"],
                                    )
                                    if conflicts:
                                        semantic_conflict = conflicts[0]
                                        break
                            try:
                                finding = None if semantic_conflict else reference_business_check(
                                    question, records, lambda sql: execute_reference_sql(path, sql), reference_sql_key,
                                )
                            except EvaluationDatasetError:
                                finding = None  # Evidence unavailable; require human review.
                            if finding is not None:
                                status, basis, problem = finding
                                review.update(semantic_status=status, basis=basis, reason=problem)
                                if status == "conflict":
                                    ready = False
                                    reason = problem
                    if semantic_conflict:
                        ready = False
                        reason = semantic_conflict
                        review.update(semantic_status="conflict", reason=reason)
                    self._resolve_current(dataset_snapshot)
                except SourceDeleted:
                    raise EvaluationDatasetError("原数据源已永久删除，不能再预览参考 SQL。") from None
                except (SourceError, SourceNotFound):
                    raise EvaluationDatasetError("测试集绑定的数据源不可用或已归档。") from None

                # Phase 3: short critical section under self.lock to re-validate dataset/case/draft
                # consistency and commit into the bounded preview cache.
                with self.lock:
                    latest = self._read(dataset_id)
                    if (
                        latest["source_id"] != source_id
                        or latest["source_fingerprint"] != file_digest
                        or latest["schema_fingerprint"] != schema_digest
                        or latest["source_fingerprint"] != source_fingerprint
                        or latest["schema_fingerprint"] != schema_fingerprint_expected
                    ):
                        raise DatasetStale("数据源内容或结构已变化，原参考结果已过期。请先复制测试集，再在副本中重新预览并确认参考 SQL。")
                    if case_id is not None:
                        self._case_at_revision(
                            latest, case_id, expected_revision,
                            require_revision=explicit_new_rules, preview_revision=case_revision,
                        )
                    draft_superseded = (
                        draft_key is not None and self._draft_generations.get(draft_key) != draft_generation
                    )
                    source_invalidated = self._source_generations.get(source_id, 0) != source_generation
                    if draft_superseded or source_invalidated:
                        ready = False
                        preview_id = None
                        if reason is None:
                            reason = (
                                "已有更新的预览请求，请以最新预览结果为准。"
                                if draft_superseded else "数据源预览已失效，请重新执行预览。"
                            )
                    else:
                        ready = ready and issue_confirmation
                        preview_id = uuid4().hex if ready else None
                        if ready:
                            pending = {
                                "dataset_id": dataset_id, "source_id": source_id,
                                "source_fingerprint": file_digest, "schema_fingerprint": schema_digest,
                                "question": question, "reference_sql": reference_sql, "expected_result": result,
                                "checks": check_results, "created_at": time.time(), "draft_id": draft_id,
                                "answer_format": answer_format, "case_id": case_id,
                                "scoring_version": target_version, "duplicate_check_groups": duplicates,
                                "ordered": resolved_ordered, "tolerance": resolved_tolerance,
                                "explicit_new_rules": explicit_new_rules,
                                "answer_format_was_auto": answer_format_was_auto,
                                "explicit_ordered": explicit_ordered,
                                "explicit_tolerance": explicit_tolerance,
                                "reference_review": deepcopy(review),
                            }
                            if case_revision is not None:
                                pending["case_revision"] = case_revision
                            elif legacy_case_revisions is not None:
                                # Older clients identify the edited case only at confirmation time.
                                pending["legacy_case_revisions"] = legacy_case_revisions
                                pending["legacy_case_versions"] = {
                                    item["id"]: item.get("scoring_version", 1) for item in dataset_snapshot["cases"]
                                }
                            if draft_key is not None:
                                self._previews = {
                                    key: value for key, value in self._previews.items()
                                    if (value["dataset_id"], value.get("draft_id")) != draft_key
                                }
                            self._expire_previews()
                            while self._previews and len(self._previews) >= MAX_PREVIEWS:
                                self._previews.pop(next(iter(self._previews)), None)
                            self._previews[preview_id] = pending
                    return {
                        "preview_id": preview_id, "question": question, "reference_sql": reference_sql,
                        "expected_result": deepcopy(result), "checks": deepcopy(check_results),
                        "ready": ready, "reason": reason, "answer_format": answer_format,
                        "scoring_version": target_version, "duplicate_check_groups": duplicates,
                        "effective_config": {**config, "answer_format": answer_format},
                        "reference_review": review,
                        "confirmation_eligible": ready and review["semantic_status"] == "verified",
                        "source_name": meta.get("name", latest.get("source_name")),
                        "source_fingerprint": file_digest, "schema_fingerprint": schema_digest,
                        "requires_confirmation": True,
                    }
        finally:
            if source_id is not None and source_registered:
                with self.lock:
                    remaining_source = self._source_in_flight.get(source_id, 0) - 1
                    if remaining_source <= 0:
                        self._source_in_flight.pop(source_id, None)
                        self._source_generations.pop(source_id, None)
                    else:
                        self._source_in_flight[source_id] = remaining_source

    @staticmethod
    def _retain_check_metadata(case: dict | None, question: str, checks: list[dict]) -> None:
        if case is None or case.get("needs_confirmation") or case.get("question") != question:
            return
        previous = {item["id"]: item for item in case.get("reference_checks") or []
                    if isinstance(item, dict) and isinstance(item.get("id"), str)}
        for part in checks:
            old = previous.get(part["id"])
            if (not old or not old.get("expected_result") or not isinstance(old.get("sql"), str)
                    or reference_sql_key(old["sql"]) != reference_sql_key(part["sql"])):
                continue
            for key in ("purpose", "field_scope"):
                if key in old and key not in part:
                    part[key] = deepcopy(old[key])

    def _preview_checks(self, path: Path, checks: list[dict]) -> list[dict]:
        deadline = time.perf_counter() + REFERENCE_TIMEOUT_SECONDS
        used_labels = set()
        remaining_bytes = MAX_RESULT_BYTES
        output = []
        names = [self._clean_text(spec.get("label"), "检查项名称", MAX_CATEGORY) for spec in checks]
        explicitly_named = {label.casefold() for label in names if label}
        for position, (spec, label) in enumerate(zip(checks, names), 1):
            check_id = spec["id"]
            sql = spec.get("sql", "")
            if not isinstance(sql, str) or len(sql) > MAX_SQL_CHARS:
                raise EvaluationDatasetError("每个检查项的 SQL 不得超过 16,384 个字符。")
            sql = sql.strip()
            auto = not label
            title = label or reference_check_label(position, reserved=explicitly_named | used_labels)
            item = {"id": check_id, "label": title, "sql": sql, "status": "missing"}
            if "purpose" in spec:
                item["purpose"] = self._clean_text(spec["purpose"], "核对范围", MAX_CHECK_PURPOSE)
            # Only the local planner supplies this schema slice. It is never
            # accepted from the manual Web preview or generated model text.
            if "field_scope" in spec:
                item["field_scope"] = deepcopy(spec["field_scope"])
            output.append(item)
            if not sql:
                item["error"] = "缺少参考 SQL。"
                continue
            if not auto and label.casefold() in used_labels:
                item.update(status="failed", error="检查项名称不能重复。")
                continue
            if not auto:
                used_labels.add(label.casefold())
            try:
                result = execute_reference_sql(path, sql, deadline=deadline)
                item["execution_success"] = True
                if auto:
                    title = reference_check_label(position, result["columns"], explicitly_named | used_labels)
                    used_labels.add(title.casefold())
                    item["label"] = title
                size = len(json.dumps(result, ensure_ascii=False, allow_nan=False).encode("utf-8"))
                if size > remaining_bytes:
                    raise EvaluationDatasetError("各检查项的参考结果合计超过保存限制。")
                remaining_bytes -= size
                item["expected_result"] = result
                column_count = len(result["columns"])
                if not 1 <= column_count <= MAX_PREVIEW_COLUMNS:
                    raise EvaluationDatasetError("每个具名参考检查项必须包含 1–20 列。")
                if (len(checks) > 1 or column_count > MAX_COLUMNS) and not _has_named_columns(result):
                    raise EvaluationDatasetError(_COLUMN_NAME_ERROR)
                item.update(status="success", expected_result=result)
            except EvaluationDatasetError as exc:
                item.update(status="failed", error=str(exc))
        return output

    def _expire_previews(self):
        now = time.time()
        self._previews = {
            key: value for key, value in self._previews.items()
            if now - value["created_at"] <= PREVIEW_TTL_SECONDS
        }

    def confirm_case(self, dataset_id: str, preview_id: str, *, confirmed: bool,
                     category: str = "自定义", answer_format: str | None = None,
                     ordered: bool | None = None, tolerance: float | None = None,
                     case_id: str | None = None, draft_id: str | None = None,
                     expected_revision: int | None = None, scoring_version: int | None = None,
                     keep_duplicate_checks: bool = False, business_reviewed: bool = False) -> dict:
        if confirmed is not True:
            raise EvaluationDatasetError("请先核对参考 SQL 和实际查询结果，再明确确认。")
        category = self._clean_text(category, "题目分类", MAX_CATEGORY, required=True)
        if answer_format not in (None, "scalar", "table"):
            raise EvaluationDatasetError("回答评分格式不受支持。")
        self._validate_comparison_options(ordered, tolerance)
        if scoring_version is not None:
            validate_scoring_version(scoring_version)
        if case_id is None and expected_revision is not None:
            raise EvaluationDatasetError("请提供要编辑的测试题。")
        with self.lock:
            self._expire_previews()
            dataset = self._read(dataset_id)
            try:
                with self.sources.lease(dataset["source_id"], purpose="dataset"):
                    self._resolve_current(dataset)
                    preview = self._previews.get(preview_id)
                    if not preview or preview.get("dataset_id") != dataset_id:
                        raise ReferencePreviewExpired("参考结果预览已过期，请重新执行预览。")
                    explicit_new_rules = bool(preview.get("explicit_new_rules"))
                    answer_format = answer_format or preview.get("answer_format") or "table"
                    strict_scope = (
                        explicit_new_rules
                        or bool(preview.get("answer_format_was_auto"))
                        or draft_id is not None
                        or preview.get("case_id") is not None
                    )
                    if preview.get("draft_id") != draft_id or (
                        strict_scope and preview.get("case_id") != case_id
                    ) or (preview.get("answer_format") is not None and preview["answer_format"] != answer_format):
                        raise EvaluationDatasetError("预览与当前草稿或回答格式不一致，请重新预览。")
                    if (preview["source_id"] != dataset["source_id"]
                            or preview["source_fingerprint"] != dataset["source_fingerprint"]
                            or preview["schema_fingerprint"] != dataset["schema_fingerprint"]):
                        raise DatasetStale("本次预览与当前测试集版本不一致，请重新执行预览。")
                    expected_result = preview["expected_result"]
                    if not 1 <= len(expected_result["columns"]) <= MAX_PREVIEW_COLUMNS:
                        raise EvaluationDatasetError(f"评分基准必须包含 1–{MAX_PREVIEW_COLUMNS} 列。")
                    if answer_format == "scalar" and (
                        len(expected_result["columns"]) != 1 or len(expected_result["rows"]) != 1
                        or len(preview.get("checks") or []) > 1
                    ):
                        raise EvaluationDatasetError("标量回答评分要求参考结果恰好为 1 行、1 列。")
                    if answer_format == "table" and preview.get("answer_format") is None:
                        if preview.get("checks"):
                            for part in preview["checks"]:
                                if problem := reference_column_error(part["expected_result"], part["sql"]):
                                    raise EvaluationDatasetError(problem)
                        elif problem := reference_column_error(expected_result, preview["reference_sql"]):
                            raise EvaluationDatasetError(problem)
                    if case_id is None:
                        if len(dataset["cases"]) >= MAX_CASES:
                            raise EvaluationDatasetError("每个测试集最多包含 100 道测试题。")
                        case = {"id": uuid4().hex, "revision": 0}
                        dataset["cases"].append(case)
                    else:
                        preview_revision = preview.get("case_revision") if strict_scope else (
                            preview.get("legacy_case_revisions", {}).get(case_id)
                        )
                        case = self._case_at_revision(
                            dataset, case_id, expected_revision,
                            require_revision=explicit_new_rules, preview_revision=preview_revision,
                        )
                        if preview_revision is None:
                            raise DatasetStale("这道测试题在预览后新增，请针对该题重新预览。")
                        if not explicit_new_rules and len(case.get("reference_checks") or []) > 1 and draft_id is None:
                            raise EvaluationDatasetError("请刷新编辑页面后再保存多项基准，原结果未改变。")
                    target_version = preview["scoring_version"]
                    legacy_binding = preview.get("case_id") is None and case_id is not None
                    if legacy_binding:
                        target_version = validate_scoring_version(preview["legacy_case_versions"][case_id])
                    if scoring_version is not None and scoring_version != target_version:
                        raise EvaluationDatasetError("评分版本与预览不一致，请重新预览。")
                    if target_version == 3 and preview["duplicate_check_groups"] and keep_duplicate_checks is not True:
                        raise EvaluationDatasetError("请移除重复检查项，或明确保留为独立检查项后再确认。")
                    target_ordered = preview["ordered"]
                    target_tolerance = preview["tolerance"]
                    if legacy_binding and target_version in (2, 3):
                        inherited = effective_reference_config(case, preview["question"])
                        if inherited["ordered"] != target_ordered or inherited["tolerance"] != target_tolerance:
                            raise EvaluationDatasetError("原题的比较设置与预览不同，请指定题目后重新预览。")
                    if (ordered is not None and ordered != target_ordered) or (
                        tolerance is not None and float(tolerance) != target_tolerance
                    ):
                        raise EvaluationDatasetError("预览与当前评分设置不一致，请重新预览。")
                    review = preview["reference_review"]
                    if review["semantic_status"] == "conflict":
                        raise EvaluationDatasetError("参考结果存在业务口径冲突，请修正并重新预览。")
                    if review["semantic_status"] == "pending" and business_reviewed is not True:
                        raise EvaluationDatasetError("请先人工核对当前参考结果的业务口径，再确认保存。")
                    ordered, tolerance = target_ordered, target_tolerance
                    confirmed_checks = preview["checks"]
                    if legacy_binding and confirmed_checks:
                        confirmed_checks = deepcopy(confirmed_checks)
                        self._retain_check_metadata(case, preview["question"], confirmed_checks)
                    case.update({
                        "question": preview["question"], "category": category,
                        "reference_sql": preview["reference_sql"],
                        "expected_result": expected_result,
                        "answer_format": answer_format, "ordered": ordered,
                        "tolerance": tolerance, "confirmed_at": _now(),
                        "needs_confirmation": False,
                        "reference_review": {**review, "human_reviewed": review["semantic_status"] == "pending"},
                        "revision": case["revision"] + 1,
                    })
                    if target_version != 1 or has_scoring_version(case):
                        case["scoring_version"] = target_version
                    if confirmed_checks:
                        case["reference_checks"] = [
                            {key: part[key] for key in ("id", "label", "purpose", "field_scope", "sql", "expected_result")
                             if key in part}
                            for part in confirmed_checks
                        ]
                    else:
                        case.pop("reference_checks", None)
                    dataset["updated_at"] = _now()
                    self._write(dataset)
                    self._previews.pop(preview_id, None)
                    return deepcopy(case)
            except SourceDeleted:
                raise EvaluationDatasetError("原数据源已永久删除，不能再确认参考结果。") from None
            except (SourceError, SourceNotFound):
                raise EvaluationDatasetError("测试集绑定的数据源不可用或已归档。") from None

    def update_case(self, dataset_id: str, case_id: str, updates: dict, *, expected_revision: int | None = None) -> dict:
        allowed = {"question", "category", "answer_format", "ordered", "tolerance", "labels"}
        if not updates or set(updates) - allowed:
            raise EvaluationDatasetError("修改参考 SQL 或检查项内容必须重新预览并确认。")
        with self.lock:
            dataset = self._read(dataset_id)
            if self.sources.deleted_meta(dataset["source_id"]):
                raise EvaluationDatasetError("原数据源已永久删除，不能修改历史测试题。")
            case = self._case_at_revision(dataset, case_id, expected_revision)
            if "question" in updates:
                question = self._clean_text(updates["question"], "测试问题", MAX_QUESTION, required=True)
                if case.get("reference_sql") and question != case["question"]:
                    raise EvaluationDatasetError("修改已确认基准的问题必须重新预览并确认参考 SQL。")
                case["question"] = question
            if "category" in updates:
                case["category"] = self._clean_text(updates["category"], "题目分类", MAX_CATEGORY, required=True)
            if "answer_format" in updates:
                value = updates["answer_format"]
                if value not in ("scalar", "table") or case.get("expected_result") is None:
                    raise EvaluationDatasetError("请选择单值或表格回答，并先确认参考结果。")
                if value != case["answer_format"]:
                    raise EvaluationDatasetError("修改回答格式必须重新预览并确认参考 SQL。")
            if "ordered" in updates:
                value = updates["ordered"]
                if type(value) is not bool:
                    raise EvaluationDatasetError("结果顺序配置不正确。")
                if case.get("reference_sql") and value != case.get("ordered", False):
                    raise EvaluationDatasetError("修改结果顺序必须重新预览并确认参考 SQL。")
                case["ordered"] = value
            if "tolerance" in updates:
                value = updates["tolerance"]
                if value is None:
                    raise EvaluationDatasetError("数值容差必须在 0 到 1 之间。")
                self._validate_comparison_options(None, value)
                if case.get("reference_sql") and value != case.get("tolerance", DEFAULT_TOLERANCE):
                    raise EvaluationDatasetError("修改数值容差必须重新预览并确认参考 SQL。")
                case["tolerance"] = float(value)
            if "labels" in updates:
                labels = updates["labels"]
                checks = case.get("reference_checks") or []
                if not isinstance(labels, dict) or not labels or labels.keys() - {part["id"] for part in checks}:
                    raise EvaluationDatasetError("请提供现有检查项的名称。")
                for part in checks:
                    if part["id"] in labels:
                        part["label"] = self._clean_text(labels[part["id"]], "检查项名称", MAX_CATEGORY, required=True)
                if len({part["label"].strip().casefold() for part in checks}) != len(checks):
                    raise EvaluationDatasetError("检查项名称不能重复。")
            case["revision"] += 1
            dataset["updated_at"] = _now()
            self._write(dataset)
            return deepcopy(case)

    def delete_case(self, dataset_id: str, case_id: str, *, expected_revision: int | None = None) -> bool:
        with self.lock:
            dataset = self._read(dataset_id)
            case = self._case_at_revision(dataset, case_id, expected_revision)
            dataset["cases"].remove(case)
            dataset["updated_at"] = _now()
            self._write(dataset)
            return True

    def prepare_run(self, dataset_id: str, case_ids: list[str]):
        if not case_ids or len(case_ids) > MAX_CASES or len(set(case_ids)) != len(case_ids):
            raise EvaluationDatasetError("请选择 1–100 道不重复的测试题。")
        with self.lock:
            dataset = self._read(dataset_id)
            by_id = {case["id"]: case for case in dataset["cases"]}
            if any(case_id not in by_id for case_id in case_ids):
                raise EvaluationDatasetError("测试题已变化，请刷新测试集后重试。")
            selected = [deepcopy(by_id[case_id]) for case_id in case_ids]
            pending = [
                case for case in selected
                if case.get("needs_confirmation")
                or (case.get("reference_sql") and case.get("expected_result") is None)
            ]
            if pending:
                raise EvaluationDatasetError(
                    "所选测试题包含尚未重新确认的参考结果，请先预览并确认参考 SQL。"
                )
            for case in selected:
                validate_case_scoring_config(case, validate_baseline=True)
            try:
                with self.sources.lease(dataset["source_id"], purpose="evaluation_setup"):
                    source_path, meta, file_digest, schema_digest = self._resolve_current(dataset)
                    snapshot = deepcopy(dataset)
                    snapshot["source_name"] = meta.get("name", dataset.get("source_name"))
                    snapshot["source_fingerprint"] = file_digest
                    snapshot["schema_fingerprint"] = schema_digest
                    return snapshot, source_path, selected
            except SourceDeleted:
                raise EvaluationDatasetError("原数据源已永久删除，不能运行这个测试集。") from None
            except (SourceError, SourceNotFound):
                raise EvaluationDatasetError("测试集绑定的数据源不可用或已归档。") from None
