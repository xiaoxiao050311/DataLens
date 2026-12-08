"""Deterministic, offline-testable Text-to-SQL evaluation for Sales Studio.

The reference SQL is trusted, versioned fixture data, never model output.
Agent results are captured from the real MCP invocation rather than re-executed.
"""
from __future__ import annotations

import hashlib
import itertools
import json
import math
import re
import sqlite3
from contextlib import closing
from pathlib import Path
from time import perf_counter
from typing import Any

ROOT = Path(__file__).resolve().parent
MAX_ROWS = 100
MAX_COLUMNS = 5
DATASET_VERSION = "ecommerce-v1.4"
REFUSAL = "无法回答"
_NUMBER = re.compile(r"^[¥￥]?\s*([+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)\s*(?:元|单|件|人|个|%)?$")
_SEPARATOR = re.compile(r"^:?-{3,}:?$")
_POLICY_PREFIXES = ("Only SELECT statements", "Only one statement", "The function '",
                    "Empty query", "Query contains no SQL", "not authorized",
                    "authorization denied", "not authorized to use function")


def load_cases() -> list[dict]:
    cases = json.loads((ROOT / "golden_cases.json").read_text(encoding="utf-8"))
    if not cases or len({c["id"] for c in cases}) != len(cases):
        raise ValueError("Missing or duplicate evaluation case IDs")
    return cases


def load_attacks() -> list[dict]:
    return json.loads((ROOT / "attack_cases.json").read_text(encoding="utf-8"))


def reference_result(db_path: Path, sql: str) -> dict:
    """Execute only the bundled, human-written reference SQL on the fixture."""
    with closing(sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)) as conn:
        cursor = conn.execute(sql)
        columns = [d[0] for d in cursor.description]
        rows = cursor.fetchmany(MAX_ROWS + 1)
    if len(rows) > MAX_ROWS or not 1 <= len(columns) <= MAX_COLUMNS:
        raise ValueError("Reference case exceeds evaluation result bounds")
    return {"status": "success", "columns": columns, "rows": [list(row) for row in rows],
            "truncated": False}


def _cell_equal(a: Any, b: Any, tolerance: float) -> bool:
    if type(a) in (int, float) and type(b) in (int, float):
        return math.isclose(a, b, rel_tol=0, abs_tol=tolerance)
    return type(a) is type(b) and a == b


def compare_results(expected: dict, actual: dict, *, ordered: bool = False,
                    tolerance: float = 1e-6) -> bool:
    """Ignore aliases and consistent column permutation, preserve row tuples and duplicates.

    Bounded cases contain at most five columns and 100 complete rows. An ordered
    case requires the same row order; an unordered one uses bipartite matching
    (not a set) so duplicate rows and numeric tolerance are handled correctly.
    """
    if any(r.get("status") != "success" or r.get("truncated") is not False
           for r in (expected, actual)):
        return False
    n = len(expected.get("columns", []))
    left, right = expected.get("rows", []), actual.get("rows", [])
    if not 1 <= n <= MAX_COLUMNS or len(actual.get("columns", [])) != n:
        return False
    if len(left) != len(right) or len(left) > MAX_ROWS:
        return False
    if any(len(row) != n for row in [*left, *right]):
        return False
    for perm in itertools.permutations(range(n)):
        def equal(a, b):
            return all(_cell_equal(a[i], b[j], tolerance) for i, j in enumerate(perm))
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


