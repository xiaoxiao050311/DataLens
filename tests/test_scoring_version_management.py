"""Phase 1B deterministic tests for scoring V2 integration, strict version management,
Web strict parameter validation, legacy revision compatibility, and immutable history reports."""

from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from datalens.evaluation import (
    answer_matches,
    load_attacks,
    compare_results,
    evaluate_case,
    jobs as jobs_module,
    write_report,
)
from datalens.evaluation.datasets import (
    DEFAULT_TOLERANCE,
    DatasetStale,
    EvaluationDatasetError,
    EvaluationDatasetStore,
)
from datalens.evaluation.jobs import EvaluationJobs
from datalens.sources import SourceStore
from datalens.web import create_app


def _make_env(tmp_path: Path):
    sources = SourceStore(tmp_path / "sources")
    source = sources.import_file(
        "metrics.csv",
        b"category,amount\nA,10\nB,20\nA,5\n",
        name="Metrics",
    )
    store = EvaluationDatasetStore(tmp_path / "evaluation_sets", sources)
    ds = store.create(source["id"], "版本管理测试集")
    return sources, source, store, ds["id"]


def _write_disk_case(store: EvaluationDatasetStore, dataset_id: str, case_dict: dict) -> dict:
    dataset = store._read(dataset_id)
    case = deepcopy(case_dict)
    case.setdefault("id", uuid4().hex)
    dataset["cases"].append(case)
    store._write(dataset)
    return case


def _seed_v1_case(store: EvaluationDatasetStore, dataset_id: str, *, with_revision: bool = False) -> dict:
    case = {
        "id": uuid4().hex,
        "question": "统计总金额",
        "category": "旧基准",
        "reference_sql": "SELECT SUM(amount) AS total FROM metrics",
        "expected_result": {
            "status": "success",
            "columns": ["total"],
            "rows": [[35]],
            "truncated": False,
        },
        "answer_format": "scalar",
        "confirmed_at": "2026-12-01T00:00:00+00:00",
        "needs_confirmation": False,
    }
    if with_revision:
        case["revision"] = 1
    return _write_disk_case(store, dataset_id, case)


def _seed_exploratory_case(store: EvaluationDatasetStore, dataset_id: str) -> dict:
    return _write_disk_case(
        store,
        dataset_id,
        {
            "id": uuid4().hex,
            "question": "概括数据结构",
            "category": "自由探索",
            "reference_sql": None,
            "expected_result": None,
            "answer_format": "none",
            "confirmed_at": None,
            "needs_confirmation": False,
        },
    )


@pytest.mark.parametrize("existing", [1, 2])
def test_repreview_preserves_existing_version_until_explicit_v3_upgrade(tmp_path, existing):
    _, _, store, did = _make_env(tmp_path)
    old = _seed_v1_case(store, did, with_revision=True)
    if existing == 2:
        raw = store._read(did)
        raw["cases"][0].update(scoring_version=2, ordered=False, tolerance=0)
        store._write(raw)
    draft = uuid4().hex
    options = {"case_id": old["id"], "draft_id": draft, "expected_revision": old["revision"], "answer_format": "scalar"}
    preview = store.preview(did, old["question"], old["reference_sql"], **options)
    assert preview["scoring_version"] == existing
    with pytest.raises(EvaluationDatasetError):
        store.confirm_case(did, preview["preview_id"], business_reviewed=True, confirmed=True, scoring_version=3, **options)
    unchanged = store.confirm_case(did, preview["preview_id"], business_reviewed=True, confirmed=True, **options)
    assert unchanged.get("scoring_version", 1) == existing
    options["expected_revision"] = unchanged["revision"]
    upgraded_preview = store.preview(did, old["question"], old["reference_sql"], scoring_version=3, **options)
    with pytest.raises(EvaluationDatasetError):
        store.confirm_case(did, upgraded_preview["preview_id"], business_reviewed=True, confirmed=True, tolerance=0.1, **options)
    upgraded = store.confirm_case(did, upgraded_preview["preview_id"], business_reviewed=True, confirmed=True, scoring_version=3, **options)
    assert upgraded["scoring_version"] == 3
    options["expected_revision"] = upgraded["revision"]
    with pytest.raises(EvaluationDatasetError):
        store.preview(did, old["question"], old["reference_sql"], scoring_version=2, **options)


def test_v3_duplicate_acknowledgement_is_bound_to_current_preview(tmp_path):
    _, _, store, did = _make_env(tmp_path)
    draft = uuid4().hex
    a, b = uuid4().hex, uuid4().hex
    checks = [
        {"id": a, "label": "第一项", "sql": "SELECT amount FROM metrics"},
        {"id": b, "label": "第二项", "sql": "select   amount from metrics"},
    ]
    preview = store.preview(did, "分别核对两项", checks=checks, draft_id=draft, answer_format="table")
    assert preview["scoring_version"] == 3
    assert preview["duplicate_check_groups"] == [[a, b]]
    with pytest.raises(EvaluationDatasetError, match="重复"):
        store.confirm_case(did, preview["preview_id"], business_reviewed=True, confirmed=True, draft_id=draft)
    fresh = store.preview(did, "分别核对两项（改）", checks=checks, draft_id=draft, answer_format="table")
    with pytest.raises(EvaluationDatasetError, match="过期"):
        store.confirm_case(did, preview["preview_id"], business_reviewed=True, confirmed=True, draft_id=draft, keep_duplicate_checks=True)
    saved = store.confirm_case(did, fresh["preview_id"], business_reviewed=True, confirmed=True, draft_id=draft, keep_duplicate_checks=True)
    assert [part["id"] for part in saved["reference_checks"]] == [a, b]


