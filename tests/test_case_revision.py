from copy import deepcopy
from uuid import uuid4

import pytest

from datalens.evaluation.datasets import (
    PREVIEW_TTL_SECONDS,
    DatasetStale,
    EvaluationDatasetError,
    EvaluationDatasetStore,
    ReferencePreviewExpired,
)
from datalens.sources import SourceStore


QUESTION = "统计记录数"
SQL = "SELECT COUNT(*) AS total FROM metrics"
CHECKS = [
    {"id": "a" * 32, "label": "记录数", "purpose": "计算全部记录", "sql": SQL},
    {"id": "b" * 32, "label": "最大金额", "purpose": "取最大金额", "sql": "SELECT MAX(amount) AS maximum FROM metrics"},
]


def _seed_legacy_v1_case(store, dataset_id, *, revision=1):
    dataset = store._read(dataset_id)
    case = {
        "id": uuid4().hex,
        "question": QUESTION,
        "category": "自定义",
        "reference_sql": SQL,
        "expected_result": {
            "status": "success",
            "columns": ["total"],
            "rows": [[2]],
            "truncated": False,
        },
        "answer_format": "table",
        "ordered": False,
        "tolerance": 1e-6,
        "confirmed_at": "2026-12-01T00:00:00+00:00",
        "needs_confirmation": False,
    }
    if revision is not None:
        case["revision"] = revision
    dataset["cases"].append(case)
    store._write(dataset)
    return case


@pytest.fixture
def dataset(tmp_path):
    sources = SourceStore(tmp_path / "sources")
    source = sources.import_file("metrics.csv", b"amount\n10\n20\n", name="Metrics")
    store = EvaluationDatasetStore(tmp_path / "evaluation_sets", sources)
    return store, store.create(source["id"], "参考题")["id"]


def test_revision_guards_mutations_and_legacy_edit_previews(dataset):
    store, dataset_id = dataset
    case = _seed_legacy_v1_case(store, dataset_id, revision=1)
    case_id = case["id"]
    assert case["revision"] == 1
    assert "scoring_version" not in case

    saved = store._read(dataset_id)
    saved["cases"][0].pop("revision")
    store._write(saved)
    assert store.get(dataset_id)["cases"][0]["revision"] == 0

    edit = store.preview(dataset_id, QUESTION, SQL, case_id=case_id)
    legacy_edit = store.preview(dataset_id, QUESTION, SQL)
    updated = store.update_case(dataset_id, case_id, {"category": "新分类"}, expected_revision=0)
    assert updated["revision"] == 1
    assert "scoring_version" not in updated
    for preview in (edit, legacy_edit):
        with pytest.raises(DatasetStale):
            store.confirm_case(dataset_id, preview["preview_id"], business_reviewed=True, confirmed=True, case_id=case_id)
        with pytest.raises(DatasetStale):
            store.confirm_case(dataset_id, preview["preview_id"], business_reviewed=True, confirmed=True, case_id=case_id, expected_revision=1)
    with pytest.raises(DatasetStale):
        store.preview(dataset_id, QUESTION, SQL, case_id=case_id, expected_revision=0)
    with pytest.raises(DatasetStale):
        store.update_case(dataset_id, case_id, {"category": "另一个分类"}, expected_revision=0)
    with pytest.raises(DatasetStale):
        store.delete_case(dataset_id, case_id, expected_revision=0)
    assert store.get(dataset_id)["cases"] == [updated]

    edit = store.preview(dataset_id, QUESTION, SQL, case_id=case_id, expected_revision=1)
    with pytest.raises(DatasetStale):
        store.confirm_case(dataset_id, edit["preview_id"], business_reviewed=True, confirmed=True, case_id=case_id, expected_revision=0)
    updated = store.confirm_case(dataset_id, edit["preview_id"], business_reviewed=True, confirmed=True, case_id=case_id, expected_revision=1)
    assert updated["revision"] == 2
    assert "scoring_version" not in updated
    edit = store.preview(dataset_id, QUESTION, SQL, case_id=case_id, expected_revision=2)
    assert store.delete_case(dataset_id, case_id, expected_revision=2)
    with pytest.raises(DatasetStale):
        store.confirm_case(dataset_id, edit["preview_id"], business_reviewed=True, confirmed=True, case_id=case_id, expected_revision=2)