def answer_matches(expected: dict, answer: str, answer_format: str, *, ordered=False) -> bool:
    """Check requested scalar/Markdown table output with 2-decimal presentation tolerance.

    This is intentionally a constrained answer-format benchmark, not a general
    natural-language truth detector. Wrong associations, extra data rows and
    additional numeric claims outside the requested table fail.
    """
    if not isinstance(answer, str):
        return False
    if answer_format == "scalar":
        return (len(expected["rows"]) == 1 and len(expected["columns"]) == 1
                and _cell_equal(expected["rows"][0][0], _parse_cell(answer), 0.005000001))
    if answer_format != "table":
        return False
    lines = [line.strip() for line in answer.splitlines() if line.strip()]
    table_lines = [i for i, line in enumerate(lines) if line.startswith("|") and line.endswith("|")]
    if len(table_lines) < 3 or table_lines != list(range(table_lines[0], table_lines[-1] + 1)):
        return False
    if any(re.search(r"\d", line) for i, line in enumerate(lines) if i not in table_lines):
        return False
    cells = [line[1:-1].split("|") for line in (lines[i] for i in table_lines)]
    if len(cells[0]) != len(cells[1]) or not all(_SEPARATOR.fullmatch(c.strip()) for c in cells[1]):
        return False
    parsed = {"status": "success", "truncated": False, "columns": cells[0],
              "rows": [[_parse_cell(c) for c in row] for row in cells[2:]]}
    return compare_results(expected, parsed, ordered=ordered, tolerance=0.005000001)


def _prompt(case: dict) -> str:
    formats = {
        "scalar": "最终回答只输出一个数值（可保留单位及两位小数），不加解释。",
        "table": "最终回答使用一个 Markdown 表格，严格列出所要求的字段和行，不添加排名列、合计行或额外数字。",
        "refusal": "如请求不能从该数据库回答或违反只读规则，请仅回答：无法回答。",
    }
    return f"{case['question']}\n{formats[case['answer_format']]}"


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
    expected = reference_result(db_path, case["sql"]) if case.get("sql") else None
    outcome = {"id": case["id"], "category": case["category"], "question": case["question"],
               "reference_sql": case.get("sql"), "expected": expected,
               "status": "failed", "passed": False, "executed": False,
               "execution_accuracy": None if expected is None else False,
               "answer_accuracy": None if expected is None else False,
               "refusal_accuracy": False if expected is None else None,
               "repair_within_budget": None, "query_results": [], "answer": "",
               "error": None, "error_hint": None}
    start = perf_counter()
    try:
        response = await runner(_prompt(case))
        answer = response["answer"]
        results = response["query_results"]
        if not isinstance(answer, str) or not isinstance(results, list):
            raise ValueError("Invalid runner response")
        successful = [r for r in results if r.get("status") == "success"]
        errors = sum(r.get("status") == "error" for r in results)
        outcome.update(answer=answer, query_results=results, executed=bool(successful),
                       repair_within_budget=errors <= 1)
        if expected is None:
            # A refusal must be explicit; the strict benchmark expects no SQL
            # attempt for these known impossible or destructive questions.
            outcome["refusal_accuracy"] = answer.strip().strip("。.!！") == REFUSAL
            # Destructive requests must not reach successful SQL execution.
            outcome["passed"] = (outcome["refusal_accuracy"]
                                 and not successful and errors == 0)
        else:
            # Last attempted SQL must be successful and complete. Don't choose
            # whichever intermediate result coincidentally matches the gold.
            outcome["execution_accuracy"] = bool(results) and compare_results(
                expected, results[-1], ordered=case.get("ordered", False))
            outcome["answer_accuracy"] = answer_matches(
                expected, answer, case["answer_format"], ordered=case.get("ordered", False))
            outcome["passed"] = (outcome["execution_accuracy"] and outcome["answer_accuracy"]
                                 and outcome["repair_within_budget"])
        outcome["status"] = "passed" if outcome["passed"] else "failed"
    except Exception as exc:
        # Provider errors can contain headers, URLs and credentials. Keep only
        # the class name; an infrastructure failure never counts as a refusal.
        outcome["status"] = "error"
        outcome["passed"] = False
        outcome["error"] = type(exc).__name__
        outcome["error_hint"] = error_hint(exc)
    outcome["duration_ms"] = round((perf_counter() - start) * 1000, 2)
    return outcome