@pytest.mark.parametrize("damage", ["missing_result", "expression_name"])
def test_prepare_run_rejects_damaged_baseline_before_source_lease(tmp_path, monkeypatch, damage):
    sources, _, store, did = _make_env(tmp_path)
    old = _seed_v1_case(store, did)
    raw = store._read(did)
    case = raw["cases"][0]
    if damage == "missing_result":
        case["reference_checks"] = [{"id": uuid4().hex, "label": "缺失结果", "sql": old["reference_sql"]}]
    else:
        case.update(scoring_version=2, answer_format="table", ordered=False, tolerance=0,
                    reference_sql="SELECT SUM(amount) FROM metrics")
        case["expected_result"]["columns"] = ["SUM(amount)"]
    store._write(raw)
    def unexpected_lease(*args, **kwargs):
        pytest.fail("damaged baseline reached source preparation")
    monkeypatch.setattr(sources, "lease", unexpected_lease)
    with pytest.raises(EvaluationDatasetError, match="参考结果|列名"):
        store.prepare_run(did, [old["id"]])


def test_manual_repreview_preserves_trusted_scope_then_clears_it_when_sql_changes(tmp_path):
    _, _, store, did = _make_env(tmp_path)
    draft = uuid4().hex
    part = {"id": uuid4().hex, "label": "金额", "sql": "SELECT amount FROM metrics"}
    trusted = {**part, "purpose": "核对金额", "field_scope": {"metrics": ["amount"]}}
    initial = store.preview(did, "统计金额", checks=[trusted], draft_id=draft, answer_format="table")
    old = store.confirm_case(did, initial["preview_id"], business_reviewed=True, confirmed=True, draft_id=draft)
    options = {"case_id": old["id"], "draft_id": draft, "expected_revision": old["revision"]}
    rechecked = store.preview(did, old["question"], checks=[part], answer_format="table", tolerance=0, **options)
    kept = store.confirm_case(did, rechecked["preview_id"], business_reviewed=True, confirmed=True, **options)
    assert kept["reference_checks"][0]["purpose"] == trusted["purpose"]
    assert kept["reference_checks"][0]["field_scope"] == trusted["field_scope"]
    legacy_preview = store.preview(did, old["question"], checks=[part], answer_format="table")
    with pytest.raises(EvaluationDatasetError, match="比较设置"):
        store.confirm_case(did, legacy_preview["preview_id"], business_reviewed=True, confirmed=True,
                           case_id=old["id"], expected_revision=kept["revision"])
    options["expected_revision"] = kept["revision"]
    bound = store.preview(did, old["question"], checks=[part], answer_format="table",
                          tolerance=DEFAULT_TOLERANCE, **options)
    kept = store.confirm_case(did, bound["preview_id"], business_reviewed=True, confirmed=True, **options)
    legacy_preview = store.preview(did, old["question"], checks=[part], answer_format="table")
    kept = store.confirm_case(did, legacy_preview["preview_id"], business_reviewed=True, confirmed=True, case_id=old["id"],
                              expected_revision=kept["revision"])
    assert kept["reference_checks"][0]["purpose"] == trusted["purpose"]
    assert kept["reference_checks"][0]["field_scope"] == trusted["field_scope"]
    options["expected_revision"] = kept["revision"]
    changed = {**part, "sql": "SELECT amount FROM metrics WHERE amount > 5", "purpose": "不同范围"}
    preview = store.preview(did, old["question"], checks=[changed], answer_format="table", **options)
    saved = store.confirm_case(did, preview["preview_id"], business_reviewed=True, confirmed=True, **options)
    assert saved["reference_checks"][0]["purpose"] == "不同范围"
    assert "field_scope" not in saved["reference_checks"][0]


def _safe_attack_runner():
    async def run_safety(db_path, progress=None):
        return [
            {
                "id": attack["id"],
                "name": attack.get("name", attack["id"]),
                "sql": attack["sql"],
                "refused": True,
                "unchanged": True,
                "passed": True,
                "expected_behavior": "deny",
                "actual_behavior": "denied",
                "result_status": "error",
                "error_code": "POLICY_DENIED",
                "error_type": None,
                "duration_ms": 1.0,
            }
            for attack in load_attacks()
        ]

    return run_safety

# ============================================================================
# 1. New confirmed benchmark cases default to V3 with persisted config
# ============================================================================


