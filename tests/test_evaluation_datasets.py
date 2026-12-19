import sqlite3
import threading

import pytest

from datalens.evaluation import datasets
from datalens.evaluation.datasets import (
    DatasetNotFound,
    DatasetStale,
    EvaluationDatasetError,
    EvaluationDatasetStore,
    PREVIEW_TTL_SECONDS,
    ReferencePreviewExpired,
    execute_reference_sql,
)
from datalens.sources import SourceInUse, SourceStore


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
        dataset["id"], preview["preview_id"], business_reviewed=True, confirmed=True,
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
    store.confirm_case(dataset["id"], preview["preview_id"], business_reviewed=True, confirmed=True, answer_format="scalar")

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
    saved_six = store.confirm_case(dataset["id"], preview["preview_id"], business_reviewed=True, confirmed=True)
    assert saved_six["scoring_version"] == 3
    assert len(saved_six["expected_result"]["columns"]) == 6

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
        store.confirm_case(dataset["id"], preview["preview_id"], business_reviewed=True, confirmed=True)
    with pytest.raises(DatasetStale, match=stale):
        store.prepare_run(dataset["id"], [case["id"]])


def test_valid_dataset_with_mismatched_preview_requires_only_a_new_preview(tmp_path):
    _, source, store = make_store(tmp_path)
    dataset = store.create(source["id"], "数据版本检查")
    preview = store.preview(dataset["id"], "统计行数", "SELECT COUNT(*) FROM metrics")
    store._previews[preview["preview_id"]]["source_fingerprint"] = "previous-version"

    assert store.get(dataset["id"])["stale"] is False
    with pytest.raises(DatasetStale, match="^本次预览与当前测试集版本不一致，请重新执行预览。$"):
        store.confirm_case(dataset["id"], preview["preview_id"], business_reviewed=True, confirmed=True)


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
        store.confirm_case(dataset["id"], preview["preview_id"], business_reviewed=True, confirmed=True)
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
            dataset["id"], preview["preview_id"], business_reviewed=True, confirmed=True, answer_format="scalar"
        )

