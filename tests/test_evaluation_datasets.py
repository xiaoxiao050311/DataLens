import sqlite3

import pytest

from sql_agent.evaluation.datasets import (
    DatasetStale,
    EvaluationDatasetError,
    EvaluationDatasetStore,
    execute_reference_sql,
)
from sql_agent.sources import SourceStore


def make_store(tmp_path):
    sources = SourceStore(tmp_path / "sources")
    source = sources.import_file(
        "metrics.csv",
        b"category,amount\nA,10\nB,20\nA,5\n",
        name="Metrics",
    )
    return sources, source, EvaluationDatasetStore(tmp_path / "evaluation_sets", sources)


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
    case = store.add_unscored_case(dataset["id"], "描述数据表之间的关系")
    assert case["reference_sql"] is None
    assert case["expected_result"] is None
    assert case["answer_format"] == "none"

    updated = store.update_case(dataset["id"], case["id"], {"question": "概括可用的数据表"})
    assert updated["question"] == "概括可用的数据表"
    assert store.delete_case(dataset["id"], case["id"]) is True
    assert store.get(dataset["id"])["cases"] == []


def test_reference_sql_uses_read_only_policy_and_bounded_results(tmp_path):
    _, source, store = make_store(tmp_path)
    dataset = store.create(source["id"], "安全检查")
    with pytest.raises(EvaluationDatasetError, match="只读"):
        store.preview(dataset["id"], "删除数据", "DELETE FROM metrics")
    with pytest.raises(EvaluationDatasetError, match="不允许"):
        store.preview(dataset["id"], "加载扩展", "SELECT load_extension('x')")

    db_path, _ = store.sources.resolve(source["id"])
    with pytest.raises(EvaluationDatasetError, match="5 列"):
        execute_reference_sql(db_path, "SELECT 1,2,3,4,5,6")


def test_source_change_invalidates_confirmed_reference_results(tmp_path):
    sources, source, store = make_store(tmp_path)
    dataset = store.create(source["id"], "数据版本检查")
    db_path, _ = sources.resolve(source["id"])
    with sqlite3.connect(db_path) as db:
        db.execute("UPDATE metrics SET amount=amount+1 WHERE category='A'")

    assert store.get(dataset["id"])["stale"] is True
    with pytest.raises(DatasetStale, match="已变化"):
        store.preview(dataset["id"], "按类别统计金额", "SELECT category, SUM(amount) FROM metrics GROUP BY category")




def test_scalar_reference_requires_one_cell(self, tmp_path):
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

def test_archived_source_cannot_be_used_for_new_reference_results(tmp_path):
    sources, source, store = make_store(tmp_path)
    dataset = store.create(source["id"], "归档检查")
    sources.update(source["id"], archived=True)
    with pytest.raises(EvaluationDatasetError, match="已归档"):
        store.preview(dataset["id"], "统计行数", "SELECT COUNT(*) FROM metrics")