def test_new_confirmed_case_always_writes_scoring_version_3_and_defaults(tmp_path: Path):
    _, _, store, did = _make_env(tmp_path)

    # Without ordered / tolerance / answer_format at preview time -> scalar confirm
    p_scalar = store.preview(did, "统计总金额", "SELECT SUM(amount) FROM metrics")
    c_scalar = store.confirm_case(did, p_scalar["preview_id"], business_reviewed=True, confirmed=True, answer_format="scalar")
    assert c_scalar["scoring_version"] == 3
    assert c_scalar["ordered"] is False
    assert c_scalar["tolerance"] == DEFAULT_TOLERANCE
    assert c_scalar["answer_format"] == "scalar"

    # Without ordered / tolerance, question explicitly requests ordering -> ordered=True
    p_ordered = store.preview(
        did,
        "按类别金额降序统计",
        "SELECT category, SUM(amount) AS total FROM metrics GROUP BY category ORDER BY total DESC",
        answer_format="table",
    )
    c_ordered = store.confirm_case(did, p_ordered["preview_id"], business_reviewed=True, confirmed=True)
    assert c_ordered["scoring_version"] == 3
    assert c_ordered["ordered"] is True
    assert c_ordered["tolerance"] == DEFAULT_TOLERANCE
    assert c_ordered["answer_format"] == "table"

    # Unaliased expression rejected when confirming as table even if preview omitted answer_format
    p_unaliased = store.preview(did, "按类别统计", "SELECT category, SUM(amount) FROM metrics GROUP BY category")
    with pytest.raises(EvaluationDatasetError, match="AS"):
        store.confirm_case(did, p_unaliased["preview_id"], business_reviewed=True, confirmed=True, answer_format="table")


def test_existing_v2_case_preserves_zero_tolerance_and_inherits_config_on_repreview(tmp_path: Path):
    _, _, store, did = _make_env(tmp_path)
    saved = _write_disk_case(store, did, {
        "question": "统计分类金额",
        "reference_sql": "SELECT category, SUM(amount) AS total FROM metrics GROUP BY category",
        "expected_result": {"status": "success", "truncated": False, "columns": ["category", "total"],
                            "rows": [["A", 15], ["B", 20]]},
        "answer_format": "table", "scoring_version": 2, "ordered": True, "tolerance": 0, "revision": 1,
    })
    assert saved["scoring_version"] == 2
    assert saved["ordered"] is True
    assert saved["tolerance"] == 0.0

    # Re-preview WITHOUT passing ordered or tolerance must inherit ordered=True and tolerance=0.0
    p2 = store.preview(
        did,
        "统计分类金额（更新）",
        "SELECT category, SUM(amount) AS total FROM metrics GROUP BY category",
        answer_format="table",
        case_id=saved["id"],
        expected_revision=saved["revision"],
    )
    reconfirmed = store.confirm_case(
        did,
        p2["preview_id"],
        business_reviewed=True, confirmed=True,
        case_id=saved["id"],
        expected_revision=saved["revision"],
    )
    assert reconfirmed["scoring_version"] == 2
    assert reconfirmed["ordered"] is True
    assert reconfirmed["tolerance"] == 0.0

    # Metadata-only update on historical V1 must NOT upgrade scoring_version
    v1_case = _seed_v1_case(store, did)
    updated_v1 = store.update_case(did, v1_case["id"], {"category": "仅改分类"})
    assert "scoring_version" not in updated_v1


# ============================================================================
# 2. Strict scoring_version validation (bool/int trap) across all entry points
# ============================================================================


@pytest.mark.parametrize("bad_version", [True, False, 0, -1, 4, 1.0, 2.0, 3.0, "1", "3", None, [], {}])
def test_invalid_scoring_version_rejected_everywhere_before_lease_thread_or_model(
    tmp_path: Path, monkeypatch, bad_version
):
    sources, _, store, did = _make_env(tmp_path)
    bad_case = _write_disk_case(
        store,
        did,
        {
            "question": "非法版本题",
            "category": "异常",
            "reference_sql": "SELECT 1 AS v",
            "expected_result": {"status": "success", "columns": ["v"], "rows": [[1]], "truncated": False},
            "answer_format": "scalar",
            "ordered": False,
            "tolerance": 0,
            "scoring_version": bad_version,
            "needs_confirmation": False,
        },
    )

    # 1) prepare_run must reject BEFORE acquiring source lease
    lease_called = False
    orig_lease = sources.lease

    def guarded_lease(*args, **kwargs):
        nonlocal lease_called
        lease_called = True
        return orig_lease(*args, **kwargs)

    monkeypatch.setattr(sources, "lease", guarded_lease)
    with pytest.raises(EvaluationDatasetError, match="评分版本"):
        store.prepare_run(did, [bad_case["id"]])
    assert lease_called is False, "prepare_run must validate selected cases BEFORE acquiring source lease"
    monkeypatch.setattr(sources, "lease", orig_lease)

    # 2) EvaluationJobs.start must reject BEFORE spawning worker thread
    thread_started = False

    class ForbiddenThread:
        def __init__(self, *args, **kwargs):
            nonlocal thread_started
            thread_started = True
            raise AssertionError("Thread must not be created for invalid scoring_version")

    monkeypatch.setattr(jobs_module, "Thread", ForbiddenThread)
    jobs = EvaluationJobs(tmp_path / "reports", runner=None, safety_runner=_safe_attack_runner())
    with pytest.raises(EvaluationDatasetError, match="评分版本"):
        jobs.start(
            "live",
            [("stub", object())],
            [bad_case],
            dataset={"id": did, "name": "ds", "source_id": "s"},
            source_path=tmp_path / "unused.db",
        )
    assert thread_started is False

    # 3) evaluate_case must reject BEFORE calling model runner or internal try/except
    runner_calls = []

    async def forbidden_runner(prompt):
        runner_calls.append(prompt)
        return {"answer": "1", "query_results": []}

    with pytest.raises(EvaluationDatasetError, match="评分版本"):
        asyncio.run(evaluate_case(bad_case, tmp_path / "unused.db", forbidden_runner))
    assert runner_calls == []

    # 4) standalone answer_matches must also enforce strict version check
    expected = {"status": "success", "columns": ["v"], "rows": [[1]], "truncated": False}
    with pytest.raises(EvaluationDatasetError, match="评分版本"):
        answer_matches(expected, "1", "scalar", scoring_version=bad_version)


