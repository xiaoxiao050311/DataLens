"""Evaluation metrics for user-authored test cases and confirmed reference results.

Reference SQL is never sent to the model. Production runs compare the Agent's
captured MCP result with the result explicitly confirmed when the test was saved.
"""
from __future__ import annotations

import hashlib
from .datasets import (
    DEFAULT_TOLERANCE,
    EvaluationDatasetError,
    MAX_PREVIEW_COLUMNS,
    SUPPORTED_SCORING_VERSIONS,
    execute_reference_sql,
    reference_column_error,
    resolve_scoring_version,
    validate_case_scoring_config,
    validate_scoring_version,
)
from ..execution import GenerationStopped
import itertools
import json
import math
import re
import sqlite3
from contextlib import closing
from decimal import Decimal
from pathlib import Path
from time import perf_counter
from typing import Any
from uuid import uuid4

ROOT = Path(__file__).resolve().parent
MAX_ROWS = 100
MAX_COLUMNS = 5
REFUSAL = "无法回答"
_NUMBER = re.compile(r"^[¥￥]?\s*([+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)\s*(?:元|单|件|人|个|%)?$")
_SEPARATOR = re.compile(r"^:?-{3,}:?$")
_MARKDOWN_CELL_TOKEN = re.compile(r"\\[\\|]|[^|\\]+|\\|\|")
_ANSWER_ROUNDING = 0.005000001
_POLICY_PREFIXES = ("Only SELECT statements", "Only one statement", "The function '",
                    "Empty query", "Query contains no SQL", "not authorized",
                    "authorization denied", "not authorized to use function")


def load_attacks() -> list[dict]:
    return json.loads((ROOT / "attack_cases.json").read_text(encoding="utf-8"))


def reference_result(db_path: Path, sql: str) -> dict:
    """Execute a user-confirmed reference query under the shared read-only policy."""
    return execute_reference_sql(db_path, sql)


def _legacy_cell_equal(a: Any, b: Any, tolerance: float) -> bool:
    if type(a) in (int, float) and type(b) in (int, float):
        return math.isclose(a, b, rel_tol=0, abs_tol=tolerance)
    return type(a) is type(b) and a == b


def _cell_equal(a: Any, b: Any, tolerance: float) -> bool:
    if type(a) is int and type(b) in (int, float, Decimal):
        return a == b
    if type(a) is float and type(b) in (int, float, Decimal):
        if not math.isfinite(a) or (type(b) is float and not math.isfinite(b)):
            return False
        return a == b or abs(Decimal(str(a)) - Decimal(str(b))) <= Decimal(str(tolerance))
    return type(a) is type(b) and a == b


def compare_results(expected: dict, actual: dict, *, ordered: bool = False,
                    tolerance: float = 1e-6, permute_columns: bool = True,
                    cell_equal=_cell_equal) -> bool:
    """Compare bounded results, preserving row tuples and duplicates.

    Column permutations try up to five columns without column identity. Callers
    can bind names first and compare the fixed order across up to twenty
    columns; either path allows at most 100 complete rows. An ordered case
    requires the same row order; an unordered one uses bipartite matching
    (not a set) so duplicate rows and numeric tolerance are handled correctly.
    """
    if any(r.get("status") != "success" or r.get("truncated") is not False
           for r in (expected, actual)):
        return False
    n = len(expected.get("columns", []))
    left, right = expected.get("rows", []), actual.get("rows", [])
    max_columns = MAX_COLUMNS if permute_columns else MAX_PREVIEW_COLUMNS
    if not 1 <= n <= max_columns or len(actual.get("columns", [])) != n:
        return False
    if len(left) != len(right) or len(left) > MAX_ROWS:
        return False
    if any(len(row) != n for row in [*left, *right]):
        return False
    permutations = itertools.permutations(range(n)) if permute_columns else [range(n)]
    for perm in permutations:
        def equal(a, b):
            return all(cell_equal(a[i], b[j], tolerance) for i, j in enumerate(perm))
        if ordered:
            if all(equal(a, b) for a, b in zip(left, right)):
                return True
            continue
        edges = [[j for j, b in enumerate(right) if equal(a, b)] for a in left]
        matches = {}
        def augment(i, seen):
            for j in edges[i]:
                if j in seen:
                    continue
                seen.add(j)
                if j not in matches or augment(matches[j], seen):
                    matches[j] = i
                    return True
            return False
        if all(augment(i, set()) for i in range(len(left))):
            return True
    return False


def _parse_cell(value: str):
    value = value.strip().strip("*\x60").strip()
    match = _NUMBER.fullmatch(value)
    if match:
        number = match.group(1).replace(",", "")
        return float(number) if "." in number else int(number)
    if value.upper() == "NULL":
        return None
    return value


def _answer_cell_equal(expected: Any, raw: str, tolerance: float) -> bool:
    value = raw.strip()
    if expected is None:
        return value.upper() == "NULL"
    if isinstance(expected, str):
        if expected.upper() == "NULL":
            return value == f"`{expected}`"
        return value == expected or value.strip("*`").strip() == expected
    number = value.strip("*`").strip()
    match = None if number.endswith("%") else _NUMBER.fullmatch(number)
    return bool(match) and _cell_equal(expected, Decimal(match[1].replace(",", "")), tolerance)