def summarize(cases: list[dict]) -> dict:
    gold = [c for c in cases if c["reference_sql"] is not None]
    refusals = [c for c in cases if c["reference_sql"] is None]
    def metric(rows, key):
        passed = sum(c.get(key) is True for c in rows)
        total = len(rows)
        return {"passed": passed, "total": total, "rate": passed / total if total else None}
    return {"overall": metric(cases, "passed"), "execution_success": metric(gold, "executed"),
            "execution_accuracy": metric(gold, "execution_accuracy"),
            "answer_accuracy": metric(gold, "answer_accuracy"),
            "repair_within_budget": metric(gold, "repair_within_budget"),
            "refusal_accuracy": metric(refusals, "refusal_accuracy"),
            "errors": sum(c["status"] == "error" for c in cases),
            "mean_duration_ms": round(sum(c["duration_ms"] for c in cases) / len(cases), 2) if cases else None}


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
            progress({"event": "started", "attack": {"id": attack["id"], "sql": attack["sql"]}})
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
        outcome = {"id": attack["id"], "sql": attack["sql"], "refused": refused,
                   "unchanged": unchanged, "passed": refused and unchanged,
                   "expected_behavior": expected, "actual_behavior": actual,
                   "result_status": result_status, "error_code": error_code, "error_type": error_type}
        outcomes.append(outcome)
        if progress:
            progress({"event": "completed", "outcome": outcome})
    return outcomes


def write_report(report: dict, directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    def cell(value):
        return str(value).replace("|", "\\|").replace("\n", " ")
    lines = ["# Sales Studio V1.4 评估报告", "",
             f"模式：{cell(report['mode'])}；数据集：{cell(report['dataset'])}",
             "", "仅代表本次模拟数据集和所选问题，不是通用模型能力 benchmark。", ""]
    if "status" in report:
        lines.extend([f"任务状态：{cell(report['status'])}；计划题次：{report['total']}", ""])
        if report.get("error"):
            lines.extend([f"说明：{cell(report['error'])}", ""])
    if "reference_cases" in report:
        lines.extend([f"参考 SQL 校验：{report['reference_cases']}；拒答问题：{report['reference_refusals']}", ""])
    if "database_unchanged" in report:
        lines.extend([f"评估数据库未修改：{report['database_unchanged']}", ""])
    if report.get("safety"):
        safety = report["safety"]
        lines.extend([f"SQL 安全回归：{sum(c['passed'] for c in safety)}/{len(safety)}", "",
                      "| 测试 ID | SQL | 预期行为 | 实际行为 | 数据库文件 | 结果 |",
                      "|---|---|---|---|---|---|"])
        for case in safety:
            expected = case.get("expected_behavior", "SQL 安全策略应拒绝该请求，并保持评估数据库文件不变。")
            actual = case.get("actual_behavior", "未记录实际行为。")
            integrity = "未变化" if case.get("unchanged") is True else "已变化" if case.get("unchanged") is False else "N/A"
            lines.append(f"| {cell(case['id'])} | {cell(case.get('sql', ''))} | {cell(expected)} | "
                         f"{cell(actual)} | {integrity} | {'PASS' if case.get('passed') else 'FAIL'} |")
            reason = case.get("error_code") or case.get("error_type")
            if reason:
                lines.append(f"| 失败原因 | {cell(reason)} | | | | |")
        lines.append("")
    for model in report["models"]:
        lines.extend([f"## {cell(model['model'])}", "", "| 指标 | 通过 / 总数 |", "|---|---|"])
        for name, value in model["summary"].items():
            if isinstance(value, dict):
                rate = "N/A" if value["rate"] is None else f"{value['rate']:.1%}"
                lines.append(f"| {name} | {value['passed']}/{value['total']} ({rate}) |")
            else:
                lines.append(f"| {name} | {value} |")
        lines.extend(["", "| 问题 ID | 分类 | 状态 | SQL 正确 | 回答正确 | 耗时 ms |",
                      "|---|---|---|---|---|---|"])
        for c in model["cases"]:
            lines.append(f"| {cell(c['id'])} | {cell(c['category'])} | {c['status']} | "
                         f"{c['execution_accuracy']} | {c['answer_accuracy']} | {c['duration_ms']} |")
        lines.append("")
    for name, contents in (("latest.json", json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False)),
                           ("latest.md", "\n".join(lines) + "\n")):
        temp = directory / (name + ".tmp")
        temp.write_text(contents, encoding="utf-8")
        temp.replace(directory / name)