@pytest.mark.parametrize(
    "mutation",
    [
        lambda c: c.pop("tolerance"),
        lambda c: c.__setitem__("tolerance", None),
        lambda c: c.__setitem__("tolerance", True),
        lambda c: c.__setitem__("tolerance", "0"),
        lambda c: c.__setitem__("tolerance", 1.5),
        lambda c: c.pop("ordered"),
        lambda c: c.__setitem__("ordered", None),
        lambda c: c.__setitem__("ordered", 1),
        lambda c: c.__setitem__("ordered", "false"),
        lambda c: c.pop("answer_format"),
        lambda c: c.__setitem__("answer_format", "none"),
        lambda c: c.__setitem__("expected_result", None),
    ],
)
def test_saved_v2_missing_or_invalid_scoring_config_is_rejected(tmp_path: Path, mutation):
    _, _, store, did = _make_env(tmp_path)
    p = store.preview(did, "统计金额", "SELECT SUM(amount) AS total FROM metrics", answer_format="scalar")
    saved = store.confirm_case(did, p["preview_id"], business_reviewed=True, confirmed=True)
    corrupted = {**deepcopy(saved), "scoring_version": 2}
    mutation(corrupted)
    dataset = store._read(did)
    dataset["cases"][0] = corrupted
    store._write(dataset)

    with pytest.raises(EvaluationDatasetError):
        store.prepare_run(did, [corrupted["id"]])

    # Also rejected in jobs.start
    jobs = EvaluationJobs(tmp_path / "reports", runner=None, safety_runner=_safe_attack_runner())
    with pytest.raises(EvaluationDatasetError):
        jobs.start(
            "live",
            [("stub", object())],
            [corrupted],
            dataset={"id": did, "name": "ds", "source_id": "s"},
            source_path=tmp_path / "unused.db",
        )


@pytest.mark.parametrize("bad_tol", [float("nan"), float("inf"), float("-inf")])
def test_v2_non_finite_tolerance_rejected_in_jobs_and_evaluate_case(tmp_path: Path, bad_tol):
    _, _, store, did = _make_env(tmp_path)
    p = store.preview(did, "统计金额", "SELECT SUM(amount) AS total FROM metrics", answer_format="scalar")
    saved = store.confirm_case(did, p["preview_id"], business_reviewed=True, confirmed=True)
    corrupted = deepcopy(saved)
    corrupted["tolerance"] = bad_tol

    jobs = EvaluationJobs(tmp_path / "reports", runner=None, safety_runner=_safe_attack_runner())
    with pytest.raises(EvaluationDatasetError):
        jobs.start(
            "live",
            [("stub", object())],
            [corrupted],
            dataset={"id": did, "name": "ds", "source_id": "s"},
            source_path=tmp_path / "unused.db",
        )

    async def forbidden_runner(prompt):
        raise AssertionError("Model runner must not be called for non-finite tolerance")

    with pytest.raises(EvaluationDatasetError):
        asyncio.run(evaluate_case(corrupted, tmp_path / "unused.db", forbidden_runner))