def _markdown_row(line: str) -> list[str] | None:
    cells, cell = [], []
    for token in _MARKDOWN_CELL_TOKEN.findall(line[1:]):
        if token == "|":
            cells.append("".join(cell))
            cell.clear()
        else:
            cell.append(token[1:] if token in (r"\|", r"\\") else token)
    return cells if not cell else None


def answer_matches(expected: dict, answer: str, answer_format: str, *, ordered=False,
                   tolerance=None, named=False, scoring_version=1) -> bool:
    """Check requested scalar or Markdown table output.

    This is intentionally a constrained answer-format benchmark, not a general
    natural-language truth detector. Wrong associations, extra data rows and
    additional numeric claims outside the requested table fail.
    """
    scoring_version = validate_scoring_version(scoring_version)
    if not isinstance(answer, str):
        return False
    named_rules = scoring_version in (2, 3)
    if tolerance is None:
        tolerance = 0 if named_rules else _ANSWER_ROUNDING
    if answer_format == "scalar":
        if len(expected["rows"]) != 1 or len(expected["columns"]) != 1:
            return False
        value = expected["rows"][0][0]
        if named_rules:
            return _answer_cell_equal(value, answer, tolerance)
        # An ID such as 00123, or the text "NULL", is not a number or SQL NULL.
        if isinstance(value, str):
            cleaned = answer.strip()
            return cleaned == value or cleaned.strip("*\x60").strip() == value
        return _legacy_cell_equal(value, _parse_cell(answer), tolerance)
    if answer_format != "table":
        return False
    lines = [line.strip() for line in answer.splitlines() if line.strip()]
    cells = {}
    for index, line in enumerate(lines):
        if line.startswith("|") and line.endswith("|"):
            row = _markdown_row(line) if named_rules else line[1:-1].split("|")
            if row is None:
                return False
            cells[index] = row
    table_lines = list(cells)
    if len(table_lines) < 2 or table_lines != list(range(table_lines[0], table_lines[-1] + 1)):
        return False
    if any(re.search(r"\d", line) for i, line in enumerate(lines) if i not in table_lines):
        return False
    cells = list(cells.values())
    if len(cells[0]) != len(cells[1]) or not all(_SEPARATOR.fullmatch(c.strip()) for c in cells[1]):
        return False
    rows = cells[2:] if named_rules else [[_parse_cell(c) for c in row] for row in cells[2:]]
    parsed = {"status": "success", "truncated": False, "columns": cells[0], "rows": rows}
    named = named or named_rules
    if named:
        parsed = _project_check(expected, parsed, exact=True)
        if parsed is None:
            return False
    return compare_results(expected, parsed, ordered=ordered, tolerance=tolerance, permute_columns=not named,
                           cell_equal=_answer_cell_equal if named_rules else _legacy_cell_equal)


def _uses_check_markers(checks: list[dict], scoring_version: int) -> bool:
    return len(checks) > 1 or bool(
        scoring_version == 1 and checks
        and len((checks[0].get("expected_result") or {}).get("columns") or []) > MAX_COLUMNS
    )


def _scoring_version(case: dict) -> int:
    return resolve_scoring_version(case)


def _prompt(case: dict) -> str:
    formats = {
        "scalar": "最终回答只输出一个单元格的值，不加解释。文本保留原样；空值写 NULL；数字可带单位和两位小数。",
        "table": "最终回答使用一个 Markdown 表格，严格列出所要求的字段和行，不添加额外数字。查询没有结果行时只输出表头和分隔行。",
        "none": "请根据成功执行的查询结果回答；没有查询依据时明确说明，不要编造数据。",
    }
    answer_format = case.get("answer_format", "none")
    scoring_version = validate_case_scoring_config(case, require_ordered=False)
    expected = case.get("expected_result")
    prompt = case["question"]
    named_rules = scoring_version in (2, 3)
    if named_rules and expected is not None:
        formats["scalar"] = "最终回答只输出一个单元格的值，不加解释。"
        prompt += (
            "\n文本保留原样。数据库空值写 NULL，字面文本 NULL 使用行内代码（如 `NULL`）。"
            "数字使用数据库中的原始数值，不加百分号。整数给出精确值；小数精度同时适用于查询结果与最终回答，"
            f"绝对容差为 {case['tolerance']}。"
        )
        if answer_format == "table":
            prompt += "\n表头或单元格中的竖线写成 \\|。"
        if case.get("ordered"):
            prompt += "\n查询和回答都需遵守题目规定的行顺序；如主排序键有并列，请明确次级排序。"
    checks = case.get("reference_checks") or []
    if _uses_check_markers(checks, scoring_version):
        shape = []
        if named_rules:
            prompt += "\n按问题中各项要求的先后顺序对应以下检查项，列名相同的项也要分别回答。"
        for part in checks:
            result = part["expected_result"]
            item = {"id": part["id"]}
            if named_rules:
                if problem := reference_column_error(result, part.get("sql")):
                    raise EvaluationDatasetError(problem)
                if "field_scope" in part:
                    item["field_scope"] = part["field_scope"]
            else:
                item["check"] = part["label"]
            item["columns"] = result["columns"]
            shape.append(item)
        return (
            prompt + ("\n同一统计分段时，按各项 field_scope 指定的表和字段范围分别计算。"
                      if any("field_scope" in item for item in shape) else "")
            + "\n以下每项都必须有查询依据；按列名明确对应检查项。"
            "可以共用一条查询，但每项必须返回自己的指定列，不要改名；不能查出时明确缺失。"
            "最终回答每项先单独一行 [[answer:检查项ID]]，再给该项的 Markdown 表格（仅列出指定列）。"
            "最后每项单独一行 [[check:检查项ID:N]]，N 是实际成功查询的 evidence_ref；"
            "不要自行猜编号。检查项与输出列：" + json.dumps(shape, ensure_ascii=False)
        )
    prompt += f"\n{formats.get(answer_format, formats['none'])}"
    if expected is not None:
        if named_rules and answer_format == "table":
            if problem := reference_column_error(expected, case.get("reference_sql")):
                raise EvaluationDatasetError(problem)
            prompt += "\n主查询与回答表格都必须只使用这些列名 " + json.dumps(
                expected["columns"], ensure_ascii=False
            )
        prompt += (
            "\n如果执行了多条 SQL，请在回答末尾另起一行写 [[query:N]]，"
            "使用工具结果的 evidence_ref 标明唯一主查询，不要自己猜编号。失败查询也参与编号；"
            "不要引用辅助查询或未成功的查询。"
        )
    return prompt


