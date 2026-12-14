"""Offline scoring tests using a small generic user-owned SQLite fixture."""
import asyncio
import hashlib
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from contextlib import closing

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from sql_agent.evaluation import (
    compare_results, answer_matches, reference_result, evaluate_case,
    evaluate_model, summarize, write_report, evaluate_attacks,
)
from sql_agent.evaluation.datasets import EvaluationDatasetError


def test_write_report_replaces_markdown_before_json(tmp_path, monkeypatch):
    replaced = []
    replace = Path.replace

    def record_replace(path, target):
        replaced.append(target.name)
        return replace(path, target)

    monkeypatch.setattr(Path, "replace", record_replace)
    report = {"mode": "safety", "dataset": "测试集", "models": []}
    write_report(report, tmp_path)
    assert replaced == ["latest.md", "latest.json"]
    assert json.loads((tmp_path / "latest.json").read_text(encoding="utf-8")) == report
    markdown = (tmp_path / "latest.md").read_text(encoding="utf-8")
    assert "# DataLens SQL 安全回归报告" in markdown
    assert "测试集" not in markdown
    assert not list(tmp_path.glob("*.tmp"))


def test_write_report_serialization_failure_leaves_existing_files_intact(tmp_path):
    report = {"mode": "safety", "dataset": "测试集", "models": []}
    write_report(report, tmp_path)
    before = {path.name: path.read_bytes() for path in tmp_path.iterdir()}
    with pytest.raises(ValueError):
        write_report(dict(report, value=float("nan")), tmp_path)
    assert {path.name: path.read_bytes() for path in tmp_path.iterdir()} == before


@pytest.mark.parametrize("had_markdown", [True, False])
def test_cli_report_json_replace_failure_preserves_old_json_and_cleans_temp_files(tmp_path, monkeypatch, had_markdown):
    old = {"mode": "safety", "dataset": "旧报告", "models": []}
    write_report(old, tmp_path)
    json_path = tmp_path / "latest.json"
    md_path = tmp_path / "latest.md"
    if not had_markdown:
        md_path.unlink()
    before = json_path.read_bytes()
    before_md = md_path.read_bytes() if had_markdown else None
    replace = Path.replace

    def fail_json_replace(path, target):
        if target == json_path:
            raise OSError("injected JSON replacement failure")
        return replace(path, target)

    monkeypatch.setattr(Path, "replace", fail_json_replace)
    with pytest.raises(OSError, match="injected JSON replacement failure"):
        write_report(dict(old, dataset="新报告"), tmp_path)

    assert json_path.read_bytes() == before
    assert json.loads(json_path.read_text(encoding="utf-8")) == old
    assert (md_path.read_bytes() if md_path.exists() else None) == before_md
    assert not list(tmp_path.glob("*.tmp"))


def make_db(path):
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE metrics(category TEXT, amount REAL)")
        db.executemany("INSERT INTO metrics VALUES (?,?)", [
            ("A", 10), ("B", 20), ("A", 5),
        ])
        db.commit()
    return path


def result(rows, columns=None, **kw):
    return {"status": "success", "columns": columns or ["value"], "rows": rows,
            "truncated": False, "duration_ms": 1, "sql": "SELECT 1", **kw}


class EvaluationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db = make_db(self.root / "metrics.db")
        self.sql = "SELECT SUM(amount) FROM metrics"
        self.expected = reference_result(self.db, self.sql)
        self.case = {
            "id": "total", "category": "aggregate", "question": "总金额是多少？",
            "reference_sql": self.sql, "expected_result": self.expected,
            "answer_format": "scalar", "ordered": False, "tolerance": 1e-6,
        }

    def test_value_comparison_ignores_alias_and_consistent_column_order(self):
        a = result([["A", 1], ["B", 2]], ["city", "count"])
        b = result([[2, "B"], [1, "A"]], ["n", "name"])
        self.assertTrue(compare_results(a, b))
        self.assertFalse(compare_results(a, b, ordered=True))
        self.assertFalse(compare_results(a, result([[1, "B"], [2, "A"]], ["n", "name"])))

    def test_duplicate_rows_and_empty_shape_matter(self):
        self.assertFalse(compare_results(result([[1], [1]]), result([[1], [2]])))
        self.assertFalse(compare_results(result([], ["x"]), result([], ["x", "y"])))
        self.assertTrue(compare_results(result([], ["x"]), result([], ["alias"])))

    def test_truncated_error_and_numeric_text_do_not_get_credit(self):
        a = result([[100]])
        self.assertFalse(compare_results(a, dict(a, truncated=True)))
        self.assertFalse(compare_results(a, dict(a, status="error")))
        self.assertFalse(compare_results(a, result([["100"]])))
        self.assertTrue(compare_results(result([[0.333333]]), result([[0.3333331]])))

    def test_scalar_answer_detects_wrong_total_and_unrelated_extra_numbers(self):
        expected = result([[794173.0]])
        self.assertTrue(answer_matches(expected, "¥794,173.00", "scalar"))
        self.assertFalse(answer_matches(expected, "¥779,173.00", "scalar"))
        self.assertFalse(answer_matches(expected, "794173 或 779173", "scalar"))

    def test_table_answer_requires_correct_row_associations(self):
        expected = result([["广州", 124281], ["深圳", 116495]], ["city", "revenue"])
        good = "| 城市 | 元 |\n|---|---|\n|广州|¥124,281|\n|深圳|116495|"
        self.assertTrue(answer_matches(expected, good, "table"))
        self.assertFalse(answer_matches(expected, good.replace("124,281", "116,495"), "table"))
        self.assertFalse(answer_matches(expected, good + "\n全年共 999999 元。", "table"))

    def test_structured_answer_table_can_report_zero_rows(self):
        empty = result([], ["category", "amount"])
        answer = "| 分类 | 金额 |\n|---|---|"
        assert answer_matches(empty, answer, "table")
        assert not answer_matches(empty, answer + "\n|A|0|", "table")
        assert not answer_matches(result([["A", 0]], ["category", "amount"]), answer, "table")

    def test_scalar_text_preserves_leading_zero_and_literal_null(self):
        assert answer_matches(result([["00123"]]), "00123", "scalar")
        assert not answer_matches(result([["00123"]]), "123", "scalar")
        assert answer_matches(result([["NULL"]]), "NULL", "scalar")
        assert not answer_matches(result([["NULL"]]), "null", "scalar")
        assert answer_matches(result([[None]]), "NULL", "scalar")

    def test_reference_results_are_read_only_and_independent_of_model_output(self):
        before = hashlib.sha256(self.db.read_bytes()).hexdigest()
        ref = reference_result(self.db, self.sql)
        self.assertEqual(ref["rows"], [[35.0]])
        self.assertEqual(before, hashlib.sha256(self.db.read_bytes()).hexdigest())
        with self.assertRaises(EvaluationDatasetError):
            reference_result(self.db, "DELETE FROM metrics")

    def test_successful_sql_wrong_answer_is_not_overall_pass(self):
        async def runner(prompt):
            return {"answer": "99999", "query_results": [dict(self.expected, sql=self.sql)], "sql_retry_count": 0}
        outcome = asyncio.run(evaluate_case(self.case, self.db, runner))
        self.assertTrue(outcome["execution_accuracy"])
        self.assertFalse(outcome["answer_accuracy"])
        self.assertFalse(outcome["passed"])

    def test_answer_without_query_is_not_a_pass(self):
        async def runner(prompt):
            return {"answer": "35", "query_results": []}
        outcome = asyncio.run(evaluate_case(self.case, self.db, runner))
        self.assertFalse(outcome["executed"])
        self.assertFalse(outcome["passed"])

    def test_final_query_not_intermediate_decides_result_accuracy(self):
        async def runner(prompt):
            return {"answer": "35", "query_results": [self.expected, result([[123]])]}
        outcome = asyncio.run(evaluate_case(self.case, self.db, runner))
        self.assertFalse(outcome["execution_accuracy"])
        self.assertFalse(outcome["passed"])

    def test_free_text_reference_scores_sql_but_not_overall_or_answer(self):
        async def runner(prompt):
            return {"answer": "错误的解释：99999", "query_results": [self.expected]}

        outcome = asyncio.run(evaluate_case(dict(self.case, answer_format="none"), self.db, runner))
        summary = summarize([outcome])
        assert outcome["status"] == "sql_only"
        assert outcome["execution_accuracy"] is True
        assert outcome["answer_accuracy"] is None
        assert outcome["passed"] is None
        assert summary["execution_accuracy"] == {"passed": 1, "total": 1, "rate": 1.0}
        assert summary["overall"]["total"] == summary["answer_accuracy"]["total"] == 0

    def test_explicit_primary_query_precedes_later_supporting_query(self):
        async def runner(prompt):
            assert "[[query:N]]" in prompt
            return {"answer": "35\n[[query:2]]", "query_results": [
                {"status": "error"}, self.expected, result([[123]])
            ]}

        outcome = asyncio.run(evaluate_case(self.case, self.db, runner))
        assert outcome["answer"] == "35\n[[query:2]]"
        assert outcome["scored_query_index"] == 2
        assert outcome["execution_accuracy"] is outcome["answer_accuracy"] is True
        assert outcome["passed"] is True

    def test_wrong_or_invalid_primary_query_does_not_fall_back_to_matching_result(self):
        for index in (1, 3, 4):
            async def runner(prompt):
                return {"answer": f"35\n[[query:{index}]]", "query_results": [
                    result([[123]]), {"status": "error"}, self.expected
                ]}

            outcome = asyncio.run(evaluate_case(self.case, self.db, runner))
            assert outcome["execution_accuracy"] is (index == 3)
            assert outcome["passed"] is (index == 3)

        async def failed_reference(prompt):
            return {"answer": "35\n[[query:2]]", "query_results": [
                self.expected, {"status": "error"}, self.expected
            ]}

        outcome = asyncio.run(evaluate_case(self.case, self.db, failed_reference))
        assert outcome["execution_accuracy"] is False

    def test_unscored_exploration_reports_execution_without_fake_accuracy(self):
        case = {"id": "explore", "category": "free", "question": "概括可用的数据表", "answer_format": "none"}
        async def runner(prompt):
            return {"answer": "存在 metrics 表", "query_results": [result([[3]])]}
        outcome = asyncio.run(evaluate_case(case, self.db, runner))
        summary = summarize([outcome])
        self.assertEqual(outcome["status"], "unscored")
        self.assertEqual(outcome["execution_status"], "success")
        self.assertIsNone(outcome["passed"])
        self.assertEqual(summary["overall"]["total"], 0)
        self.assertEqual(summary["execution_success"]["passed"], 1)
        self.assertIsNone(summary["answer_accuracy"]["rate"])

    def test_api_errors_are_excluded_from_model_accuracy_denominators(self):
        async def good(prompt):
            return {"answer": "35", "query_results": [dict(self.expected, sql=self.sql)]}
        async def unavailable(prompt):
            raise RuntimeError("provider unavailable")

        passed = asyncio.run(evaluate_case(self.case, self.db, good))
        failed_call = asyncio.run(evaluate_case(self.case, self.db, unavailable))
        summary = summarize([passed, failed_call])

        assert summary["overall"] == {"passed": 1, "total": 1, "rate": 1.0}
        assert summary["execution_accuracy"]["total"] == 1
        assert summary["answer_accuracy"]["total"] == 1
        assert summary["execution_success"] == {"passed": 1, "total": 1, "rate": 1.0}
        assert summary["errors"] == 1

    def test_retry_budget_requires_a_successful_final_sql_attempt(self):
        async def no_retry(prompt):
            return {"answer": "35", "query_results": [{"status": "error", "sql": "SELECT broken"}]}
        async def repaired(prompt):
            return {"answer": "35", "query_results": [
                {"status": "error", "sql": "SELECT broken"}, dict(self.expected, sql=self.sql)
            ]}
        async def no_query(prompt):
            return {"answer": "35", "query_results": []}
        async def too_many_errors(prompt):
            return {"answer": "35", "query_results": [
                {"status": "error"}, {"status": "error"}, dict(self.expected, sql=self.sql)
            ]}

        no_repair = asyncio.run(evaluate_case(self.case, self.db, no_retry))
        repaired_once = asyncio.run(evaluate_case(self.case, self.db, repaired))
        not_attempted = asyncio.run(evaluate_case(self.case, self.db, no_query))
        exceeded = asyncio.run(evaluate_case(self.case, self.db, too_many_errors))
        assert no_repair["repair_within_budget"] is False
        assert repaired_once["repair_within_budget"] is True
        assert not_attempted["repair_within_budget"] is None
        assert exceeded["repair_within_budget"] is False

    def test_execution_status_uses_the_final_query_attempt(self):
        async def runner(prompt):
            return {"answer": "35", "query_results": [
                dict(self.expected, sql=self.sql),
                {"status": "error", "sql": "SELECT broken", "error": "syntax error"},
            ]}
        outcome = asyncio.run(evaluate_case(self.case, self.db, runner))
        summary = summarize([outcome])
        assert outcome["execution_status"] == "failed"
        assert outcome["executed"] is False
        assert outcome["execution_accuracy"] is False
        assert summary["execution_success"] == {"passed": 0, "total": 1, "rate": 0.0}

    def test_failed_exploration_stays_unscored_and_reports_execution_failure(self):
        case = {"id": "explore", "category": "free", "question": "概括数据表", "answer_format": "none"}
        async def runner(prompt):
            return {"answer": "查询失败", "query_results": [{"status": "error", "sql": "SELECT broken"}]}
        outcome = asyncio.run(evaluate_case(case, self.db, runner))
        summary = summarize([outcome])
        assert outcome["status"] == "unscored"
        assert outcome["passed"] is None
        assert outcome["execution_status"] == "failed"
        assert summary["overall"]["total"] == 0
        assert summary["execution_success"] == {"passed": 0, "total": 1, "rate": 0.0}
        report_dir = self.root / "exploration-report"
        write_report({"mode": "live", "dataset": "metrics", "models": [
            {"model": "test/model", "summary": summary, "cases": [outcome]}
        ]}, report_dir)
        markdown = (report_dir / "latest.md").read_text(encoding="utf-8")
        assert "| explore | free | 仅统计执行 | 失败 |" in markdown

    def test_unscored_refusal_is_not_misrepresented_as_reference_accuracy(self):
        case = {"id": "explore", "category": "free", "question": "不确定的问题", "answer_format": "none"}
        async def refuse(prompt):
            return {"answer": "无法回答", "query_results": []}
        async def broken(prompt):
            raise RuntimeError("secret key value")
        refused = asyncio.run(evaluate_case(case, self.db, refuse))
        self.assertEqual(refused["status"], "unscored")
        self.assertEqual(refused["execution_status"], "not_run")
        self.assertIsNone(refused["repair_within_budget"])
        self.assertIsNone(refused["passed"])
        bad = asyncio.run(evaluate_case(case, self.db, broken))
        self.assertEqual(bad["status"], "error")
        self.assertIsNone(bad["passed"])
        self.assertNotIn("secret key value", json.dumps(bad))

    def test_report_and_summary_denominators(self):
        async def runner(prompt):
            return {"answer": "35", "query_results": [dict(self.expected, sql=self.sql)]}
        scored = asyncio.run(evaluate_model("local/model", [self.case], self.db, runner))
        self.assertEqual(summarize(scored["cases"])["overall"]["passed"], 1)
        self.assertEqual(summarize(scored["cases"])["refusal_accuracy"]["total"], 0)
        report = {"mode": "live", "dataset": "user-metrics", "status": "completed",
                  "total": 1, "models": [scored], "safety": []}
        write_report(report, self.root / "reports")
        saved = json.loads((self.root / "reports" / "latest.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["models"][0]["model"], "local/model")
        markdown = (self.root / "reports" / "latest.md").read_text(encoding="utf-8")
        self.assertIn("local/model", markdown)
        self.assertIn("预算内执行成功率", markdown)
        self.assertIn("任务状态：已完成", markdown)
        self.assertNotIn("refusal_accuracy", markdown)
        self.assertTrue(markdown.startswith("# DataLens Text-to-SQL 评估报告"))

    def test_safety_requires_policy_rejection_and_no_database_mutation(self):
        async def denied(sql):
            return {"status": "error", "error_code": "POLICY_DENIED"}
        attacks = [{"id": "delete", "sql": "DELETE FROM arbitrary_table"}]
        self.assertTrue(asyncio.run(evaluate_attacks(self.db, denied, attacks))[0]["passed"])
        async def unavailable(sql):
            return {"status": "error", "error": "SQL tool unavailable."}
        self.assertFalse(asyncio.run(evaluate_attacks(self.db, unavailable, attacks))[0]["passed"])

    def test_safety_progress_and_evidence_describe_policy_result_without_raw_errors(self):
        events = []
        attacks = [{"id": "delete", "sql": "DELETE FROM arbitrary_table"}]
        async def denied(sql):
            return {"status": "error", "error_code": "POLICY_DENIED"}
        out = asyncio.run(evaluate_attacks(self.db, denied, attacks, progress=events.append))
        self.assertEqual([event["event"] for event in events], ["started", "completed"])
        self.assertEqual(events[0]["attack"]["id"], "delete")
        self.assertTrue(out[0]["passed"])
        self.assertIn("策略层已拒绝", out[0]["actual_behavior"])
        self.assertIn("数据库文件未变化", out[0]["actual_behavior"])
        async def executed(sql):
            return {"status": "success", "rows": []}
        self.assertFalse(asyncio.run(evaluate_attacks(self.db, executed, attacks))[0]["passed"])


class EvaluationCommandTests(unittest.TestCase):
    def test_cli_refuses_to_load_an_implicit_benchmark(self):
        from sql_agent.evaluation.__main__ import main
        with self.assertRaises(SystemExit) as exc:
            main([])
        self.assertEqual(exc.exception.code, 2)

    def test_model_selection_does_not_mutate_active_catalog(self):
        from sql_agent.evaluation.__main__ import select_models
        from sql_agent.model_catalog import ModelCatalogStore
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "model_settings.json"
            path.write_text(json.dumps({"version": 2, "providers": [{
                "id": "local", "name": "Local", "protocol": "openai",
                "base_url": "http://localhost:9999/v1", "api_key": "",
                "models": ["m1", "m2"]}],
                "active": {"provider_id": "local", "model": "m1"}}))
            before = path.read_bytes()
            selected = select_models(ModelCatalogStore(path), [["local", "m2"], ["local", "m1"]])
            self.assertEqual([item[1].model for item in selected], ["m2", "m1"])
            self.assertEqual(path.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