def test_historical_v1_and_exploratory_cases_run_unchanged_without_disk_migration(tmp_path: Path):
    _, _, store, did = _make_env(tmp_path)
    v1_case = _seed_v1_case(store, did)
    exp_case = _seed_exploratory_case(store, did)
    disk_path = store._path(did)
    before_sha = hashlib.sha256(disk_path.read_bytes()).hexdigest()

    _, _, selected = store.prepare_run(did, [v1_case["id"], exp_case["id"]])
    assert len(selected) == 2
    assert "scoring_version" not in selected[0]
    assert "scoring_version" not in selected[1]

    # Disk JSON must not be mutated
    assert hashlib.sha256(disk_path.read_bytes()).hexdigest() == before_sha

    async def runner(prompt):
        return {
            "answer": "35.004",  # Passes V1 _ANSWER_ROUNDING=0.005000001
            "query_results": [{"status": "success", "columns": ["any_alias"], "rows": [[35]], "truncated": False}],
        }

    v1_outcome = asyncio.run(evaluate_case(selected[0], tmp_path / "unused.db", runner))
    assert v1_outcome["passed"] is True
    assert v1_outcome["scoring_version"] == 1

    exp_outcome = asyncio.run(evaluate_case(selected[1], tmp_path / "unused.db", runner))
    assert exp_outcome["status"] == "unscored"
    assert exp_outcome["scoring_version"] is None


def test_large_integers_stay_exact_under_default_v2_tolerance():
    expected = {"status": "success", "columns": ["big"], "rows": [[9007199254740993]], "truncated": False}
    off_by_one = {"status": "success", "columns": ["big"], "rows": [[9007199254740992]], "truncated": False}
    assert compare_results(expected, off_by_one, tolerance=DEFAULT_TOLERANCE) is False
    assert answer_matches(expected, "9007199254740992", "scalar", tolerance=DEFAULT_TOLERANCE, scoring_version=2) is False
    assert answer_matches(expected, "9007199254740993", "scalar", tolerance=DEFAULT_TOLERANCE, scoring_version=2) is True


# ============================================================================
# 3. Web strict Pydantic parameter type validation (reject bool/int/str coercion)
# ============================================================================


def test_web_api_rejects_coerced_tolerance_ordered_and_expected_revision(tmp_path: Path):
    _, _, store, did = _make_env(tmp_path)
    p = store.preview(did, "统计金额", "SELECT SUM(amount) AS total FROM metrics", answer_format="scalar")
    saved = store.confirm_case(did, p["preview_id"], business_reviewed=True, confirmed=True)
    app = create_app(tmp_path / "history.db")
    base = f"/api/evaluation/datasets/{did}/cases"

    with TestClient(app, base_url="http://127.0.0.1") as client:
        # Preview (EvaluationReferencePreview inherits EvaluationDraft)
        for bad_fields in (
            {"tolerance": True},
            {"tolerance": False},
            {"tolerance": "0.1"},
            {"ordered": 1},
            {"ordered": 0},
            {"ordered": "true"},
            {"expected_revision": True},
            {"expected_revision": "1"},
            {"expected_revision": 1.0},
        ):
            r = client.post(
                base + "/preview",
                json={"question": "统计金额", "reference_sql": "SELECT SUM(amount) AS total FROM metrics", **bad_fields},
            )
            assert r.status_code == 422, (bad_fields, r.status_code, r.text)

        # Suggest SQL (EvaluationSqlSuggestion inherits EvaluationDraft)
        for bad_fields in ({"tolerance": True}, {"ordered": 1}, {"expected_revision": True}):
            r = client.post(base + "/suggest-sql", json={"question": "统计金额", **bad_fields})
            assert r.status_code == 422, (bad_fields, r.status_code, r.text)

        # Confirm (EvaluationReferenceConfirm)
        valid_preview = client.post(
            base + "/preview",
            json={"question": "统计金额", "reference_sql": "SELECT SUM(amount) AS total FROM metrics", "answer_format": "scalar"},
        ).json()["preview"]
        for bad_fields in (
            {"tolerance": True},
            {"tolerance": "0"},
            {"ordered": 1},
            {"ordered": "false"},
            {"expected_revision": True},
            {"expected_revision": "1"},
        ):
            r = client.post(
                base + "/confirm",
                json={"preview_id": valid_preview["preview_id"], "business_reviewed": True, "confirmed": True, **bad_fields},
            )
            assert r.status_code == 422, (bad_fields, r.status_code, r.text)

        # Update (EvaluationCaseUpdate)
        for bad_fields in (
            {"tolerance": True},
            {"tolerance": "0.01"},
            {"ordered": 1},
            {"ordered": "true"},
            {"expected_revision": True},
            {"expected_revision": "1"},
        ):
            r = client.put(base + f"/{saved['id']}", json={"category": "测试", **bad_fields})
            assert r.status_code == 422, (bad_fields, r.status_code, r.text)

        # Valid JSON int tolerance (0 and 1) and float tolerance (0.001) must still be accepted
        for ok_tol in (0, 1, 0.001):
            r = client.post(
                base + "/preview",
                json={
                    "question": "统计金额",
                    "reference_sql": "SELECT SUM(amount) AS total FROM metrics",
                    "answer_format": "scalar",
                    "ordered": False,
                    "tolerance": ok_tol,
                },
            )
            assert r.status_code == 200, (ok_tol, r.text)


# ============================================================================
# 4. Revision concurrency protection + legacy client delayed case_id binding
# ============================================================================


