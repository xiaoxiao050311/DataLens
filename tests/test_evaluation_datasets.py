import sqlite3

import pytest

from datalens.evaluation import datasets
from datalens.evaluation.datasets import (
    DatasetStale,
    EvaluationDatasetError,
    EvaluationDatasetStore,
    execute_reference_sql,
)
from datalens.sources import SourceStore


def make_store(tmp_path):
    sources = SourceStore(tmp_path / "sources")
    source = sources.import_file(
        "metrics.csv",
        b"category,amount\nA,10\nB,20\nA,5\n",
        name="Metrics",
    )
    return sources, source, EvaluationDatasetStore(tmp_path / "evaluation_sets", sources)


def _seed_legacy_case(store, dataset_id, question):
    # Simulate a pre-upgrade file; no public method may create a new exploration case.
    from uuid import uuid4
    dataset = store._read(dataset_id)
    case = {"id": uuid4().hex, "question": question, "category": "自由探索",
            "reference_sql": None, "expected_result": None, "answer_format": "none",
            "confirmed_at": None, "needs_confirmation": False}
    dataset["cases"].append(case)
    store._write(dataset)
    return case


def test_reference_sql_preview_requires_explicit_confirmation_and_persists_result(tmp_path):
    _, source, store = make_store(tmp_path)
    dataset = store.create(source["id"], "指标分析", "用户维护的测试题")
    preview = store.preview(
        dataset["id"],
        "按类别统计金额总和",
        "SELECT category, SUM(amount) AS total FROM metrics GROUP BY category ORDER BY category",
    )

    assert preview["requires_confirmation"] is True
    assert preview["expected_result"] == {
        "status": "success",
        "columns": ["category", "total"],
        "rows": [["A", 15], ["B", 20]],
        "truncated": False,
    }
    with pytest.raises(EvaluationDatasetError, match="明确确认"):
        store.confirm_case(dataset["id"], preview["preview_id"], confirmed=False)

    case = store.confirm_case(
        dataset["id"], preview["preview_id"], confirmed=True,
        category="聚合", answer_format="table",
    )
    restored = store.get(dataset["id"])
    assert restored["cases"][0]["id"] == case["id"]
    assert restored["cases"][0]["reference_sql"].startswith("SELECT category")
    assert restored["cases"][0]["expected_result"]["rows"] == [["A", 15], ["B", 20]]
    assert restored["cases"][0]["confirmed_at"]


def test_unscored_cases_are_allowed_without_fabricated_accuracy(tmp_path):
    _, source, store = make_store(tmp_path)
    dataset = store.create(source["id"], "自由探索")
    case = _seed_legacy_case(store, dataset["id"], "描述数据表之间的关系")
    assert case["reference_sql"] is None
    assert case["expected_result"] is None
    assert case["answer_format"] == "none"

    updated = store.update_case(dataset["id"], case["id"], {"question": "概括可用的数据表"})
    assert updated["question"] == "概括可用的数据表"
    assert store.delete_case(dataset["id"], case["id"]) is True
    assert store.get(dataset["id"])["cases"] == []


def test_dataset_catalog_reports_confirmed_and_exploration_counts(tmp_path):
    _, source, store = make_store(tmp_path)
    dataset = store.create(source["id"], "混合基准")
    _seed_legacy_case(store, dataset["id"], "概括数据结构")
    preview = store.preview(dataset["id"], "总金额", "SELECT SUM(amount) FROM metrics")
    store.confirm_case(dataset["id"], preview["preview_id"], confirmed=True, answer_format="scalar")

    summary = store.list()[0]
    detail = store.get(dataset["id"])
    assert summary["case_count"] == 2
    assert summary["confirmed_count"] == 1
    assert summary["exploration_count"] == 1
    assert summary["needs_confirmation_count"] == 0
    assert detail["confirmed_count"] == 1
    assert detail["exploration_count"] == 1


def test_reference_sql_uses_read_only_policy_and_bounded_results(tmp_path):
    _, source, store = make_store(tmp_path)
    dataset = store.create(source["id"], "安全检查")
    with pytest.raises(EvaluationDatasetError, match="只读"):
        store.preview(dataset["id"], "删除数据", "DELETE FROM metrics")
    with pytest.raises(EvaluationDatasetError, match="不允许"):
        store.preview(dataset["id"], "加载扩展", "SELECT load_extension('x')")

    six_column_sql = "SELECT 1 AS a,2 AS b,3 AS c,4 AS d,5 AS e,6 AS f"
    preview = store.preview(dataset["id"], "查看六列结果", six_column_sql)
    assert len(preview["expected_result"]["columns"]) == 6
    with pytest.raises(EvaluationDatasetError, match="评分基准必须包含 1–5 列"):
        store.confirm_case(dataset["id"], preview["preview_id"], confirmed=True)

    twenty_one_columns = ", ".join(f"{index} AS c{index}" for index in range(1, 22))
    with pytest.raises(EvaluationDatasetError, match="最多支持 20 列"):
        store.preview(dataset["id"], "查看超宽结果", "SELECT " + twenty_one_columns)