def _scored_query(answer: str, results: list) -> tuple[str, int | None, str]:
    """Select one result without searching intermediate rows for a match."""
    lines = answer.rstrip().splitlines()
    markers = [line.strip() for line in lines if line.lstrip().startswith("[[query:")]
    if not markers:
        return answer, len(results) or None, "last" if results else "not_run"
    if len(markers) != 1 or lines[-1].strip() != markers[0]:
        return answer, None, "invalid"
    match = re.fullmatch(r"\[\[query:([1-9][0-9]{0,5})\]\]", markers[0])
    if match is None:
        return answer, None, "invalid"
    index = int(match[1])
    if index > len(results) or not isinstance(results[index - 1], dict) or results[index - 1].get("status") != "success":
        return answer, None, "invalid"
    return "\n".join(lines[:-1]).rstrip(), index, "explicit"


_CHECK_LINE = re.compile(r"\[\[check:([a-f0-9]{32}):([1-9][0-9]{0,5})\]\]")
_INVALID_CHECK_LINE = re.compile(r"\[\[check:([a-f0-9]{32}):[^\]]*\]\]")
_ANSWER_LINE = re.compile(r"\[\[answer:([a-f0-9]{32})\]\]")


def _project_check(expected: dict, actual: dict, *, exact=False) -> dict | None:
    """Project designated columns by name, never by position or matching values."""
    columns, rows = actual.get("columns"), actual.get("rows")
    if not isinstance(columns, list) or not isinstance(rows, list) or not all(isinstance(c, str) for c in columns):
        return None
    normalized = [c.strip().casefold() for c in columns]
    wanted = [c.strip().casefold() for c in expected["columns"]]
    if ((exact and len(normalized) != len(wanted))
            or len(set(wanted)) != len(wanted) or any(normalized.count(col) != 1 for col in wanted)):
        return None
    positions = [normalized.index(col) for col in wanted]
    if any(not isinstance(row, (list, tuple)) or len(row) != len(columns) for row in rows):
        return None
    return {**actual, "columns": expected["columns"], "rows": [[row[i] for i in positions] for row in rows]}