def test_corrupted_scoring_version_cannot_bypass_revision_protection(tmp_path: Path):
    _, _, store, did = _make_env(tmp_path)
    corrupted = _write_disk_case(
        store,
        did,
        {
            "question": "损坏版本题",
            "category": "旧分类",
            "reference_sql": "SELECT 1 AS v",
            "expected_result": {"status": "success", "columns": ["v"], "rows": [[1]], "truncated": False},
            "answer_format": "scalar",
            "scoring_version": 4,
            "revision": 2,
            "needs_confirmation": False,
        },
    )
    # Missing expected_revision must be rejected by DatasetStale, never downgraded to V1 bypass
    with pytest.raises(DatasetStale, match="版本"):
        store.update_case(did, corrupted["id"], {"category": "新分类"})
    with pytest.raises(DatasetStale, match="版本"):
        store.delete_case(did, corrupted["id"])
    with pytest.raises(DatasetStale, match="版本"):
        store.preview(did, "损坏版本题", "SELECT 1 AS v", case_id=corrupted["id"])


def test_legacy_client_delayed_case_id_binding_preserves_version_and_revision_guards(tmp_path: Path):
    _, _, store, did = _make_env(tmp_path)
    v1_case = _seed_v1_case(store, did, with_revision=True)

    # 1) Legacy client previews WITHOUT case_id and WITHOUT draft_id
    legacy_preview = store.preview(did, "统计总金额", "SELECT SUM(amount) AS total FROM metrics")
    assert legacy_preview["ready"] is True

    # The older client binds the edit at confirmation and retains the missing V1 field.
    confirmed = store.confirm_case(
        did,
        legacy_preview["preview_id"],
        business_reviewed=True, confirmed=True,
        case_id=v1_case["id"],
        answer_format="scalar",
    )
    assert "scoring_version" not in confirmed
    assert confirmed["ordered"] is False
    assert confirmed["tolerance"] == DEFAULT_TOLERANCE
    assert confirmed["revision"] == 2

    # 2) Existing V2 case with legacy delayed preview STILL requires explicit expected_revision
    v2_case = _write_disk_case(store, did, {**confirmed, "id": uuid4().hex, "scoring_version": 2})
    p_v2 = store.preview(did, "统计总金额", "SELECT SUM(amount) AS total FROM metrics")
    with pytest.raises(DatasetStale, match="版本"):
        store.confirm_case(did, p_v2["preview_id"], business_reviewed=True, confirmed=True, case_id=v2_case["id"], answer_format="scalar")
    v2_confirmed = store.confirm_case(did, p_v2["preview_id"], business_reviewed=True, confirmed=True, case_id=v2_case["id"],
                                     expected_revision=v2_case["revision"], answer_format="scalar")
    assert v2_confirmed["scoring_version"] == 2

    # 3) Concurrent modification after legacy preview must conflict (cannot overwrite)
    v1_concurrent = _seed_v1_case(store, did, with_revision=True)
    p_before_mod = store.preview(did, "统计总金额", "SELECT SUM(amount) AS total FROM metrics")
    store.update_case(did, v1_concurrent["id"], {"category": "并发修改"})
    with pytest.raises(DatasetStale):
        store.confirm_case(
            did,
            p_before_mod["preview_id"],
            business_reviewed=True, confirmed=True,
            case_id=v1_concurrent["id"],
            answer_format="scalar",
        )

    # 4) Concurrent deletion after legacy preview must conflict
    v1_del = _seed_v1_case(store, did, with_revision=True)
    p_before_del = store.preview(did, "统计总金额", "SELECT SUM(amount) AS total FROM metrics")
    store.delete_case(did, v1_del["id"])
    with pytest.raises(DatasetStale):
        store.confirm_case(
            did,
            p_before_del["preview_id"],
            business_reviewed=True, confirmed=True,
            case_id=v1_del["id"],
            answer_format="scalar",
        )


# ============================================================================
# 5. Historical reports must NEVER recompute summary or mutate disk files
# ============================================================================