def test_source_change_invalidates_confirmed_reference_results(tmp_path):
    sources, source, store = make_store(tmp_path)
    dataset = store.create(source["id"], "数据版本检查")
    question, sql = "统计行数", "SELECT COUNT(*) FROM metrics"
    preview = store.preview(dataset["id"], question, sql)
    case = _seed_legacy_case(store, dataset["id"], question)
    db_path, _ = sources.resolve(source["id"])
    with sqlite3.connect(db_path) as db:
        db.execute("UPDATE metrics SET amount=amount+1 WHERE category='A'")

    assert store.get(dataset["id"])["stale"] is True
    stale = "已变化.*请先复制测试集，再在副本中重新预览并确认参考 SQL"
    with pytest.raises(DatasetStale, match=stale):
        store.preview(dataset["id"], question, sql)
    with pytest.raises(DatasetStale, match=stale):
        store.confirm_case(dataset["id"], preview["preview_id"], confirmed=True)
    with pytest.raises(DatasetStale, match=stale):
        store.prepare_run(dataset["id"], [case["id"]])


def test_valid_dataset_with_mismatched_preview_requires_only_a_new_preview(tmp_path):
    _, source, store = make_store(tmp_path)
    dataset = store.create(source["id"], "数据版本检查")
    preview = store.preview(dataset["id"], "统计行数", "SELECT COUNT(*) FROM metrics")
    store._previews[preview["preview_id"]]["source_fingerprint"] = "previous-version"

    assert store.get(dataset["id"])["stale"] is False
    with pytest.raises(DatasetStale, match="^本次预览与当前测试集版本不一致，请重新执行预览。$"):
        store.confirm_case(dataset["id"], preview["preview_id"], confirmed=True)


@pytest.mark.parametrize("source_changed", [False, True])
def test_confirm_checks_dataset_version_before_expired_preview(tmp_path, monkeypatch, source_changed):
    sources, source, store = make_store(tmp_path)
    dataset = store.create(source["id"], "确认预览")
    preview = store.preview(dataset["id"], "统计行数", "SELECT COUNT(*) FROM metrics")
    if source_changed:
        db_path, _ = sources.resolve(source["id"])
        with sqlite3.connect(db_path) as db:
            db.execute("UPDATE metrics SET amount=amount+1")
    after_ttl = datasets.time.time() + 15 * 60 + 1
    monkeypatch.setattr(datasets.time, "time", lambda: after_ttl)

    error = DatasetStale if source_changed else EvaluationDatasetError
    message = ("请先复制测试集，再在副本中重新预览并确认参考 SQL" if source_changed
               else "参考结果预览已过期，请重新执行预览。")
    with pytest.raises(error, match=message):
        store.confirm_case(dataset["id"], preview["preview_id"], confirmed=True)
    assert not store.get(dataset["id"])["cases"]


def test_scalar_reference_requires_one_cell(tmp_path):
    _, source, store = make_store(tmp_path)
    dataset = store.create(source["id"], "Scalar validation")
    preview = store.preview(
        dataset["id"], "按类别统计金额",
        "SELECT category, SUM(amount) FROM metrics GROUP BY category ORDER BY category",
    )
    with pytest.raises(EvaluationDatasetError, match="1 行、1 列"):
        store.confirm_case(
            dataset["id"], preview["preview_id"], confirmed=True, answer_format="scalar"
        )

def test_stale_dataset_can_be_duplicated_and_reconfirmed_before_running(tmp_path):
    sources, source, store = make_store(tmp_path)
    original = store.create(source["id"], "Original")
    preview = store.preview(original["id"], "按类别统计", "SELECT category, SUM(amount) FROM metrics GROUP BY category")
    old_case = store.confirm_case(original["id"], preview["preview_id"], confirmed=True, answer_format="table")
    db_path, _ = sources.resolve(source["id"])
    import sqlite3
    with sqlite3.connect(db_path) as db:
        db.execute("UPDATE metrics SET amount=amount+1 WHERE category='A'")

    assert store.get(original["id"])["stale"] is True
    copied = store.duplicate(original["id"])
    assert copied["stale"] is False
    assert copied["needs_confirmation_count"] == 1
    copied_case = copied["cases"][0]
    assert copied_case["question"] == old_case["question"]
    assert copied_case["expected_result"] is None
    with pytest.raises(EvaluationDatasetError, match="尚未重新确认"):
        store.prepare_run(copied["id"], [copied_case["id"]])

    new_preview = store.preview(copied["id"], copied_case["question"], copied_case["reference_sql"])
    confirmed = store.confirm_case(
        copied["id"], new_preview["preview_id"], confirmed=True,
        answer_format="table", case_id=copied_case["id"],
    )
    assert confirmed["expected_result"]["rows"] != old_case["expected_result"]["rows"]
    assert confirmed["needs_confirmation"] is False
    _, _, cases = store.prepare_run(copied["id"], [copied_case["id"]])
    assert cases[0]["expected_result"] == confirmed["expected_result"]
    assert store.get(original["id"])["cases"][0]["expected_result"] == old_case["expected_result"]

def test_archived_source_cannot_be_used_for_new_reference_results(tmp_path):
    sources, source, store = make_store(tmp_path)
    dataset = store.create(source["id"], "归档检查")
    sources.update(source["id"], archived=True)
    with pytest.raises(EvaluationDatasetError, match="已归档"):
        store.preview(dataset["id"], "统计行数", "SELECT COUNT(*) FROM metrics")