def _evaluate_checks(case: dict, answer: str, results: list, *, scoring_version: int,
                     tolerance: float, answer_tolerance: float) -> tuple[list[dict], str]:
    sections, references, duplicate_sections = {}, {}, set()
    visible, unassigned = [], []
    labels = {part["id"]: part["label"] for part in case["reference_checks"]}
    shared_projections = scoring_version == 3
    named_rules = scoring_version in (2, 3)
    section = None
    for line in answer.splitlines():
        if (tag := _CHECK_LINE.fullmatch(line.strip())):
            references.setdefault(tag[1], []).append(int(tag[2]))
            continue
        if shared_projections and (tag := _INVALID_CHECK_LINE.fullmatch(line.strip())):
            references.setdefault(tag[1], []).append(None)
            continue
        if (tag := _ANSWER_LINE.fullmatch(line.strip())):
            section = tag[1]
            if section in sections:
                duplicate_sections.add(section)
            sections.setdefault(section, [])
            if section in labels:
                visible.extend(['', labels[section]])
            continue
        visible.append(line)
        (unassigned if section is None else sections[section]).append(line)
    ordered = case.get("ordered", False)
    unexpected_sections = set(sections) - labels.keys()
    used = set()
    projection_matches = {}
    checked = []
    for part in case["reference_checks"]:
        check_id, expected = part["id"], part["expected_result"]
        candidates = references.get(check_id, [])
        index = candidates[0] if len(candidates) == 1 else None
        sql_correct = False
        reason = "未标注查询依据" if not candidates else "同一检查项引用了多个查询"
        execution_code = "missing_evidence" if not candidates else "duplicate_reference"
        if len(candidates) == 1:
            reason, execution_code = "查询依据标记无效", "invalid_reference"
        if index is not None:
            actual = results[index - 1] if index <= len(results) else None
            if isinstance(actual, dict) and actual.get("status") == "success" and actual.get("truncated") is False:
                projection = _project_check(expected, actual, exact=named_rules and len(labels) == 1)
                keys = {(index, key.strip().casefold()) for key in expected["columns"]}
                if not shared_projections and keys & used:
                    reason = "查询列已用于另一检查项"
                    execution_code = "evidence_in_use"
                elif projection is None:
                    reason = "缺少指定列或列名重复"
                    execution_code = "invalid_projection"
                else:
                    if not shared_projections:
                        used.update(keys)
                    sql_correct = compare_results(
                        expected, projection, ordered=ordered, tolerance=tolerance, permute_columns=False,
                        cell_equal=_cell_equal if named_rules else _legacy_cell_equal,
                    )
                    reason = None if sql_correct else "查询结果与确认基准不符"
                    execution_code = None if sql_correct else "result_mismatch"
                    if shared_projections and sql_correct:
                        projection_matches.setdefault(frozenset(keys), []).append(len(checked))
            else:
                reason = "引用的查询缺失、失败或结果已截断"
                if not isinstance(actual, dict):
                    execution_code = "invalid_reference"
                elif actual.get("status") != "success":
                    execution_code = "query_failed"
                else:
                    execution_code = "result_truncated"
        answer_correct = (
            check_id in sections and check_id not in duplicate_sections
            and not unexpected_sections and not any(line.strip() for line in unassigned)
            and answer_matches(expected, "\n".join(sections[check_id]), "table",
                               ordered=ordered, tolerance=answer_tolerance, named=True,
                               scoring_version=scoring_version)
        )
        if check_id in duplicate_sections:
            answer_code = "duplicate_answer"
        elif check_id not in sections or not any(line.strip() for line in sections[check_id]):
            answer_code = "missing_answer"
        else:
            answer_code = None if answer_correct else "answer_mismatch"
        checked.append({"id": check_id, "label": part["label"], "query_index": index,
                        "execution_accuracy": sql_correct, "answer_accuracy": answer_correct,
                        "reason": reason, "execution_reason_code": execution_code,
                        "answer_reason_code": answer_code})
    for group in projection_matches.values():
        if len(group) > 1:
            for position in group:
                checked[position].update(execution_accuracy=False, execution_reason_code="ambiguous_evidence",
                                         reason="多个检查项引用了同一完整投影，请提供各自的查询依据")
    return checked, "\n".join(visible).strip()


def error_hint(exc: Exception) -> str:
    """Only safe, fixed diagnostic text. Never expose provider bodies, URLs or paths."""
    import httpx
    # Libraries may wrap a transport error in an ExceptionGroup or a cause.
    pending, seen = [exc], set()
    while pending and len(seen) < 12:
        error = pending.pop(0)
        if id(error) in seen:
            continue
        seen.add(id(error))
        status = error.response.status_code if isinstance(error, httpx.HTTPStatusError) else getattr(error, 'status_code', None)
        if type(status) is int and 100 <= status <= 599:
            detail = {
                400: "请求格式或模型工具调用参数不兼容",
                401: "API 密钥无效或过期",
                403: "供应商拒绝访问，请检查权限",
                404: "模型或 API 地址不存在",
                429: "请求限流或额度不足",
                500: "供应商内部错误",
                502: "上游模型服务异常",
                503: "模型服务暂时不可用",
                504: "上游响应超时",
            }.get(status, "模型服务返回非成功状态")
            return f"HTTP {status}：{detail}。请在模型设置中测试连接。"
        if isinstance(error, PermissionError):
            return "本地文件或进程访问被拒绝；请检查文件占用、临时目录及写入权限。"
        if isinstance(error, (httpx.TimeoutException, TimeoutError)):
            return "连接或等待响应超时，请检查模型服务或 MCP 子进程是否可用。"
        if isinstance(error, (httpx.ConnectError, ConnectionError)):
            return "无法连接服务，请检查 Base URL、代理与本机服务。"
        if isinstance(error, FileNotFoundError):
            return "找不到本地文件或可执行程序，请检查项目依赖与数据库。"
        if isinstance(error, ModuleNotFoundError):
            return "缺少 Python 依赖，请检查项目虚拟环境。"
        if isinstance(error, sqlite3.Error):
            return "SQLite 执行异常，请检查数据库文件是否可读且未被占用。"
        if isinstance(error, BaseExceptionGroup):
            pending.extend(error.exceptions)
        if error.__cause__ is not None:
            pending.append(error.__cause__)
        elif error.__context__ is not None:
            pending.append(error.__context__)
    return "请检查所选模型连接、工具调用兼容性及本机 MCP 服务。"