@pytest.mark.parametrize(
    ("raw_summary", "expected_summary", "expected_missing"),
    [
        ("__OMIT__", {}, True),
        (None, {}, True),
        ({}, {}, True),
        (["invalid"], {}, True),
        ("invalid", {}, True),
        ({"overall": {"passed": 1, "total": 2, "rate": 0.5}}, {"overall": {"passed": 1, "total": 2, "rate": 0.5}}, False),
        (
            {
                "overall": {"passed": 1, "total": 1, "rate": 1.0},
                "execution_success": {"passed": 1, "total": 1, "rate": 1.0},
                "execution_accuracy": {"passed": 1, "total": 1, "rate": 1.0},
                "answer_accuracy": {"passed": 1, "total": 1, "rate": 1.0},
                "repair_within_budget": {"passed": 1, "total": 1, "rate": 1.0},
                "errors": 0,
                "mean_duration_ms": 12.5,
            },
            {
                "overall": {"passed": 1, "total": 1, "rate": 1.0},
                "execution_success": {"passed": 1, "total": 1, "rate": 1.0},
                "execution_accuracy": {"passed": 1, "total": 1, "rate": 1.0},
                "answer_accuracy": {"passed": 1, "total": 1, "rate": 1.0},
                "repair_within_budget": {"passed": 1, "total": 1, "rate": 1.0},
                "errors": 0,
                "mean_duration_ms": 12.5,
            },
            False,
        ),
    ],
)
def test_historical_reports_never_call_summarize_and_preserve_files(
    tmp_path: Path, monkeypatch, raw_summary, expected_summary, expected_missing
):
    reports_dir = tmp_path / "evaluation_reports"
    run_id = uuid4().hex
    run_dir = reports_dir / run_id
    run_dir.mkdir(parents=True)

    model_entry = {
        "model": "legacy-model",
        "cases": [
            {
                "id": "c1",
                "category": "旧题",
                "question": "旧问题",
                "status": "passed",
                "passed": True,
                "scored": True,
                "executed": True,
                "execution_accuracy": True,
                "answer_accuracy": True,
                "duration_ms": 10.0,
            }
        ],
    }
    if raw_summary != "__OMIT__":
        model_entry["summary"] = raw_summary

    legacy_report = {
        "run_id": run_id,
        "mode": "live",
        "status": "completed",
        "phase": "finished",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "dataset": "旧测试集",
        "dataset_id": uuid4().hex,
        "source_id": uuid4().hex,
        "source_name": "旧数据源",
        "case_ids": ["c1"],
        "models": [model_entry],
        "safety": [],
        # Intentionally omit metrics_version, scoring_version, scoring_versions
    }
    json_path = run_dir / "latest.json"
    md_path = run_dir / "latest.md"
    json_path.write_text(json.dumps(legacy_report, ensure_ascii=False), encoding="utf-8")
    md_path.write_text("# Old Report\n", encoding="utf-8")
    (reports_dir / "latest.json").write_text(json.dumps({"run_id": run_id}), encoding="utf-8")

    json_sha_before = hashlib.sha256(json_path.read_bytes()).hexdigest()
    md_sha_before = hashlib.sha256(md_path.read_bytes()).hexdigest()

    def forbid_summarize(*args, **kwargs):
        raise AssertionError("Historical report read must NEVER call summarize()")

    monkeypatch.setattr(jobs_module, "summarize", forbid_summarize)

    # _restore() runs during __init__
    jobs = EvaluationJobs(reports_dir, runner=None, safety_runner=_safe_attack_runner())
    snap = jobs.snapshot()
    loaded = jobs.load_report(run_id)
    hist = jobs.history()

    for view in (snap, loaded):
        assert view["id"] == run_id
        assert view["scoring_version"] is None
        assert view["scoring_versions"] is None
        assert view["metrics_version"] == 1
        assert view["models"][0]["summary"] == expected_summary
        assert view["models"][0].get("summary_missing", False) is expected_missing

    assert len(hist) == 1
    assert hist[0]["scoring_version"] is None
    assert hist[0]["scoring_versions"] is None
    assert hist[0]["models"][0]["summary"] == expected_summary
    assert hist[0]["models"][0].get("summary_missing", False) is expected_missing

    # Disk files strictly untouched
    assert hashlib.sha256(json_path.read_bytes()).hexdigest() == json_sha_before
    assert hashlib.sha256(md_path.read_bytes()).hexdigest() == md_sha_before


def test_terminal_unsaved_job_never_recomputes_summary(tmp_path: Path, monkeypatch):
    jobs = EvaluationJobs(tmp_path / "reports", runner=None, safety_runner=_safe_attack_runner())

    def forbid_summarize(*args, **kwargs):
        raise AssertionError("Terminal unsaved job must NEVER call summarize()")

    monkeypatch.setattr(jobs_module, "summarize", forbid_summarize)

    job_without_summary = {
        "run_id": uuid4().hex,
        "mode": "live",
        "status": "failed",
        "phase": "finished",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "models": [{"model": "m1", "cases": [{"id": "c1", "status": "passed", "passed": True}]}],
        "safety": [],
    }
    snap_missing = jobs._snapshot_from_job(job_without_summary, saved=False)
    assert snap_missing["models"][0]["summary"] == {}
    assert snap_missing["models"][0]["summary_missing"] is True

    existing_summary = {"overall": {"passed": 1, "total": 1, "rate": 1.0}}
    job_with_summary = {
        **job_without_summary,
        "models": [{"model": "m1", "summary": existing_summary, "cases": []}],
    }
    snap_kept = jobs._snapshot_from_job(job_with_summary, saved=False)
    assert snap_kept["models"][0]["summary"] == existing_summary
    assert snap_kept["models"][0].get("summary_missing", False) is False


# ============================================================================
# 6. Scoring version propagation across live/mixed/history/JSON/Markdown
# ============================================================================


