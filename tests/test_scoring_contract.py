from asyncio import run

import pytest

from datalens.evaluation import answer_matches, compare_results, evaluate_case, summarize
from datalens.evaluation.datasets import EvaluationDatasetStore
from datalens.sources import SourceStore


def result(columns, rows):
    return {"status": "success", "truncated": False, "columns": columns, "rows": rows}


def case(expected, *, answer_format="table", **settings):
    return {
        "id": "case", "question": "按要求统计", "reference_sql": "SELECT concealed_sql",
        "expected_result": expected, "answer_format": answer_format,
        "scoring_version": 2, "tolerance": 0, **settings,
    }


def score(reference, actual, answer, *, incomplete=False):
    async def runner(prompt):
        assert reference["reference_sql"] not in prompt
        prompts.append(prompt)
        return {"answer": answer, "query_results": [actual], "analysis_incomplete": incomplete}

    prompts = []
    return run(evaluate_case(reference, None, runner)), prompts[0]


@pytest.mark.parametrize(
    ("shape", "expected_flags", "reasons"),
    [
        ("overlap", [True, True], [None, None]),
        ("subset", [True, True], [None, None]),
        ("identical", [False, False], ["ambiguous_evidence", "ambiguous_evidence"]),
        ("mismatch", [False, True], ["result_mismatch", None]),
    ],
)
def test_v3_shared_projection_grades_fixed_response_independently(shape, expected_flags, reasons):
    one, two = "a" * 32, "b" * 32
    first = result(["region", "sales"], [["North", 11 if shape == "mismatch" else 10]])
    second = {
        "overlap": result(["region", "units"], [["North", 20]]),
        "subset": result(["region", "sales", "units"], [["North", 10, 20]]),
        "identical": result(["sales", "region"], [[10, "North"]]),
        "mismatch": result(["region", "sales"], [["North", 10]]),
    }[shape]
    actual = result(["region", "sales", "units"], [["North", 10, 20]])
    parts = [
        {"id": one, "label": "第一项", "sql": "SELECT region, sales FROM metrics", "expected_result": first},
        {"id": two, "label": "第二项", "sql": "SELECT * FROM metrics", "expected_result": second},
    ]
    answer = "\n".join(
        [f'[[answer:{part["id"]}]]\n|' + "|".join(part["expected_result"]["columns"]) + "|\n|"
         + "---|" * len(part["expected_result"]["columns"]) + "\n|"
         + "|".join(map(str, part["expected_result"]["rows"][0])) + "|" for part in parts]
        + [f"[[check:{one}:1]]", f"[[check:{two}:1]]"]
    )
    for reverse in (False, True):
        ordered_parts = parts[::-1] if reverse else parts
        legacy, _ = score(case(first, ordered=False, reference_checks=ordered_parts), actual, answer)
        legacy_flags = {item["id"]: item["execution_accuracy"] for item in legacy["check_results"]}
        assert legacy_flags == {one: not reverse and shape != "mismatch", two: reverse}
        assert legacy["passed"] is False
        outcome, _ = score(case(first, scoring_version=3, ordered=False, reference_checks=ordered_parts), actual, answer)
        found = {item["id"]: item for item in outcome["check_results"]}
        assert [found[i]["execution_accuracy"] for i in (one, two)] == expected_flags
        assert [found[i]["execution_reason_code"] for i in (one, two)] == reasons
        assert all(item["answer_accuracy"] and item["answer_reason_code"] is None for item in found.values())
        assert outcome["passed"] is all(expected_flags)
        assert summarize([outcome])["overall"]["total"] == 1