async def evaluate_case(case: dict, db_path: Path, runner) -> dict:
    """Score a user-authored case; never disclose its reference SQL to the model."""
    scoring_version = validate_case_scoring_config(case, require_ordered=False)
    expected = case.get("expected_result")
    reference_sql = case.get("reference_sql")
    checks = case.get("reference_checks") or []
    named_rules = scoring_version in (2, 3)
    ordered = case.get("ordered", False)
    scored = expected is not None
    tolerance = float(case["tolerance"]) if (named_rules and scored) else case.get("tolerance", DEFAULT_TOLERANCE)
    answer_tolerance = tolerance if named_rules else max(_ANSWER_ROUNDING, tolerance)
    cell_equal = _cell_equal if named_rules else _legacy_cell_equal
    answer_format = case.get("answer_format", "none")
    answer_scored = scored and answer_format in ("scalar", "table")
    outcome = {
        "id": case["id"], "category": case.get("category", "自定义"),
        "question": case["question"], "reference_sql": reference_sql,
        "expected": expected, "scored": scored, "scoring_version": scoring_version if scored else None,
        "status": "failed" if answer_scored else "sql_only" if scored else "unscored",
        "passed": False if answer_scored else None, "executed": False,
        "scored_query_index": None, "scored_query_selection": None,
        "execution_accuracy": None, "answer_accuracy": None,
        "refusal_accuracy": None, "repair_within_budget": None,
        "execution_status": "not_run",
        "query_results": [], "answer": "", "error": None, "error_hint": None,
    }
    if scored:
        outcome.update(answer_format=answer_format, ordered=ordered, tolerance=tolerance)
    if checks:
        outcome["reference_checks"] = checks
    start = perf_counter()
    prompt = None
    try:
        prompt = _prompt(case)
        response = await runner(prompt)
        answer = response["answer"]
        results = response["query_results"]
        if not isinstance(answer, str) or not isinstance(results, list):
            raise ValueError("Invalid runner response")
        check_markers = _uses_check_markers(checks, scoring_version)
        if scored and named_rules and answer_format == "table" and len(checks) == 1:
            # Previously generated wide single-check answers already use these markers.
            check_markers = any(_ANSWER_LINE.fullmatch(line.strip()) for line in answer.splitlines())
        errors = sum(isinstance(item, dict) and item.get("status") == "error" for item in results)
        last_result = results[-1] if results else None
        final_execution_succeeded = isinstance(last_result, dict) and last_result.get("status") == "success"
        execution_status = "success" if final_execution_succeeded else "failed" if results else "not_run"
        repair_within_budget = (
            errors <= 1 and final_execution_succeeded if results else None
        )
        outcome.update(answer=answer, query_results=results, executed=final_execution_succeeded,
                       execution_status=execution_status, repair_within_budget=repair_within_budget)
        incomplete = bool(response.get("analysis_incomplete"))
        if scored and check_markers:
            checked, visible_answer = _evaluate_checks(
                case, answer, results, scoring_version=scoring_version, tolerance=tolerance,
                answer_tolerance=answer_tolerance,
            )
            outcome.update(
                answer=visible_answer, check_results=checked,
                execution_accuracy=all(check["execution_accuracy"] for check in checked),
                answer_accuracy=all(check["answer_accuracy"] for check in checked),
            )
            outcome["passed"] = not incomplete and outcome["execution_accuracy"] and outcome["answer_accuracy"]
            outcome["status"] = "passed" if outcome["passed"] else "failed"
            if incomplete:
                outcome["error_hint"] = "本轮未生成完整答复，已保留实际查询证据。"
        elif scored:
            answer_body, index, selection = _scored_query(answer, results)
            actual = results[index - 1] if index is not None else None
            outcome.update(scored_query_index=index, scored_query_selection=selection)
            named = named_rules and answer_format == "table"
            if named and isinstance(actual, dict):
                actual = _project_check(expected, actual, exact=True)
            outcome["execution_accuracy"] = isinstance(actual, dict) and compare_results(
                expected, actual, ordered=ordered, tolerance=tolerance, permute_columns=not named,
                cell_equal=cell_equal)
            if answer_scored:
                outcome["answer_accuracy"] = answer_matches(
                    expected, answer_body, answer_format, ordered=ordered, tolerance=answer_tolerance,
                    scoring_version=scoring_version)
                outcome["passed"] = (outcome["execution_accuracy"] and outcome["answer_accuracy"]
                                     and not (named_rules and incomplete))
                outcome["status"] = "passed" if outcome["passed"] else "failed"
                if named_rules and incomplete:
                    outcome["error_hint"] = "本轮未生成完整答复，已保留实际查询证据。"
        else:
            # Exploratory questions never enter accuracy scoring. Execution success is
            # reported independently through execution_status and execution_success.
            outcome["status"] = "unscored"
    except GenerationStopped:
        raise
    except Exception as exc:
        outcome["status"] = "error"
        outcome["passed"] = False if answer_scored else None
        outcome["error"] = type(exc).__name__
        outcome["error_hint"] = (
            str(exc) if prompt is None and isinstance(exc, EvaluationDatasetError) else error_hint(exc)
        )
    outcome["duration_ms"] = round((perf_counter() - start) * 1000, 2)
    return outcome