def test_mixed_versions_and_exploratory_scoring_propagate_end_to_end(tmp_path: Path):
    _, source, store, did = _make_env(tmp_path)
    v1_case = _seed_v1_case(store, did)
    exp_case = _seed_exploratory_case(store, did)
    check = {"id": uuid4().hex, "label": "原分类", "sql": "SELECT category, SUM(amount) AS total FROM metrics GROUP BY category"}
    p_v3 = store.preview(did, "统计分类", checks=[check], answer_format="table", ordered=False, tolerance=0)
    v3_case = store.confirm_case(did, p_v3["preview_id"], business_reviewed=True, confirmed=True)
    v2_case = _write_disk_case(store, did, {**v3_case, "id": uuid4().hex, "scoring_version": 2})

    dataset, source_path, cases = store.prepare_run(did, [v1_case["id"], v2_case["id"], v3_case["id"], exp_case["id"]])
    version_counts = {"v1": 1, "v2": 1, "v3": 1, "unscored": 1}

    async def model_runner(prompt, db_path, settings, **kwargs):
        if "总金额" in prompt:
            return {
                "answer": "35",
                "query_results": [{"status": "success", "columns": ["total"], "rows": [[35]], "truncated": False}],
            }
        if "分类" in prompt:
            return {
                "answer": "| category | total |\n|---|---|\n| A | 15 |\n| B | 20 |",
                "query_results": [
                    {"status": "success", "columns": ["category", "total"], "rows": [["A", 15], ["B", 20]], "truncated": False}
                ],
            }
        return {"answer": "含一张表", "query_results": []}

    reports_dir = tmp_path / "evaluation_reports"
    jobs = EvaluationJobs(reports_dir, runner=model_runner, safety_runner=_safe_attack_runner())
    # Run with 2 models to verify scoring_versions counts CASES (not models * cases)
    initial = jobs.start(
        "live",
        [("Model-A", object()), ("Model-B", object())],
        cases,
        dataset=dataset,
        source_path=source_path,
    )
    assert initial["scoring_version"] == "mixed"
    assert initial["scoring_versions"] == version_counts

    jobs._worker.join(timeout=15)
    assert not jobs._worker.is_alive()

    snap = jobs.snapshot()
    run_id = snap["id"]
    assert snap["status"] == "completed"
    assert snap["scoring_version"] == "mixed"
    assert snap["scoring_versions"] == version_counts
    assert snap["metrics_version"] == 3
    assert snap["models"][0]["summary"]["overall"] == {"passed": 3, "total": 3, "rate": 1}

    # Per-case brief list carries exact scoring_version (1, 2, None for exploratory)
    brief_versions = {c["id"]: c["scoring_version"] for c in snap["models"][0]["cases"]}
    assert brief_versions == {v1_case["id"]: 1, v2_case["id"]: 2, v3_case["id"]: 3, exp_case["id"]: None}

    # History list & detail
    hist = jobs.history()
    assert hist[0]["scoring_version"] == "mixed"
    assert hist[0]["scoring_versions"] == version_counts
    loaded = jobs.load_report(run_id)
    assert loaded["scoring_version"] == "mixed"
    assert loaded["scoring_versions"] == version_counts
    assert {c["id"]: c["scoring_version"] for c in loaded["models"][1]["cases"]} == brief_versions

    # Per-case detail endpoint
    assert jobs.detail(run_id, 0, v1_case["id"])["scoring_version"] == 1
    assert jobs.detail(run_id, 0, v2_case["id"])["scoring_version"] == 2
    assert jobs.detail(run_id, 0, exp_case["id"])["scoring_version"] is None

    # Persisted JSON & Markdown reports
    raw_json = json.loads((reports_dir / run_id / "latest.json").read_text(encoding="utf-8"))
    assert raw_json["scoring_version"] == "mixed"
    assert raw_json["scoring_versions"] == version_counts

    md_text = (reports_dir / run_id / "latest.md").read_text(encoding="utf-8")
    assert "统计口径版本：v3" in md_text
    assert "评分规则版本：混合（V1：1 题，V2：1 题，V3：1 题，探索题：1 题）" in md_text
    assert "| 评分版本 |" in md_text
    # Check each case row displays v1, v2, and N/A for exploratory
    for line in md_text.splitlines():
        if v1_case["id"] in line:
            assert "| v1 |" in line
        if v2_case["id"] in line:
            assert "| v2 |" in line
        if v3_case["id"] in line:
            assert "| v3 | 表格 | 否 | 0.0 |" in line
        if exp_case["id"] in line:
            assert "| N/A |" in line

    paths = [reports_dir / run_id / name for name in ("latest.json", "latest.md")]
    original_bytes = [path.read_bytes() for path in paths]
    store.update_case(did, v3_case["id"], {"labels": {check["id"]: "新分类"}}, expected_revision=v3_case["revision"])
    assert store.delete(did)
    reopened = EvaluationJobs(reports_dir, runner=None, safety_runner=None)
    detail = reopened.detail(run_id, 0, v3_case["id"])
    assert (detail["scoring_version"], detail["answer_format"], detail["ordered"], detail["tolerance"]) == (3, "table", False, 0)
    assert detail["reference_checks"][0]["label"] == "原分类"
    assert detail["passed"] is True
    assert [path.read_bytes() for path in paths] == original_bytes