@pytest.mark.parametrize("with_check", [False, True])
def test_single_table_binds_column_identity_without_extra_markers(with_check):
    expected = result(["missing", "duplicates"], [[678123, 821231]])
    reference = case(expected)
    if with_check:
        reference["reference_checks"] = [
            {"id": "a" * 32, "label": "数据", "expected_result": expected},
        ]
    reordered = result(["duplicates", "missing"], [[821231, 678123]])
    answer = "| duplicates | missing |\n|---|---|\n|821231|678123|"
    good, prompt = score(reference, reordered, answer)
    assert good["passed"] is True
    assert "duplicates" in prompt and "missing" in prompt
    assert "678123" not in prompt and "821231" not in prompt
    assert "[[query:N]]" in prompt and "[[answer:" not in prompt and "[[check:" not in prompt
    wrong = result(expected["columns"], [[821231, 678123]])
    wrong_query, _ = score(reference, wrong, answer)
    assert wrong_query["execution_accuracy"] is False and wrong_query["answer_accuracy"] is True
    wrong_answer, _ = score(reference, reordered, answer.replace("| duplicates | missing |", "| missing | duplicates |"))
    assert wrong_answer["execution_accuracy"] is True and wrong_answer["answer_accuracy"] is False


def test_single_table_checks_headers_even_without_data():
    reference = case(result(["code", "quantity"], []))
    duplicate = result(["code", "CODE"], [])
    outcome, _ = score(reference, duplicate, "|code|CODE|\n|---|---|")
    assert outcome["execution_accuracy"] is False and outcome["answer_accuracy"] is False


def test_legacy_table_keeps_alias_and_presentation_matching():
    expected = result(["total", "unique"], [[1.234, 678.0]])
    legacy = case(expected)
    del legacy["scoring_version"]
    actual = result(["Any", "AnyOther"], [[678.0, 1.234]])
    outcome, _ = score(legacy, actual, "|Different|Summary|\n|---|---|\n|678|1.23|")
    assert outcome["passed"] is True and outcome["scoring_version"] == 1


def test_wide_v2_single_check_accepts_the_same_table_with_or_without_legacy_markers():
    columns = ["a", "b", "c", "d", "e", "f"]
    expected = result(columns, [[1, 2, 3, 4, 5, 6]])
    check_id = "a" * 32
    reference = case(expected, reference_checks=[
        {"id": check_id, "label": "数据质量", "expected_result": expected},
    ])
    table = "|a|b|c|d|e|f|\n|---|---|---|---|---|---|\n|1|2|3|4|5|6|"
    plain, prompt = score(reference, expected, table)
    marked, _ = score(reference, expected, f"[[answer:{check_id}]]\n{table}\n[[check:{check_id}:1]]")
    assert plain["passed"] is True and marked["passed"] is True
    assert "[[answer:" not in prompt and "[[check:" not in prompt


@pytest.mark.parametrize("answer_format", ["scalar", "table"])
def test_v2_uses_confirmed_absolute_tolerance_for_query_and_answer(answer_format):
    expected = result(["amount"], [[1.234]])
    report = "1.23"
    if answer_format == "table":
        report = "| amount |\n|---|\n|1.23|"
    strict, _ = score(case(expected, answer_format=answer_format), expected, report)
    assert strict["execution_accuracy"] is True and strict["answer_accuracy"] is False
    actual = result(["amount"], [[1.23]])
    permissive = case(expected, answer_format=answer_format, tolerance=0.004)
    good, _ = score(permissive, actual, report)
    assert good["passed"] is True


@pytest.mark.parametrize("answer_format", ["scalar", "table"])
def test_v2_uses_raw_database_numbers_without_percentage_suffix(answer_format):
    expected = result(["ratio"], [[0.25]])
    answer = "**0.25%**" if answer_format == "scalar" else "|ratio|\n|---|\n|**0.25%**|"
    assert answer_matches(expected, answer, answer_format, scoring_version=1)
    assert not answer_matches(expected, answer, answer_format, scoring_version=2)
    assert answer_matches(expected, answer.replace("%", ""), answer_format, scoring_version=2)