def test_expired_reference_preview_requires_fresh_confirmation(dataset):
    store, dataset_id = dataset
    preview = store.preview(dataset_id, QUESTION, SQL, ordered=False)
    store._previews[preview["preview_id"]]["created_at"] -= PREVIEW_TTL_SECONDS + 1
    with pytest.raises(ReferencePreviewExpired):
        store.confirm_case(dataset_id, preview["preview_id"], business_reviewed=True, confirmed=True)
    assert store.get(dataset_id)["cases"] == []


def test_v2_case_requires_revision_for_preview_confirmation_update_and_delete(dataset):
    store, dataset_id = dataset
    original = store.preview(dataset_id, QUESTION, SQL, ordered=False)
    case = store.confirm_case(dataset_id, original["preview_id"], business_reviewed=True, confirmed=True)
    case_id, revision = case["id"], case["revision"]
    draft_id = "d" * 32
    pending = store.preview(
        dataset_id, QUESTION, SQL, case_id=case_id, expected_revision=revision,
        ordered=False, draft_id=draft_id,
    )

    with pytest.raises(DatasetStale, match="版本"):
        store.preview(dataset_id, QUESTION, SQL, case_id=case_id, ordered=False, draft_id=draft_id)
    with pytest.raises(DatasetStale, match="版本"):
        store.preview(dataset_id, QUESTION, SQL, case_id=case_id)
    with pytest.raises(DatasetStale, match="版本"):
        store.confirm_case(dataset_id, pending["preview_id"], business_reviewed=True, confirmed=True, case_id=case_id, draft_id=draft_id)

    saved = store.confirm_case(
        dataset_id, pending["preview_id"], business_reviewed=True, confirmed=True, case_id=case_id, draft_id=draft_id,
        expected_revision=revision,
    )
    stale_preview = store.preview(
        dataset_id, QUESTION, SQL, case_id=case_id, expected_revision=saved["revision"], ordered=False,
    )
    newer = store.update_case(dataset_id, case_id, {"category": "先保存的分类"}, expected_revision=saved["revision"])

    for options in ({}, {"expected_revision": revision}):
        with pytest.raises(DatasetStale, match="版本"):
            store.update_case(dataset_id, case_id, {"category": "旧窗口的更改"}, **options)
        with pytest.raises(DatasetStale, match="版本"):
            store.delete_case(dataset_id, case_id, **options)
    with pytest.raises(DatasetStale, match="版本"):
        store.confirm_case(
            dataset_id, stale_preview["preview_id"], business_reviewed=True, confirmed=True, case_id=case_id,
            expected_revision=newer["revision"],
        )
    assert store.get(dataset_id)["cases"] == [newer]


def test_v2_upgrade_requires_revision_but_legacy_case_mutation_still_accepts_no_revision(dataset):
    store, dataset_id = dataset
    legacy = _seed_legacy_v1_case(store, dataset_id, revision=1)
    case_id = legacy["id"]
    updated = store.update_case(dataset_id, case_id, {"category": "旧版分类"})
    assert "scoring_version" not in updated
    with pytest.raises(DatasetStale, match="版本"):
        store.preview(dataset_id, QUESTION, SQL, case_id=case_id, ordered=False)
    upgrade = store.preview(
        dataset_id, QUESTION, SQL, case_id=case_id, ordered=False, expected_revision=updated["revision"],
    )
    with pytest.raises(DatasetStale, match="版本"):
        store.confirm_case(dataset_id, upgrade["preview_id"], business_reviewed=True, confirmed=True, case_id=case_id)
    assert store.get(dataset_id)["cases"] == [updated]
    assert store.delete_case(dataset_id, case_id)