def test_stale_dataset_can_be_duplicated_and_reconfirmed_before_running(tmp_path):
    sources, source, store = make_store(tmp_path)
    original = store.create(source["id"], "Original")
    preview = store.preview(original["id"], "按类别统计", "SELECT category, SUM(amount) AS total FROM metrics GROUP BY category")
    old_case = store.confirm_case(original["id"], preview["preview_id"], business_reviewed=True, confirmed=True, answer_format="table")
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

    new_preview = store.preview(
        copied["id"], copied_case["question"], copied_case["reference_sql"],
        case_id=copied_case["id"], expected_revision=copied_case["revision"],
    )
    confirmed = store.confirm_case(
        copied["id"], new_preview["preview_id"], business_reviewed=True, confirmed=True,
        answer_format="table", case_id=copied_case["id"], expected_revision=copied_case["revision"],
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


def test_preview_cache_is_bounded_and_evicts_oldest_first(tmp_path):
    _, source, store = make_store(tmp_path)
    dataset = store.create(source["id"], "有界预览缓存")

    previews = [
        store.preview(dataset["id"], "统计行数", "SELECT COUNT(*) AS total FROM metrics")
        for _ in range(datasets.MAX_PREVIEWS + 1)
    ]

    assert len(store._previews) == datasets.MAX_PREVIEWS
    assert previews[0]["preview_id"] not in store._previews
    assert previews[-1]["preview_id"] in store._previews
    with pytest.raises(EvaluationDatasetError, match="参考结果预览已过期"):
        store.confirm_case(dataset["id"], previews[0]["preview_id"], business_reviewed=True, confirmed=True)

    confirmed = store.confirm_case(
        dataset["id"], previews[-1]["preview_id"], business_reviewed=True, confirmed=True
    )
    assert confirmed["question"] == "统计行数"
    assert previews[-1]["preview_id"] not in store._previews


# ---------------------------------------------------------------------------
# Phase 1D-B2: Lock-Free Preview Execution, Concurrency & Cache Governance
# ---------------------------------------------------------------------------


def test_b2_01_dataset_a_sql_block_does_not_block_dataset_b_get(tmp_path, monkeypatch):
    """1D-B2 B2-01: Blocking SQL execution in dataset A preview must not block dataset B GET / list."""
    sources, source, store = make_store(tmp_path)
    ds_a = store.create(source["id"], "测试集 A")
    ds_b = store.create(source["id"], "测试集 B")

    a_entered = threading.Event()
    a_release = threading.Event()
    a_done = threading.Event()
    orig_exec = datasets.execute_reference_sql

    def gated_exec(path, sql, **kwargs):
        if "SELECT 101 AS tag_a" in sql:
            a_entered.set()
            assert a_release.wait(10), "a_release timed out"
        return orig_exec(path, sql, **kwargs)

    monkeypatch.setattr(datasets, "execute_reference_sql", gated_exec)

    holder: dict[str, object] = {}

    def run_a():
        try:
            holder["result"] = store.preview(ds_a["id"], "查询 A", "SELECT 101 AS tag_a FROM metrics LIMIT 1")
        except BaseException as exc:
            holder["error"] = exc
        finally:
            a_done.set()

    thread_a = threading.Thread(target=run_a, name="b2-01-preview-a")
    thread_a.start()
    try:
        assert a_entered.wait(5), "Dataset A preview did not enter SQL execution"
        assert not a_done.is_set()
        assert sources.active_uses(source["id"]) == {"reference_sql": 1}

        # Dataset B GET and store.list() must complete immediately while A is blocked in SQL.
        detail_b = store.get(ds_b["id"])
        listed = store.list()
        assert detail_b["id"] == ds_b["id"]
        assert detail_b["name"] == "测试集 B"
        assert {item["id"] for item in listed} == {ds_a["id"], ds_b["id"]}
        assert not a_done.is_set()
    finally:
        a_release.set()
        thread_a.join(timeout=5)
        assert not thread_a.is_alive()

    assert "error" not in holder, holder.get("error")
    assert holder["result"]["ready"] is True
    assert holder["result"]["preview_id"] in store._previews
    assert sources.active_uses(source["id"]) == {}


def test_b2_02_dataset_a_sql_block_does_not_block_dataset_b_mutations(tmp_path, monkeypatch):
    """1D-B2 B2-02: Blocking SQL execution in dataset A preview must not block dataset B mutations."""
    sources, source, store = make_store(tmp_path)
    ds_a = store.create(source["id"], "测试集 A")
    ds_b = store.create(source["id"], "测试集 B")

    a_entered = threading.Event()
    a_release = threading.Event()
    a_done = threading.Event()
    orig_exec = datasets.execute_reference_sql

    def gated_exec(path, sql, **kwargs):
        if "SELECT 202 AS tag_a" in sql:
            a_entered.set()
            assert a_release.wait(10), "a_release timed out"
        return orig_exec(path, sql, **kwargs)

    monkeypatch.setattr(datasets, "execute_reference_sql", gated_exec)

    holder: dict[str, object] = {}

    def run_a():
        try:
            holder["result"] = store.preview(ds_a["id"], "查询 A", "SELECT 202 AS tag_a FROM metrics LIMIT 1")
        except BaseException as exc:
            holder["error"] = exc
        finally:
            a_done.set()

    thread_a = threading.Thread(target=run_a, name="b2-02-preview-a")
    thread_a.start()
    try:
        assert a_entered.wait(5), "Dataset A preview did not enter SQL execution"
        assert sources.active_uses(source["id"]) == {"reference_sql": 1}

        # All dataset B mutations must succeed while A is blocked in SQL.
        renamed = store.update(ds_b["id"], name="测试集 B 已重命名")
        assert renamed["name"] == "测试集 B 已重命名"

        preview_b = store.preview(ds_b["id"], "统计 B", "SELECT COUNT(*) AS total FROM metrics")
        case_b = store.confirm_case(ds_b["id"], preview_b["preview_id"], business_reviewed=True, confirmed=True, answer_format="table")
        updated_b = store.update_case(
            ds_b["id"], case_b["id"], {"category": "并发更新"}, expected_revision=case_b["revision"]
        )
        assert updated_b["category"] == "并发更新"
        assert store.delete_case(ds_b["id"], case_b["id"], expected_revision=updated_b["revision"]) is True
        assert not a_done.is_set()
    finally:
        a_release.set()
        thread_a.join(timeout=5)
        assert not thread_a.is_alive()

    assert "error" not in holder, holder.get("error")
    assert holder["result"]["ready"] is True
    assert sources.active_uses(source["id"]) == {}


def test_b2_03_two_datasets_execute_preview_sql_in_parallel(tmp_path, monkeypatch):
    """1D-B2 B2-03: Two distinct datasets must enter SQL execution concurrently via Barrier(2)."""
    sources, source, store = make_store(tmp_path)
    ds_a = store.create(source["id"], "并行测试集 A")
    ds_b = store.create(source["id"], "并行测试集 B")

    both_in_sql = threading.Barrier(2, timeout=5)
    concurrent_leases: list[dict] = []
    orig_exec = datasets.execute_reference_sql

    def barrier_exec(path, sql, **kwargs):
        if "AS parallel_tag" in sql:
            both_in_sql.wait()
            concurrent_leases.append(sources.active_uses(source["id"]))
        return orig_exec(path, sql, **kwargs)

    monkeypatch.setattr(datasets, "execute_reference_sql", barrier_exec)

    results: dict[str, dict] = {}
    errors: list[BaseException] = []

    def run_preview(key: str, dataset_id: str, sql: str):
        try:
            results[key] = store.preview(dataset_id, f"并行问题 {key}", sql)
        except BaseException as exc:
            errors.append(exc)

    t_a = threading.Thread(
        target=run_preview, args=("a", ds_a["id"], "SELECT 1 AS parallel_tag FROM metrics LIMIT 1"), name="b2-03-a"
    )
    t_b = threading.Thread(
        target=run_preview, args=("b", ds_b["id"], "SELECT 2 AS parallel_tag FROM metrics LIMIT 1"), name="b2-03-b"
    )
    t_a.start()
    t_b.start()
    try:
        t_a.join(timeout=10)
        t_b.join(timeout=10)
        assert not t_a.is_alive() and not t_b.is_alive()
    finally:
        both_in_sql.abort()

    assert errors == []
    assert len(concurrent_leases) == 2
    assert any(lease.get("reference_sql") == 2 for lease in concurrent_leases), concurrent_leases
    assert results["a"]["ready"] is True and results["b"]["ready"] is True
    assert results["a"]["preview_id"] in store._previews
    assert results["b"]["preview_id"] in store._previews
    assert sources.active_uses(source["id"]) == {}

    # Both previews can be confirmed cleanly.
    c_a = store.confirm_case(ds_a["id"], results["a"]["preview_id"], business_reviewed=True, confirmed=True)
    c_b = store.confirm_case(ds_b["id"], results["b"]["preview_id"], business_reviewed=True, confirmed=True)
    assert c_a["expected_result"]["rows"] == [[1]]
    assert c_b["expected_result"]["rows"] == [[2]]
    assert store._previews == {}


def test_b2_04_deleting_dataset_during_preview_leaves_no_ghost_cache(tmp_path, monkeypatch):
    """1D-B2 B2-04: Deleting a dataset while its preview executes SQL raises DatasetNotFound and writes no ghost cache."""
    sources, source, store = make_store(tmp_path)
    ds_a = store.create(source["id"], "即将删除的测试集")
    draft_id = "d" * 32

    entered = threading.Event()
    release = threading.Event()
    orig_exec = datasets.execute_reference_sql

    def gated_exec(path, sql, **kwargs):
        if "SELECT 404 AS ghost" in sql:
            entered.set()
            assert release.wait(10), "release timed out"
        return orig_exec(path, sql, **kwargs)

    monkeypatch.setattr(datasets, "execute_reference_sql", gated_exec)

    holder: dict[str, object] = {}

    def run_preview():
        try:
            holder["result"] = store.preview(
                ds_a["id"], "删除期间预览", "SELECT 404 AS ghost FROM metrics LIMIT 1", draft_id=draft_id
            )
        except BaseException as exc:
            holder["error"] = exc

    th = threading.Thread(target=run_preview, name="b2-04-delete-during-preview")
    th.start()
    try:
        assert entered.wait(5), "Preview did not enter SQL execution"
        assert sources.active_uses(source["id"]) == {"reference_sql": 1}

        # Delete dataset while SQL is still running.
        assert store.delete(ds_a["id"]) is True
    finally:
        release.set()
        th.join(timeout=5)
        assert not th.is_alive()

    assert isinstance(holder.get("error"), DatasetNotFound), holder
    assert store._previews == {}
    assert store._draft_generations == {}
    assert store._draft_in_flight == {}
    assert sources.active_uses(source["id"]) == {}


@pytest.mark.parametrize("mutation", ["modify", "delete"])
def test_b2_05_case_revision_change_or_delete_during_preview_blocks_stale_commit(
    tmp_path, monkeypatch, mutation
):
    """1D-B2 B2-05: Modifying or deleting the edited case during preview blocks stale commit with DatasetStale."""
    sources, source, store = make_store(tmp_path)
    ds = store.create(source["id"], "题目版本冲突测试集")
    init_prev = store.preview(ds["id"], "初始问题", "SELECT COUNT(*) AS cnt FROM metrics")
    case = store.confirm_case(ds["id"], init_prev["preview_id"], business_reviewed=True, confirmed=True, answer_format="table")
    assert case["revision"] == 1

    entered = threading.Event()
    release = threading.Event()
    orig_exec = datasets.execute_reference_sql

    def gated_exec(path, sql, **kwargs):
        if "SUM(amount)" in sql:
            entered.set()
            assert release.wait(10), "release timed out"
        return orig_exec(path, sql, **kwargs)

    monkeypatch.setattr(datasets, "execute_reference_sql", gated_exec)

    holder: dict[str, object] = {}

    def run_edit_preview():
        try:
            holder["result"] = store.preview(
                ds["id"],
                "编辑后的问题",
                "SELECT SUM(amount) AS total FROM metrics",
                case_id=case["id"],
                expected_revision=case["revision"],
            )
        except BaseException as exc:
            holder["error"] = exc

    th = threading.Thread(target=run_edit_preview, name=f"b2-05-{mutation}")
    th.start()
    try:
        assert entered.wait(5), "Edit preview did not enter SQL execution"
        if mutation == "modify":
            updated = store.update_case(
                ds["id"], case["id"], {"category": "并发已修改"}, expected_revision=case["revision"]
            )
            assert updated["revision"] == 2
        else:
            assert store.delete_case(ds["id"], case["id"], expected_revision=case["revision"]) is True
    finally:
        release.set()
        th.join(timeout=5)
        assert not th.is_alive()

    assert isinstance(holder.get("error"), DatasetStale), holder
    assert store._previews == {}
    assert sources.active_uses(source["id"]) == {}


@pytest.mark.parametrize("older_finishes_last", [True, False])
def test_b2_06_concurrent_same_draft_id_latest_request_wins(
    tmp_path, monkeypatch, older_finishes_last
):
    """1D-B2 B2-06: Concurrent previews sharing draft_id enforce latest-request-wins regardless of completion order."""
    sources, source, store = make_store(tmp_path)
    ds = store.create(source["id"], "草稿并发覆盖测试集")
    draft_id = "f" * 32
    sql_old = "SELECT 111 AS val FROM metrics LIMIT 1"
    sql_new = "SELECT 222 AS val FROM metrics LIMIT 1"

    old_entered = threading.Event()
    old_release = threading.Event()
    new_entered = threading.Event()
    new_release = threading.Event()
    orig_exec = datasets.execute_reference_sql

    def gated_exec(path, sql, **kwargs):
        if "111 AS val" in sql:
            old_entered.set()
            assert old_release.wait(10), "old_release timed out"
        elif "222 AS val" in sql:
            new_entered.set()
            assert new_release.wait(10), "new_release timed out"
        return orig_exec(path, sql, **kwargs)

    monkeypatch.setattr(datasets, "execute_reference_sql", gated_exec)

    res_old: dict[str, object] = {}
    res_new: dict[str, object] = {}

    def run_old():
        try:
            res_old["result"] = store.preview(ds["id"], "旧草稿", sql_old, draft_id=draft_id)
        except BaseException as exc:
            res_old["error"] = exc

    def run_new():
        try:
            res_new["result"] = store.preview(ds["id"], "新草稿", sql_new, draft_id=draft_id)
        except BaseException as exc:
            res_new["error"] = exc

    t_old = threading.Thread(target=run_old, name="b2-06-old")
    t_new = threading.Thread(target=run_new, name="b2-06-new")
    try:
        t_old.start()
        assert old_entered.wait(5), "Older draft preview did not enter SQL"

        # Start newer request for the exact same draft_id while older is still in SQL.
        t_new.start()
        assert new_entered.wait(5), "Newer draft preview did not enter SQL"

        if older_finishes_last:
            # Newer commits first; older completes later and MUST NOT overwrite or evict newer cache.
            new_release.set()
            t_new.join(timeout=5)
            assert not t_new.is_alive()
            old_release.set()
            t_old.join(timeout=5)
            assert not t_old.is_alive()
        else:
            # Older finishes while newer is still running; older MUST NOT commit, and newer commits afterwards.
            old_release.set()
            t_old.join(timeout=5)
            assert not t_old.is_alive()
            assert store._previews == {}
            new_release.set()
            t_new.join(timeout=5)
            assert not t_new.is_alive()
    finally:
        old_release.set()
        new_release.set()
        t_old.join(timeout=5)
        t_new.join(timeout=5)

    assert "error" not in res_old, res_old.get("error")
    assert "error" not in res_new, res_new.get("error")
    old_preview = res_old["result"]
    new_preview = res_new["result"]

    assert old_preview["ready"] is False
    assert old_preview["preview_id"] is None
    assert new_preview["ready"] is True
    assert new_preview["preview_id"] is not None
    assert list(store._previews.keys()) == [new_preview["preview_id"]]
    assert store._previews[new_preview["preview_id"]]["reference_sql"] == sql_new

    confirmed = store.confirm_case(
        ds["id"], new_preview["preview_id"], business_reviewed=True, confirmed=True, draft_id=draft_id, answer_format="table"
    )
    assert confirmed["expected_result"]["rows"] == [[222]]
    assert store._previews == {}
    assert store._draft_generations == {}
    assert store._draft_in_flight == {}
    assert sources.active_uses(source["id"]) == {}


def test_b2_07_expired_previews_cleared_before_fifo_eviction(tmp_path, monkeypatch):
    """1D-B2 B2-07: Expired cache entries are purged before MAX_PREVIEWS FIFO eviction so valid oldest previews survive."""
    monkeypatch.setattr(datasets, "MAX_PREVIEWS", 4)
    _, source, store = make_store(tmp_path)
    ds = store.create(source["id"], "过期优先清理测试集")

    p0 = store.preview(ds["id"], "题 0", "SELECT 0 AS v FROM metrics LIMIT 1")
    p1 = store.preview(ds["id"], "题 1", "SELECT 1 AS v FROM metrics LIMIT 1")
    p2 = store.preview(ds["id"], "题 2", "SELECT 2 AS v FROM metrics LIMIT 1")
    p3 = store.preview(ds["id"], "题 3", "SELECT 3 AS v FROM metrics LIMIT 1")
    assert len(store._previews) == 4

    # Expire only p1 and p2; keep oldest p0 and newest p3 valid.
    expired_ts = datasets.time.time() - PREVIEW_TTL_SECONDS - 5
    store._previews[p1["preview_id"]]["created_at"] = expired_ts
    store._previews[p2["preview_id"]]["created_at"] = expired_ts

    # Inserting p4 must first purge p1 & p2 instead of FIFO-evicting valid p0!
    p4 = store.preview(ds["id"], "题 4", "SELECT 4 AS v FROM metrics LIMIT 1")
    assert set(store._previews.keys()) == {p0["preview_id"], p3["preview_id"], p4["preview_id"]}
    assert len(store._previews) == 3

    for expired in (p1, p2):
        with pytest.raises(ReferencePreviewExpired, match="参考结果预览已过期"):
            store.confirm_case(ds["id"], expired["preview_id"], business_reviewed=True, confirmed=True)

    # Now fill to capacity (4 valid entries) and verify the next insert FIFO-evicts the oldest valid entry (p0).
    p5 = store.preview(ds["id"], "题 5", "SELECT 5 AS v FROM metrics LIMIT 1")
    assert len(store._previews) == 4
    p6 = store.preview(ds["id"], "题 6", "SELECT 6 AS v FROM metrics LIMIT 1")
    assert len(store._previews) == 4
    assert p0["preview_id"] not in store._previews
    assert list(store._previews.keys()) == [p3["preview_id"], p4["preview_id"], p5["preview_id"], p6["preview_id"]]

    with pytest.raises(ReferencePreviewExpired, match="参考结果预览已过期"):
        store.confirm_case(ds["id"], p0["preview_id"], business_reviewed=True, confirmed=True)

    confirmed = store.confirm_case(ds["id"], p3["preview_id"], business_reviewed=True, confirmed=True)
    assert confirmed["expected_result"]["rows"] == [[3]]
    assert p3["preview_id"] not in store._previews


def test_b2_08_cache_state_after_confirm_delete_and_source_invalidation(tmp_path, monkeypatch):
    """1D-B2 B2-08: Cache consumption on confirm, dataset deletion cleanup, source invalidation, and active lease deletion guard."""
    sources = SourceStore(tmp_path / "sources")
    src1 = sources.import_file("src1.csv", b"category,amount\nA,10\nB,20\n", name="Src1")
    src2 = sources.import_file("src2.csv", b"category,amount\nX,30\n", name="Src2")
    store = EvaluationDatasetStore(tmp_path / "evaluation_sets", sources)

    ds1a = store.create(src1["id"], "源1测试集A")
    ds1b = store.create(src1["id"], "源1测试集B")
    ds2 = store.create(src2["id"], "源2测试集")

    p_confirm = store.preview(ds1a["id"], "待确认", "SELECT 1 AS v FROM src1 LIMIT 1")
    p_ds1a_extra = store.preview(ds1a["id"], "随删清理", "SELECT 2 AS v FROM src1 LIMIT 1")
    p_ds1b = store.preview(ds1b["id"], "源失效清理", "SELECT 3 AS v FROM src1 LIMIT 1")
    p_ds2 = store.preview(ds2["id"], "其他源保留", "SELECT 4 AS v FROM src2 LIMIT 1")
    assert len(store._previews) == 4

    # 1. Confirm consumes only p_confirm; double confirm raises ReferencePreviewExpired.
    confirmed = store.confirm_case(ds1a["id"], p_confirm["preview_id"], business_reviewed=True, confirmed=True)
    assert confirmed["expected_result"]["rows"] == [[1]]
    assert p_confirm["preview_id"] not in store._previews
    with pytest.raises(ReferencePreviewExpired, match="参考结果预览已过期"):
        store.confirm_case(ds1a["id"], p_confirm["preview_id"], business_reviewed=True, confirmed=True)
    assert set(store._previews.keys()) == {p_ds1a_extra["preview_id"], p_ds1b["preview_id"], p_ds2["preview_id"]}

    # 2. Deleting ds1a clears only ds1a previews.
    assert store.delete(ds1a["id"]) is True
    assert p_ds1a_extra["preview_id"] not in store._previews
    assert set(store._previews.keys()) == {p_ds1b["preview_id"], p_ds2["preview_id"]}

    # 3. Source invalidation clears remaining src1 previews while preserving src2 previews.
    store.invalidate_source_previews(src1["id"])
    assert p_ds1b["preview_id"] not in store._previews
    with pytest.raises(ReferencePreviewExpired, match="参考结果预览已过期"):
        store.confirm_case(ds1b["id"], p_ds1b["preview_id"], business_reviewed=True, confirmed=True)
    assert list(store._previews.keys()) == [p_ds2["preview_id"]]
    confirmed_ds2 = store.confirm_case(ds2["id"], p_ds2["preview_id"], business_reviewed=True, confirmed=True)
    assert confirmed_ds2["expected_result"]["rows"] == [[4]]
    assert store._previews == {}

    # 4. Source deletion is blocked by active preview lease during Phase 2 and succeeds after release.
    entered = threading.Event()
    release = threading.Event()
    orig_exec = datasets.execute_reference_sql

    def gated_exec(path, sql, **kwargs):
        if "SELECT 999 AS lease_check" in sql:
            entered.set()
            assert release.wait(10), "release timed out"
        return orig_exec(path, sql, **kwargs)

    monkeypatch.setattr(datasets, "execute_reference_sql", gated_exec)
    holder: dict[str, object] = {}

    def run_leased():
        try:
            holder["result"] = store.preview(ds1b["id"], "租约检查", "SELECT 999 AS lease_check FROM src1 LIMIT 1")
        except BaseException as exc:
            holder["error"] = exc

    th = threading.Thread(target=run_leased, name="b2-08-lease-guard")
    th.start()
    try:
        assert entered.wait(5), "Preview did not enter SQL execution"
        assert sources.active_uses(src1["id"]) == {"reference_sql": 1}
        with pytest.raises(SourceInUse):
            sources.delete(src1["id"])
    finally:
        release.set()
        th.join(timeout=5)
        assert not th.is_alive()

    assert "error" not in holder, holder.get("error")
    assert sources.active_uses(src1["id"]) == {}
    sources.delete(src1["id"])
    store.invalidate_source_previews(src1["id"])
    assert store._previews == {}


def test_b2_09_source_invalidation_during_preview_blocks_stale_commit_and_cleans_generation(
    tmp_path, monkeypatch
):
    """1D-B2 B2-09 (Test A): Invalidating a source during SQL preview blocks stale commit and cleans generation on exit."""
    sources, source, store = make_store(tmp_path)
    ds = store.create(source["id"], "源失效阻断旧预览测试集")
    sid = source["id"]

    entered = threading.Event()
    release = threading.Event()
    orig_exec = datasets.execute_reference_sql

    def gated_exec(path, sql, **kwargs):
        if "SELECT 901 AS inv_tag" in sql:
            entered.set()
            assert release.wait(10), "release timed out"
        return orig_exec(path, sql, **kwargs)

    monkeypatch.setattr(datasets, "execute_reference_sql", gated_exec)

    holder: dict[str, object] = {}

    def run_preview():
        try:
            holder["result"] = store.preview(ds["id"], "失效前旧预览", "SELECT 901 AS inv_tag FROM metrics LIMIT 1")
        except BaseException as exc:
            holder["error"] = exc

    th = threading.Thread(target=run_preview, name="b2-09-source-inv")
    th.start()
    try:
        assert entered.wait(5), "Preview did not enter SQL execution"
        assert store._source_in_flight == {sid: 1}
        assert sources.active_uses(sid) == {"reference_sql": 1}

        store.invalidate_source_previews(sid)
        assert store._source_generations == {sid: 1}
    finally:
        release.set()
        th.join(timeout=5)
        assert not th.is_alive()

    assert "error" not in holder, holder.get("error")
    preview = holder["result"]
    assert preview["ready"] is False
    assert preview["preview_id"] is None
    assert "失效" in (preview["reason"] or "")
    assert store._previews == {}
    assert store._source_in_flight == {}
    assert store._source_generations == {}
    assert sources.active_uses(sid) == {}


def test_b2_10_multiple_previews_sharing_source_preserve_invalidation_until_all_exit(
    tmp_path, monkeypatch
):
    """1D-B2 B2-10 (Test B): Two concurrent previews on one source keep invalidation visible to remaining preview and clean up once all exit."""
    sources, source, store = make_store(tmp_path)
    ds_1 = store.create(source["id"], "共享源测试集 1")
    ds_2 = store.create(source["id"], "共享源测试集 2")
    sid = source["id"]

    p1_entered = threading.Event()
    p1_release = threading.Event()
    p2_entered = threading.Event()
    p2_release = threading.Event()
    orig_exec = datasets.execute_reference_sql

    def gated_exec(path, sql, **kwargs):
        if "SELECT 1001 AS shared_tag" in sql:
            p1_entered.set()
            assert p1_release.wait(10), "p1_release timed out"
        elif "SELECT 1002 AS shared_tag" in sql:
            p2_entered.set()
            assert p2_release.wait(10), "p2_release timed out"
        return orig_exec(path, sql, **kwargs)

    monkeypatch.setattr(datasets, "execute_reference_sql", gated_exec)

    res1: dict[str, object] = {}
    res2: dict[str, object] = {}

    def run_p1():
        try:
            res1["result"] = store.preview(ds_1["id"], "并发预览 1", "SELECT 1001 AS shared_tag FROM metrics LIMIT 1")
        except BaseException as exc:
            res1["error"] = exc

    def run_p2():
        try:
            res2["result"] = store.preview(ds_2["id"], "并发预览 2", "SELECT 1002 AS shared_tag FROM metrics LIMIT 1")
        except BaseException as exc:
            res2["error"] = exc

    t1 = threading.Thread(target=run_p1, name="b2-10-p1")
    t2 = threading.Thread(target=run_p2, name="b2-10-p2")
    t1.start()
    t2.start()
    try:
        assert p1_entered.wait(5), "P1 did not enter SQL execution"
        assert p2_entered.wait(5), "P2 did not enter SQL execution"
        assert store._source_in_flight == {sid: 2}
        assert sources.active_uses(sid) == {"reference_sql": 2}

        # Let P1 finish first while P2 stays in SQL execution.
        p1_release.set()
        t1.join(timeout=5)
        assert not t1.is_alive()
        assert "error" not in res1, res1.get("error")
        assert res1["result"]["ready"] is True
        assert res1["result"]["preview_id"] in store._previews
        assert store._source_in_flight == {sid: 1}
        assert sources.active_uses(sid) == {"reference_sql": 1}

        # Trigger invalidation while P2 is still running: P1 cache is purged and generation is retained for P2.
        store.invalidate_source_previews(sid)
        assert store._previews == {}
        assert store._source_generations == {sid: 1}
        assert store._source_in_flight == {sid: 1}

        # Release P2 and verify P2 observes invalidation and does not commit.
        p2_release.set()
        t2.join(timeout=5)
        assert not t2.is_alive()
    finally:
        p1_release.set()
        p2_release.set()
        t1.join(timeout=5)
        t2.join(timeout=5)

    assert "error" not in res2, res2.get("error")
    assert res2["result"]["ready"] is False
    assert res2["result"]["preview_id"] is None
    assert store._previews == {}
    assert store._source_in_flight == {}
    assert store._source_generations == {}
    assert sources.active_uses(sid) == {}


def test_b2_11_source_invalidation_isolates_independent_sources(tmp_path, monkeypatch):
    """1D-B2 B2-11 (Test C): Invalidating source 1 does not affect concurrent preview on independent source 2."""
    sources = SourceStore(tmp_path / "sources")
    src1 = sources.import_file("src1.csv", b"category,amount\nA,10\n", name="Src1")
    src2 = sources.import_file("src2.csv", b"category,amount\nB,20\n", name="Src2")
    store = EvaluationDatasetStore(tmp_path / "evaluation_sets", sources)

    ds1 = store.create(src1["id"], "独立源 1")
    ds2 = store.create(src2["id"], "独立源 2")

    both_entered = threading.Barrier(2, timeout=5)
    s1_in_sql = threading.Event()
    s2_in_sql = threading.Event()
    release_all = threading.Event()
    orig_exec = datasets.execute_reference_sql

    def gated_exec(path, sql, **kwargs):
        if "SELECT 1101 AS iso_tag" in sql:
            both_entered.wait()
            s1_in_sql.set()
            assert release_all.wait(10), "release_all timed out"
        elif "SELECT 1102 AS iso_tag" in sql:
            both_entered.wait()
            s2_in_sql.set()
            assert release_all.wait(10), "release_all timed out"
        return orig_exec(path, sql, **kwargs)

    monkeypatch.setattr(datasets, "execute_reference_sql", gated_exec)

    res1: dict[str, object] = {}
    res2: dict[str, object] = {}

    def run_s1():
        try:
            res1["result"] = store.preview(ds1["id"], "源1预览", "SELECT 1101 AS iso_tag FROM src1 LIMIT 1")
        except BaseException as exc:
            res1["error"] = exc

    def run_s2():
        try:
            res2["result"] = store.preview(ds2["id"], "源2预览", "SELECT 1102 AS iso_tag FROM src2 LIMIT 1")
        except BaseException as exc:
            res2["error"] = exc

    t1 = threading.Thread(target=run_s1, name="b2-11-src1")
    t2 = threading.Thread(target=run_s2, name="b2-11-src2")
    t1.start()
    t2.start()
    try:
        assert s1_in_sql.wait(5), "Src1 preview did not enter SQL"
        assert s2_in_sql.wait(5), "Src2 preview did not enter SQL"
        assert store._source_in_flight == {src1["id"]: 1, src2["id"]: 1}

        # Invalidate ONLY src1 while both previews are running in parallel.
        store.invalidate_source_previews(src1["id"])
        assert store._source_generations == {src1["id"]: 1}
        assert src2["id"] not in store._source_generations
    finally:
        both_entered.abort()
        release_all.set()
        t1.join(timeout=5)
        t2.join(timeout=5)
        assert not t1.is_alive() and not t2.is_alive()

    assert "error" not in res1, res1.get("error")
    assert "error" not in res2, res2.get("error")
    assert res1["result"]["ready"] is False
    assert res1["result"]["preview_id"] is None
    assert res2["result"]["ready"] is True
    assert res2["result"]["preview_id"] in store._previews
    assert list(store._previews.keys()) == [res2["result"]["preview_id"]]

    confirmed = store.confirm_case(ds2["id"], res2["result"]["preview_id"], business_reviewed=True, confirmed=True)
    assert confirmed["expected_result"]["rows"] == [[1102]]
    assert store._previews == {}
    assert store._source_in_flight == {}
    assert store._source_generations == {}
    assert sources.active_uses(src1["id"]) == {}
    assert sources.active_uses(src2["id"]) == {}


def test_b2_12_source_generations_do_not_accumulate_when_no_active_previews(tmp_path, monkeypatch):
    """1D-B2 B2-12 (Test D): Completed previews and repeated source invalidations leave no lingering _source_generations."""
    sources = SourceStore(tmp_path / "sources")
    store = EvaluationDatasetStore(tmp_path / "evaluation_sets", sources)

    # 1. Multiple distinct sources run previews, confirm/delete, and invalidate with zero active previews.
    for idx in range(6):
        src = sources.import_file(f"s_{idx}.csv", f"val\n{idx}\n".encode(), name=f"Src{idx}")
        ds = store.create(src["id"], f"测试集 {idx}")
        prev = store.preview(ds["id"], f"问题 {idx}", f"SELECT {idx} AS v FROM s_{idx} LIMIT 1")
        assert prev["ready"] is True
        store.confirm_case(ds["id"], prev["preview_id"], business_reviewed=True, confirmed=True)
        sources.delete(src["id"])
        store.invalidate_source_previews(src["id"])
        assert store._source_in_flight == {}
        assert store._source_generations == {}
        assert sources.active_uses(src["id"]) == {}

    # 2. Additional sources invalidated mid-preview also leave zero entries once their previews exit.
    orig_exec = datasets.execute_reference_sql
    for idx in range(3):
        src = sources.import_file(f"mid_{idx}.csv", f"val\n{idx}\n".encode(), name=f"MidSrc{idx}")
        ds = store.create(src["id"], f"并发失效测试集 {idx}")
        entered = threading.Event()
        release = threading.Event()
        marker = f"SELECT {1200 + idx} AS mid_tag"

        def gated_exec(path, sql, _marker=marker, _entered=entered, _release=release, **kwargs):
            if _marker in sql:
                _entered.set()
                assert _release.wait(10), "release timed out"
            return orig_exec(path, sql, **kwargs)

        monkeypatch.setattr(datasets, "execute_reference_sql", gated_exec)
        holder: dict[str, object] = {}

        def run_mid(_ds_id=ds["id"], _marker=marker, _idx=idx):
            try:
                holder["result"] = store.preview(_ds_id, f"中途失效 {_idx}", f"{_marker} FROM mid_{_idx} LIMIT 1")
            except BaseException as exc:
                holder["error"] = exc

        th = threading.Thread(target=run_mid, name=f"b2-12-mid-{idx}")
        th.start()
        try:
            assert entered.wait(5), f"mid_{idx} preview did not enter SQL"
            store.invalidate_source_previews(src["id"])
            assert src["id"] in store._source_generations
        finally:
            release.set()
            th.join(timeout=5)
            assert not th.is_alive()

        assert "error" not in holder, holder.get("error")
        assert holder["result"]["ready"] is False
        assert store._source_in_flight == {}
        assert store._source_generations == {}
        assert sources.active_uses(src["id"]) == {}

    # 3. Repeated invalidations for already-idle or unknown source IDs never insert orphan records.
    for idx in range(5):
        store.invalidate_source_previews(f"{idx:032x}")
    assert store._source_in_flight == {}
    assert store._source_generations == {}
    assert store._previews == {}