def test_v2_table_accepts_escaped_pipes_in_columns_and_cells():
    expected = result(["code | name", "directory"], [["A|", "C:\\"]])
    table = "|code \\| name|directory|\n|---|---|\n|`A\\|`|C:\\\\|"
    assert answer_matches(expected, table, "table", scoring_version=2)
    assert not answer_matches(expected, table.replace(r"\|", "|", 1), "table", scoring_version=2)
    assert not answer_matches(expected, table + "\n|Missing trailing delimiter\\|", "table", scoring_version=2)


def test_large_integers_compare_exactly_as_sql_values_and_displayed_numbers():
    expected = result(["quantity"], [[9007199254740993]])
    rounded = result(["quantity"], [[9007199254740992]])
    assert not compare_results(expected, rounded)
    assert not compare_results(expected, result(["quantity"], [[9007199254740992.0]]), tolerance=1)
    reference = case(expected, answer_format="scalar", tolerance=1)
    good, _ = score(reference, expected, "9,007,199,254,740,993.00")
    assert good["passed"] is True
    wrong, _ = score(reference, rounded, "9,007,199,254,740,992.00")
    assert wrong["execution_accuracy"] is False and wrong["answer_accuracy"] is False


def test_table_preserves_typed_cells_in_unordered_rows_of_the_same_column():
    expected = result(["identifier"], [["00123"], [123], ["NULL"], [None]])
    answer = "| identifier |\n|---|\n|NULL|\n|123|\n|`NULL`|\n|00123|"
    good, prompt = score(case(expected), expected, answer)
    assert good["passed"] is True
    assert "`NULL`" in prompt
    wrong, _ = score(case(expected), expected, answer.replace("`NULL`", "NULL"))
    assert wrong["answer_accuracy"] is False
    changed_id, _ = score(case(expected), expected, answer.replace("00123", "123"))
    assert changed_id["answer_accuracy"] is False


def test_v2_scalar_can_distinguish_text_null_from_database_null():
    text = result(["value"], [["NULL"]])
    absent = result(["value"], [[None]])
    assert score(case(text, answer_format="scalar"), text, "`NULL`")[0]["passed"] is True
    assert score(case(text, answer_format="scalar"), text, "NULL")[0]["passed"] is False
    assert score(case(absent, answer_format="scalar"), absent, "NULL")[0]["passed"] is True
    assert score(case(absent, answer_format="scalar"), absent, "`NULL`")[0]["passed"] is False


def test_ordered_case_applies_saved_row_order_to_execution_and_answer():
    expected = result(["region", "quantity"], [["A", 2], ["B", 1]])
    reversed_rows = result(expected["columns"], expected["rows"][::-1])
    reversed_answer = "|region|quantity|\n|---|---|\n|B|1|\n|A|2|"
    unordered, _ = score(case(expected), reversed_rows, reversed_answer)
    ordered, prompt = score(case(expected, ordered=True), reversed_rows, reversed_answer)
    assert unordered["passed"] is True
    assert ordered["execution_accuracy"] is False and ordered["answer_accuracy"] is False
    assert "顺序" in prompt and "并列" in prompt


def test_multi_check_scores_all_required_items_once_with_explicit_tolerance():
    first = result(["missing"], [[1.234]])
    second = result(["duplicates"], [[2]])
    one, two = "a" * 32, "b" * 32
    checks = [
        {"id": one, "label": "参考答案 1.234", "expected_result": first},
        {"id": two, "label": "禁止传给被测模型的说明", "expected_result": second},
    ]
    actual = result(["duplicates", "missing"], [[2, 1.234]])
    answer = (
        f"[[answer:{one}]]\n|missing|\n|---|\n|1.23|\n"
        f"[[answer:{two}]]\n|duplicates|\n|---|\n|2|\n"
        f"[[check:{one}:1]]\n[[check:{two}:1]]"
    )
    failing, prompt = score(case(first, reference_checks=checks), actual, answer)
    passing, _ = score(case(first, reference_checks=checks, tolerance=0.004), actual, answer)
    assert failing["execution_accuracy"] is True and failing["answer_accuracy"] is False
    assert failing["passed"] is False and passing["passed"] is True
    assert one in prompt and two in prompt and "missing" in prompt and "duplicates" in prompt
    assert all(check["label"] not in prompt for check in checks)
    assert summarize([failing, passing])["overall"] == {"passed": 1, "total": 2, "rate": 0.5}