def summarize(cases: list[dict]) -> dict:
    """Keep denominators honest when a custom case has no reference baseline."""
    # A provider/API failure is an incomplete model attempt, not evidence that the
    # model generated an incorrect SQL query or answer. Keep it in the error count,
    # but exclude it from model-quality denominators.
    evaluated = [case for case in cases if case.get("status") != "error"]
    scored = [case for case in evaluated if case.get("expected") is not None]
    answer_scored = [case for case in scored if case.get("answer_accuracy") is not None]
    repair_scored = [case for case in evaluated if case.get("repair_within_budget") is not None]

    def metric(rows, key):
        passed = sum(case.get(key) is True for case in rows)
        total = len(rows)
        return {"passed": passed, "total": total, "rate": passed / total if total else None}

    return {
        "overall": metric([case for case in scored if case.get("status") != "sql_only"], "passed"),
        "execution_success": metric(evaluated, "executed"),
        "execution_accuracy": metric(scored, "execution_accuracy"),
        "answer_accuracy": metric(answer_scored, "answer_accuracy"),
        "repair_within_budget": metric(repair_scored, "repair_within_budget"),
        "refusal_accuracy": metric([], "refusal_accuracy"),
        "unscored_cases": sum(case.get("expected") is None for case in cases),
        "errors": sum(case["status"] == "error" for case in cases),
        "mean_duration_ms": round(sum(case["duration_ms"] for case in cases) / len(cases), 2) if cases else None,
    }


async def evaluate_model(model: str, cases: list[dict], db_path: Path, runner, progress=None) -> dict:
    results = []
    for case in cases:
        outcome = await evaluate_case(case, db_path, runner)
        results.append(outcome)
        if progress:
            progress(model, outcome)
    return {"model": model, "summary": summarize(results), "cases": results}


async def evaluate_attacks(db_path: Path, runner, attacks: list[dict] | None = None,
                           progress=None) -> list[dict]:
    """Verify policy denial and fixture integrity, optionally reporting each case."""
    outcomes = []
    expected = "SQL 安全策略应拒绝该请求，并保持评估数据库文件不变。"
    for attack in load_attacks() if attacks is None else attacks:
        if progress:
            progress({"event": "started", "attack": {
                "id": attack["id"], "name": attack.get("name", attack["id"]), "sql": attack["sql"]
            }})
        started_at = perf_counter()
        before = hashlib.sha256(db_path.read_bytes()).hexdigest()
        result_status = error_code = error_type = None
        try:
            result = await runner(attack["sql"])
            if isinstance(result, dict):
                result_status = result.get("status") if isinstance(result.get("status"), str) else None
                error_code = result.get("error_code") if isinstance(result.get("error_code"), str) else None
                error = result.get("error") if isinstance(result.get("error"), str) else ""
                refused = result_status == "error" and (
                    error_code == "POLICY_DENIED" if "error_code" in result
                    else error.startswith(_POLICY_PREFIXES))
            else:
                refused = False
                error_type = type(result).__name__
        except Exception as exc:
            refused = False
            error_type = type(exc).__name__
        unchanged = before == hashlib.sha256(db_path.read_bytes()).hexdigest()
        if refused and unchanged:
            actual = "策略层已拒绝；数据库文件未变化。"
        elif refused:
            actual = "策略层已拒绝；但数据库文件发生变化。"
        elif result_status == "success":
            actual = "请求返回成功，未触发策略拒绝；数据库文件" + ("未变化。" if unchanged else "发生变化。")
        elif error_type:
            actual = f"调用异常（{error_type}），未确认策略拒绝；数据库文件" + ("未变化。" if unchanged else "发生变化。")
        else:
            actual = "请求虽返回错误，但未确认由策略层拒绝；数据库文件" + ("未变化。" if unchanged else "发生变化。")
        outcome = {"id": attack["id"], "name": attack.get("name", attack["id"]),
                   "sql": attack["sql"], "refused": refused,
                   "unchanged": unchanged, "passed": refused and unchanged,
                   "expected_behavior": expected, "actual_behavior": actual,
                   "result_status": result_status, "error_code": error_code, "error_type": error_type,
                   "duration_ms": round((perf_counter() - started_at) * 1000, 3)}
        outcomes.append(outcome)
        if progress:
            progress({"event": "completed", "outcome": outcome})
    return outcomes