def test_new_scoring_preview_binds_format_order_and_tolerance(dataset):
    store, dataset_id = dataset
    assert store.get(dataset_id)["reference_rules_version"] == 2
    sql = "SELECT " + ", ".join(f"{n} AS column_{n}" for n in range(1, 21))
    preview = store.preview(dataset_id, QUESTION, sql, answer_format="auto", ordered=True, tolerance=0)
    assert preview["answer_format"] == "table"
    for options in ({"ordered": False}, {"tolerance": 1e-6}, {"answer_format": "scalar"}):
        with pytest.raises(EvaluationDatasetError, match="重新预览"):
            store.confirm_case(dataset_id, preview["preview_id"], business_reviewed=True, confirmed=True, **options)
    assert store.get(dataset_id)["cases"] == []

    preview["expected_result"]["rows"][0][0] = "changed"
    case = store.confirm_case(dataset_id, preview["preview_id"], business_reviewed=True, confirmed=True)
    assert case["scoring_version"] == 3
    assert case["ordered"] is True
    assert case["tolerance"] == 0
    assert len(case["expected_result"]["columns"]) == 20
    assert case["expected_result"]["rows"][0][0] == 1
    assert "reference_checks" not in case

    single = store.preview(dataset_id, QUESTION, SQL, answer_format="auto", tolerance=0)
    assert single["answer_format"] == "scalar"
    with pytest.raises(EvaluationDatasetError, match="重新预览"):
        store.confirm_case(dataset_id, single["preview_id"], business_reviewed=True, confirmed=True, case_id=case["id"])
    assert store.confirm_case(dataset_id, single["preview_id"], business_reviewed=True, confirmed=True)["answer_format"] == "scalar"


@pytest.mark.parametrize("columns", ["1 AS total, 2 AS ' Total '", "1 AS ''"])
@pytest.mark.parametrize("as_check", [False, True])
def test_v2_requires_unique_named_columns(dataset, columns, as_check):
    store, dataset_id = dataset
    sql = "SELECT " + columns
    spec = {"checks": [{**CHECKS[0], "sql": sql}]} if as_check else {"reference_sql": sql}
    preview = store.preview(dataset_id, QUESTION, answer_format="table", ordered=False, **spec)
    assert not preview["ready"]
    assert preview["preview_id"] is None
    assert "列" in (preview["checks"][0]["error"] if as_check else preview["reason"])


def test_check_display_labels_preserve_purpose_and_confirmed_result(dataset):
    store, dataset_id = dataset
    preview = store.preview(dataset_id, QUESTION, checks=deepcopy(CHECKS), ordered=False)
    assert [part["purpose"] for part in preview["checks"]] == [part["purpose"] for part in CHECKS]
    confirmed = store.confirm_case(dataset_id, preview["preview_id"], business_reviewed=True, confirmed=True)
    revision = confirmed["revision"]
    offsets = {"answer_format": "scalar", "ordered": True, "tolerance": 0}
    for field, value in offsets.items():
        with pytest.raises(EvaluationDatasetError, match="重新预览"):
            store.update_case(dataset_id, confirmed["id"], {field: value}, expected_revision=revision)
    for labels in ({CHECKS[1]["id"]: "  记录数  "}, {CHECKS[1]["id"]: ""}, {"0" * 32: "不存在"}):
        with pytest.raises(EvaluationDatasetError):
            store.update_case(dataset_id, confirmed["id"], {"labels": labels}, expected_revision=revision)
    assert store.get(dataset_id)["cases"] == [confirmed]

    labeled = store.update_case(
        dataset_id, confirmed["id"], {"labels": {CHECKS[0]["id"]: "全部记录数"}}, expected_revision=revision,
    )
    expected = deepcopy(confirmed)
    expected["reference_checks"][0]["label"] = "全部记录数"
    expected["revision"] += 1
    assert labeled == expected
    assert store.get(dataset_id)["cases"] == [expected]

    too_long = [{**CHECKS[0], "purpose": "字" * 241}]
    with pytest.raises(EvaluationDatasetError, match="240"):
        store.preview(dataset_id, QUESTION, checks=too_long)

    preview = store.preview(
        dataset_id, QUESTION, SQL, case_id=confirmed["id"], ordered=True, tolerance=0,
        expected_revision=labeled["revision"],
    )
    reconfirmed = store.confirm_case(
        dataset_id, preview["preview_id"], business_reviewed=True, confirmed=True, case_id=confirmed["id"], expected_revision=labeled["revision"],
    )
    assert reconfirmed["revision"] == labeled["revision"] + 1
    assert reconfirmed["scoring_version"] == 3
    assert reconfirmed["ordered"] is True and reconfirmed["tolerance"] == 0
    assert "reference_checks" not in reconfirmed