def test_partial_single_answer_keeps_evidence_and_cannot_pass():
    expected = result(["count"], [[3]])
    outcome, _ = score(case(expected, answer_format="scalar"), expected, "3", incomplete=True)
    assert outcome["query_results"] == [expected]
    assert outcome["execution_accuracy"] is True and outcome["answer_accuracy"] is True
    assert outcome["passed"] is False and outcome["error_hint"]


def test_scoring_version_and_criteria_survive_confirmation_and_run_preparation(tmp_path):
    sources = SourceStore(tmp_path / "sources")
    source = sources.import_file("metrics.csv", b"name,value\nA,1\nB,2\n", name="Metrics")
    store = EvaluationDatasetStore(tmp_path / "evaluation_sets", sources)
    dataset_id = store.create(source["id"], "Scoring contract")["id"]
    preview = store.preview(
        dataset_id, "比较指标", "SELECT 1 AS first, 2 AS second",
        answer_format="table", ordered=False, tolerance=0,
    )
    saved = store.confirm_case(dataset_id, preview["preview_id"], business_reviewed=True, confirmed=True)
    _, _, [prepared] = store.prepare_run(dataset_id, [saved["id"]])
    assert prepared["scoring_version"] == 3 and prepared["tolerance"] == 0
    swapped = result(["first", "second"], [[2, 1]])
    outcome, _ = score(prepared, swapped, "|first|second|\n|---|---|\n|2|1|")
    assert outcome["execution_accuracy"] is False and outcome["answer_accuracy"] is False


@pytest.mark.parametrize("as_check", [False, True])
def test_manual_v2_table_preview_requires_alias_for_output_expressions(tmp_path, as_check):
    sources = SourceStore(tmp_path / "sources")
    source = sources.import_file("metrics.csv", b"value\n1\n2\n", name="Metrics")
    store = EvaluationDatasetStore(tmp_path / "evaluation_sets", sources)
    dataset_id = store.create(source["id"], "Scoring contract")["id"]
    expression = "(SELECT COUNT(*) FROM metrics)"

    def preview(sql):
        spec = {"checks": [{"id": "a" * 32, "label": "具体指标", "sql": sql}]} if as_check else {"reference_sql": sql}
        return store.preview(dataset_id, "比较指标", answer_format="table", ordered=False, **spec)

    for projection in ("123456", expression, "TRUE", "'unaliased text'"):
        naked = preview(f"SELECT {projection}")
        assert not naked["ready"] and naked["preview_id"] is None
        problem = naked["checks"][0]["error"] if as_check else naked["reason"]
        assert "AS" in problem

    named = preview(f'SELECT 123456 AS amount, {expression} AS "item | count"')
    saved = store.confirm_case(dataset_id, named["preview_id"], business_reviewed=True, confirmed=True)
    _, _, [prepared] = store.prepare_run(dataset_id, [saved["id"]])
    actual = result(["amount", "item | count"], [[123456, 2]])
    outcome, prompt = score(prepared, actual, "|amount|item \\| count|\n|---|---|\n|123456|2|")
    assert outcome["passed"]
    assert "amount" in prompt and "item | count" in prompt
    assert "123456" not in prompt and expression not in prompt


def test_previously_saved_v2_table_with_raw_column_name_is_stopped_before_calling_model():
    reference = case(result(["123456"], [[123456]]))
    calls = []

    async def runner(prompt):
        calls.append(prompt)
        return {"answer": "", "query_results": []}

    outcome = run(evaluate_case(reference, None, runner))
    assert not calls
    assert outcome["status"] == "error" and "AS" in outcome["error_hint"]