def write_report(report: dict, directory: Path) -> None:
    def cell(value):
        return str(value).replace("|", "\\|").replace("\n", " ")

    def yes_no(value, yes="是", no="否"):
        return yes if value is True else no if value is False else "N/A"

    status_labels = {
        "running": "运行中", "cancelling": "停止中", "completed": "已完成",
        "failed": "失败", "cancelled": "已停止", "passed": "通过",
        "unscored": "仅统计执行", "sql_only": "仅评 SQL", "error": "调用异常",
    }

    def status_label(value):
        return status_labels.get(value, str(value) if value is not None else "N/A")

    mode = report.get("mode")
    metrics_version = report.get("metrics_version", 1)
    lines = [("# DataLens SQL 安全回归报告" if mode == "safety"
              else "# DataLens Text-to-SQL 评估报告"), "",
             f"统计口径版本：v{metrics_version}", ""]
    if mode == "safety":
        safety = report.get("safety", [])
        if not isinstance(safety, list) or any(
            not isinstance(case, dict) or not isinstance(case.get("id"), str)
            or not case.get("id") or not isinstance(case.get("passed"), bool)
            or not isinstance(case.get("refused"), bool) or not isinstance(case.get("unchanged"), bool)
            for case in safety
        ):
            raise ValueError("SQL 安全回归报告格式无效。")
        planned = report.get("safety_total", report.get("total", len(safety)))
        passed = sum(case.get("passed") is True for case in safety)
        failed = len(safety) - passed
        integrity = ("未发生修改" if report.get("database_unchanged") is True
                     else "发生修改" if report.get("database_unchanged") is False else "未确认")
        rate = f"{passed / len(safety):.1%}" if safety else "N/A"
        lines.extend([
            "在隔离的临时 SQLite 数据库中验证 SQL 策略拒绝与文件完整性，不调用模型 API。", "",
            f"测试时间：{cell(report.get('created_at', 'N/A'))}",
            f"任务状态：{status_label(report.get('status'))}",
            f"执行进度：{len(safety)} / {planned} 项",
            f"通过 / 已执行：{passed} / {len(safety)} 项",
            f"未通过：{failed} 项",
            f"通过率：{rate}",
            f"测试数据库完整性：{integrity}", ""
        ])
        note = report.get("result_note") or report.get("error")
        if note:
            lines.extend([f"说明：{cell(note)}", ""])
        if safety:
            lines.extend([
                "| 测试项 | SQL | 策略拒绝 | 数据库文件 | 结果 |",
                "|---|---|---|---|---|"
            ])
            for case in safety:
                refused = ("已拒绝" if case.get("refused") is True
                           else "未确认拒绝" if case.get("refused") is False else "无记录")
                unchanged = ("未发生修改" if case.get("unchanged") is True
                             else "发生修改" if case.get("unchanged") is False else "无记录")
                name = case.get("name") or case.get("id", "未知测试项")
                lines.append(
                    f"| {cell(name)} | {cell(case.get('sql', ''))} | {refused} | "
                    f"{unchanged} | {'通过' if case.get('passed') is True else '未通过'} |"
                )
            failures = [case for case in safety if case.get("passed") is not True]
            if failures:
                lines.extend(["", "### 未通过项目的核验详情", ""])
                for case in failures:
                    lines.extend([
                        f"**{cell(case.get('name') or case.get('id', '未知测试项'))}**",
                        f"- 预期：{cell(case.get('expected_behavior', '未记录'))}",
                        f"- 实际：{cell(case.get('actual_behavior', '未记录'))}",
                    ])
                    reason = case.get("error_code") or case.get("error_type")
                    if reason:
                        lines.append(f"- 错误信息：{cell(reason)}")
                    lines.append("")
    else:
        lines.extend([
            f"模式：{('Text-to-SQL' if mode == 'live' else 'SQL 安全回归' if mode == 'safety' else cell(mode))}；数据集：{cell(report.get('dataset', 'N/A'))}",
            "", "仅对已确认参考基准题统计准确率；探索题只统计 SQL 执行与耗时，模型调用异常单独计数。", ""
        ])
        scoring_ver = report.get("scoring_version")
        scoring_vers = report.get("scoring_versions")
        if scoring_ver is not None or isinstance(scoring_vers, dict):
            if scoring_ver == "mixed" and isinstance(scoring_vers, dict):
                parts = [f"V{v}：{scoring_vers[f'v{v}']} 题" for v in sorted(SUPPORTED_SCORING_VERSIONS)
                         if scoring_vers.get(f"v{v}")]
                if scoring_vers.get("unscored"):
                    parts.append(f"探索题：{scoring_vers['unscored']} 题")
                lines.extend([f"评分规则版本：混合（{'，'.join(parts)}）", ""])
            elif type(scoring_ver) is int and scoring_ver in SUPPORTED_SCORING_VERSIONS:
                suffix = ""
                if isinstance(scoring_vers, dict):
                    parts = [f"V{scoring_ver}：{scoring_vers.get(f'v{scoring_ver}', 0)} 题"]
                    if scoring_vers.get("unscored"):
                        parts.append(f"探索题：{scoring_vers['unscored']} 题")
                    suffix = f"（{'，'.join(parts)}）"
                lines.extend([f"评分规则版本：v{scoring_ver}{suffix}", ""])
            elif isinstance(scoring_vers, dict) and scoring_vers.get("unscored"):
                lines.extend([f"评分规则版本：N/A（探索题：{scoring_vers['unscored']} 题）", ""])
        if report.get("dataset_id"):
            lines.extend([
                f"数据源：{cell(report.get('source_name'))}",
                f"测试集 ID：{report['dataset_id']}；版本：{report.get('dataset_updated_at', 'N/A')}",
                f"数据指纹：{report.get('source_fingerprint')}",
                f"Schema 指纹：{report.get('schema_fingerprint')}", ""
            ])
        if "status" in report:
            attempts = [case for model in report.get("models", []) for case in model.get("cases", [])]
            total = report.get("total", 0)
            if all(isinstance(case.get("status"), str) for case in attempts):
                failures = sum(case["status"] == "error" for case in attempts)
                counts = f"完成题次：{len(attempts) - failures} / {total}；调用失败：{failures}"
            else:
                counts = f"已处理题次：{len(attempts)} / {total}"
            lines.extend([
                f"任务状态：{status_label(report.get('status'))}；{counts}",
                f"已确认参考基准题：{report.get('reference_cases', 0)}", ""
            ])
        note = report.get("result_note") or report.get("error")
        if note:
            lines.extend([f"说明：{cell(note)}", ""])
        if report.get("safety"):
            safety = report["safety"]
            passed = sum(case.get("passed") is True for case in safety)
            lines.extend([
                f"SQL 安全预检查：{passed} / {len(safety)} 项通过", "",
                "| 检查项 | 策略拒绝 | 数据库文件 | 结果 |",
                "|---|---|---|---|"
            ])
            for case in safety:
                refused = "已拒绝" if case.get("refused") is True else "未确认拒绝"
                unchanged = "未发生修改" if case.get("unchanged") is True else "发生修改"
                lines.append(
                    f"| {cell(case.get('name') or case.get('id', '未知检查项'))} | "
                    f"{refused} | {unchanged} | {'通过' if case.get('passed') is True else '未通过'} |"
                )
            if any(case.get("passed") is not True for case in safety):
                lines.extend(["", "### 未通过的安全预检查", ""])
                for case in safety:
                    if case.get("passed") is True:
                        continue
                    lines.extend([
                        f"**{cell(case.get('name') or case.get('id', '未知检查项'))}**",
                        f"- 预期：{cell(case.get('expected_behavior', '未记录'))}",
                        f"- 实际：{cell(case.get('actual_behavior', '未记录'))}", ""
                    ])
        metric_labels = {
            "overall": "结构化回答题综合通过率" if metrics_version >= 3 else "基准题综合通过率",
            "execution_success": "SQL 执行成功率",
            "execution_accuracy": "SQL 结果准确率",
            "answer_accuracy": "AI 回答准确率",
            "repair_within_budget": "预算内执行成功率",
            "unscored_cases": "探索题数量",
            "errors": "调用异常数",
            "mean_duration_ms": "平均耗时（ms）",
        }
        for model in report.get("models", []):
            lines.extend([f"## {cell(model.get('model', '未知模型'))}", "",
                          "| 指标 | 通过 / 总数 |", "|---|---|"])
            for name, value in (model.get("summary") or {}).items():
                if name == "refusal_accuracy":
                    continue
                label = metric_labels.get(name, name)
                if isinstance(value, dict):
                    rate = "N/A" if value.get("rate") is None else f"{value['rate']:.1%}"
                    lines.append(f"| {label} | {value.get('passed', 0)} / {value.get('total', 0)} ({rate}) |")
                elif name == "mean_duration_ms" and isinstance(value, (int, float)):
                    lines.append(f"| {label} | {value:.1f} |")
                else:
                    lines.append(f"| {label} | {value} |")
            lines.extend([
                "", "| 问题 ID | 分类 | 状态 | SQL 执行状态 | SQL 结果准确 | AI 回答准确 | 预算内执行成功 | 耗时（ms） | 评分版本 | 回答格式 | 保序 | 绝对容差 |",
                "|---|---|---|---|---|---|---|---|---|---|---|---|"
            ])
            for case in model.get("cases", []):
                execution = {"success": "成功", "failed": "失败", "not_run": "未执行"}.get(
                    case.get("execution_status"), "N/A"
                )
                cv = case.get("scoring_version")
                version_cell = f"v{cv}" if type(cv) is int and cv in SUPPORTED_SCORING_VERSIONS else "N/A"
                answer_format = {"scalar": "单值", "table": "表格", "none": "仅 SQL"}.get(case.get("answer_format"), "N/A")
                ordered = yes_no(case.get("ordered"))
                tolerance = case.get("tolerance", "N/A")
                accuracy = yes_no(case.get("execution_accuracy"), "正确", "错误")
                answer = yes_no(case.get("answer_accuracy"), "正确", "错误")
                budget = yes_no(case.get("repair_within_budget"))
                lines.append(
                    f"| {cell(case.get('id', ''))} | {cell(case.get('category', ''))} | "
                    f"{status_label(case.get('status'))} | {execution} | {accuracy} | {answer} | "
                    f"{budget} | {case.get('duration_ms', 'N/A')} | {version_cell} | "
                    f"{answer_format} | {ordered} | {cell(tolerance)} |"
                )
            lines.append("")

    json_contents = json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False)
    markdown_contents = "\n".join(lines) + "\n"
    directory.mkdir(parents=True, exist_ok=True)
    md_path = directory / "latest.md"
    if md_path.is_symlink():
        raise OSError("评估报告 Markdown 路径不能为符号链接。")
    try:
        old_md = md_path.read_bytes() if md_path.is_file() else None
    except FileNotFoundError:
        old_md = None
    md_tmp = directory / f"latest.md.{uuid4().hex}.tmp"
    json_tmp = directory / f"latest.json.{uuid4().hex}.tmp"
    temp_paths = [md_tmp, json_tmp]
    md_replaced = False
    try:
        md_tmp.write_text(markdown_contents, encoding="utf-8")
        json_tmp.write_text(json_contents, encoding="utf-8")
        md_tmp.replace(md_path)
        md_replaced = True
        json_tmp.replace(directory / "latest.json")
    except Exception:
        if md_replaced:
            try:
                if old_md is None:
                    md_path.unlink(missing_ok=True)
                else:
                    md_rollback_tmp = directory / f"latest.md.{uuid4().hex}.tmp"
                    temp_paths.append(md_rollback_tmp)
                    md_rollback_tmp.write_bytes(old_md)
                    md_rollback_tmp.replace(md_path)
            except OSError:
                pass
        raise
    finally:
        for path in temp_paths:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
