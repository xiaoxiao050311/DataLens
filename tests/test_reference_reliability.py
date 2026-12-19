"""Reference confirmation contracts exercised with a disposable source and Stub models."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import sqlite3
from threading import Event
from types import SimpleNamespace

import pytest
import httpx
from fastapi.testclient import TestClient

from datalens import web
from datalens.evaluation import evaluate_case, reference_generation
from datalens.evaluation.datasets import EvaluationDatasetStore, execute_reference_sql
from datalens.sources import SourceStore


@pytest.fixture
def dataset(tmp_path):
    sources = SourceStore(tmp_path / "sources")
    src = sources.import_file(
        "orders.csv",
        b"customer,amount,paid_amount,created_at,status\n"
        b"A,100,70,2025-01-01 09:00:00,completed\n"
        b"A,120,,2025-01-31 23:30:00,pending\n"
        b"B,80,80,2025-02-01 00:00:00,completed\n"
        b",,0,2025-01-15 10:00:00,cancelled\n",
        name="Synthetic",
    )
    store = EvaluationDatasetStore(tmp_path / "evaluation_sets", sources)
    did = store.create(src["id"], "Synthetic")["id"]
    return store, did, sources.resolve(src["id"])[0]


def provider(sql, columns=("metric",), groups=(), checks=None):
    planned = checks or [{"label": "指标", "sql": sql, "contract": {
        "columns": list(columns), "group_by": list(groups), "population": "以题意为准", "metrics": list(columns),
    }}]

    async def model(stage, payload, _settings):
        if stage == "compose":
            return {"checks": planned}
        assert stage == "crosscheck"
        return {"coverage": True, "checks": [
            {"ref": item["ref"], "sql": p["sql"]} for item, p in zip(payload["checks"], planned)
        ]}

    return model


def app_client(monkeypatch, root, model):
    monkeypatch.setattr(web, "default_reference_model", model)
    return TestClient(web.create_app(root / "history.db"), base_url="http://127.0.0.1")


def api(did):
    return f"/api/evaluation/datasets/{did}/cases"


def suggest(client, did, question, draft="a" * 32, **options):
    return client.post(api(did) + "/suggest-sql", json={
        "question": question, "draft_id": draft, "answer_format": "table", **options,
    })


def confirm(client, did, preview, draft="a" * 32, **options):
    return client.post(api(did) + "/confirm", json={
        "preview_id": preview["preview_id"], "draft_id": draft, "confirmed": True, **options,
    })


def test_count_conflict_cannot_enter_v3_scoring(dataset, tmp_path, monkeypatch):
    store, did, db = dataset
    question = "统计 orders 表所有订单条数，包括未填写金额的订单"
    wrong = "SELECT COUNT(amount) AS metric FROM orders"
    with app_client(monkeypatch, tmp_path, provider(wrong)) as client:
        p = suggest(client, did, question).json()["preview"]
        if p["preview_id"]:
            bad = confirm(client, did, p, business_reviewed=True)
            if bad.is_success:
                async def correct_runner(_):
                    correct = execute_reference_sql(db, "SELECT COUNT(*) AS metric FROM orders")
                    return {"answer": "|metric|\n|---|\n|4|", "query_results": [correct]}
                saved = bad.json()["case"]
                assert asyncio.run(evaluate_case(saved, db, correct_runner))["passed"], (
                    "A wrong saved count rejected the correct business answer"
                )
            assert not bad.is_success
        assert p["reference_review"]["semantic_status"] == "conflict"
        # A direct manual preview must reach the same rule.
        manual = client.post(api(did) + "/preview", json={
            "question": question, "reference_sql": wrong, "answer_format": "table",
        }).json()["preview"]
        assert manual["preview_id"] is None
    with app_client(monkeypatch, tmp_path, provider("SELECT COUNT(*) AS metric FROM orders")) as client:
        p = suggest(client, did, question).json()["preview"]
        assert p["reference_review"]["semantic_status"] == "verified"
        saved = confirm(client, did, p).json()["case"]
        for sql, number, passed in [("COUNT(*)", 4, True), ("COUNT(amount)", 3, False)]:
            async def runner(_):
                actual = execute_reference_sql(db, f"SELECT {sql} AS metric FROM orders")
                return {"answer": f"|metric|\n|---|\n|{number}|", "query_results": [actual]}
            assert asyncio.run(evaluate_case(saved, db, runner))["passed"] is passed
    assert len(store.get(did)["cases"]) == 1


@pytest.mark.parametrize(("question", "sql", "columns", "groups", "planned", "state"), [
    ("统计填写了客户名的不同客户数，NULL 和空字符串不计算",
     "SELECT COUNT(DISTINCT customer) AS metric FROM orders", ("metric",), (), None, "pending"),
    ("计算原金额 amount 合计，不含 NULL",
     "SELECT SUM(paid_amount) AS metric FROM orders", ("metric",), (), None, "pending"),
    ("按关联记录计每端一次，不能重复聚合",
     "SELECT SUM(a.amount) AS metric FROM orders a JOIN orders b ON a.customer=b.customer", ("metric",), (), None, "pending"),
    ("统计1月整月全部时刻的订单数",
     "SELECT COUNT(*) AS metric FROM orders WHERE created_at BETWEEN '2025-01-01' AND '2025-01-31'", ("metric",), (), None, "pending"),
    ("以所有订单为分母，完成率用小数表示",
     "SELECT SUM(status='completed')/COUNT(*) AS metric FROM orders", ("metric",), (), None, "pending"),
    ("取金额最高的前两笔，金额降序",
     "SELECT amount AS metric FROM orders ORDER BY amount DESC", ("metric",), (), None, "conflict"),
    ("按每个状态分别给出订单条数",
     "SELECT '全部' AS status, COUNT(*) AS metric FROM orders", ("status","metric"), ("status",), None, "pending"),
    ("在一份结果同时给出全部订单的原金额总和与平均金额",
     "SELECT SUM(amount) AS metric FROM orders", ("metric",), (), None, "conflict"),
    ("统计订单金额合计和最高金额，分别展示", "", (), (), [
        {"label": name, "sql": "SELECT SUM(amount) AS metric FROM orders", "contract": {
            "columns": ["metric"], "group_by": [], "population": "全部订单", "metrics": [name]}}
        for name in ("合计", "最高")], "conflict"),
    ("按状态统计全部订单条数，只返回订单数至少为2的状态",
     "SELECT status, COUNT(*) AS metric FROM orders WHERE amount>0 GROUP BY status HAVING COUNT(*) >= 2",
     ("status","metric"), ("status",), None, "pending"),
], ids=("E02", "E03", "E04", "E05", "E06", "E07", "E08", "E09", "E10", "E26"))
def test_model_agreement_alone_cannot_authorize_confirmation(dataset, tmp_path, monkeypatch,
                                                              question, sql, columns, groups, planned, state):
    store, did, _ = dataset
    with app_client(monkeypatch, tmp_path, provider(sql, columns, groups, planned)) as client:
        result = suggest(client, did, question)
        assert result.is_success, result.text
        p = result.json()["preview"]
        if p["preview_id"]:
            assert confirm(client, did, p, keep_duplicate_checks=True).status_code == 400
        assert p["reference_review"]["semantic_status"] == state
        assert p["confirmation_eligible"] is False
        if p["reference_review"]["semantic_status"] == "pending":
            assert p["preview_id"]
            saved = confirm(client, did, p, business_reviewed=True, keep_duplicate_checks=True).json()["case"]
            assert saved["reference_review"]["human_reviewed"] is True
            assert saved["reference_review"]["semantic_status"] == "pending"
        else:
            assert p["preview_id"] is None
            assert not store.get(did)["cases"]


def test_comparison_inherits_exact_tolerance_on_regeneration(dataset, tmp_path, monkeypatch):
    store, did, _ = dataset
    p = store.preview(did, "校准小数", "SELECT 1.0 AS metric", answer_format="table", ordered=True, tolerance=0)
    acknowledged = {"business_reviewed": True} if "reference_review" in p else {}
    old = store.confirm_case(did, p["preview_id"], confirmed=True, **acknowledged)
    model = provider("SELECT 1.0000001 AS metric")

    async def disagree(stage, payload, settings):
        if stage == "compose":
            return await model(stage, payload, settings)
        sql = "SELECT 1.0 AS metric" if stage == "crosscheck" else "SELECT 2.0 AS metric"
        return {"coverage": True, "checks": [{"ref": "r1", "sql": sql}]}

    with app_client(monkeypatch, tmp_path, disagree) as client:
        response = suggest(client, did, "校准小数", case_id=old["id"], expected_revision=old["revision"])
        assert response.is_success, response.text
        p = response.json()["preview"]
        assert p["preview_id"] is None
        assert p["effective_config"]["tolerance"] == 0
        assert p["effective_config"]["ordered"] is True
        override = suggest(client, did, "校准小数", case_id=old["id"], expected_revision=old["revision"],
                           tolerance=0.1, ordered=False).json()["preview"]
        assert override["preview_id"]
        edit = {"case_id": old["id"], "expected_revision": old["revision"]}
        assert confirm(client, did, override, **edit, tolerance=0, business_reviewed=True).status_code == 400
        updated = confirm(client, did, override, **edit, business_reviewed=True).json()["case"]
        assert (updated["tolerance"], updated["ordered"]) == (0.1, False)


@pytest.mark.parametrize("manual", [False, True])
def test_late_generation_cannot_replace_newest_ticket(dataset, tmp_path, monkeypatch, manual):
    _, did, _ = dataset
    entered, release = Event(), Event()

    async def model(stage, payload, settings):
        older = "旧请求" in payload["question"]
        if older and stage == "compose":
            entered.set()
            assert await asyncio.to_thread(release.wait, 8)
        return await provider(f"SELECT {1 if older else 2} AS metric")(stage, payload, settings)

    with app_client(monkeypatch, tmp_path, model) as client, ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(suggest, client, did, "旧请求校准值")
        try:
            assert entered.wait(5)
            response = (client.post(api(did) + "/preview", json={
                "question": "新请求校准值", "draft_id": "a" * 32, "reference_sql": "SELECT 2 AS metric",
            }) if manual else suggest(client, did, "新请求校准值"))
            newer = response.json()["preview"]
        finally:
            release.set()
        old = pending.result(timeout=10)
        assert confirm(client, did, newer, business_reviewed=True).is_success
        assert old.status_code == 409 or not old.json()["preview"]["preview_id"]


def test_cancelling_superseded_generation_keeps_latest_manual_ticket(dataset, tmp_path, monkeypatch, caplog):
    _, did, _ = dataset

    async def scenario():
        entered = asyncio.Event()
        released = asyncio.Event()

        async def held_model(*_):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                released.set()

        monkeypatch.setattr(web, "default_reference_model", held_model)
        app = web.create_app(tmp_path / "history.db")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://127.0.0.1") as client:
            path = api(did)
            draft = {"question": "核对指标", "draft_id": "a" * 32, "answer_format": "table"}
            old = asyncio.create_task(client.post(path + "/suggest-sql", json=draft))
            try:
                await asyncio.wait_for(entered.wait(), 5)
                latest = await client.post(path + "/preview", json={**draft, "reference_sql": "SELECT 2 AS metric"})
                assert latest.is_success
            finally:
                old.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await old
                assert released.is_set()
            saved = await client.post(path + "/confirm", json={
                "preview_id": latest.json()["preview"]["preview_id"], "draft_id": draft["draft_id"],
                "confirmed": True, "business_reviewed": True,
            })
            assert saved.is_success
            assert saved.json()["case"]["expected_result"]["rows"] == [[2]]

    with caplog.at_level("INFO", logger=web.__name__):
        asyncio.run(scenario())
    assert "reference_generation_cancelled" in caplog.messages


def test_partial_candidate_survives_invalid_crosscheck(dataset, tmp_path, monkeypatch):
    _, did, _ = dataset
    async def model(stage, payload, settings):
        if stage == "compose":
            return await provider("SELECT SUM(amount) AS metric FROM orders")(stage, payload, settings)
        raise reference_generation.ReferenceFormatError('{"checks":')

    with app_client(monkeypatch, tmp_path, model) as client:
        r = suggest(client, did, "核对金额")
        assert r.is_success, r.text
        data = r.json()
        assert data["checks"][0]["sql"] == "SELECT SUM(amount) AS metric FROM orders"
        assert data["preview"]["checks"][0]["expected_result"]["rows"] == [[300.0]]
        assert data["reference_failure"]["code"] == "model_format"
        assert not data["preview"]["preview_id"]


def test_native_token_limit_rejects_complete_looking_json(monkeypatch):
    from datalens.openai_compat import IncompleteModelResponse

    def create(**_):
        return SimpleNamespace(stop_reason="max_tokens", content=[
            SimpleNamespace(type="text", text='{"checks": []}'),
        ])

    monkeypatch.setattr(reference_generation, "create_llm_client",
                        lambda *_, **__: SimpleNamespace(messages=SimpleNamespace(create=create)))
    with pytest.raises(IncompleteModelResponse):
        asyncio.run(reference_generation.reference_model("compose", {}, SimpleNamespace(model="stub")))


@pytest.mark.parametrize(("failure", "status", "code"), [
    (ConnectionError("private provider detail"), 502, "model_connection"),
    (reference_generation.IncompleteModelResponse("length"), 422, "model_incomplete"),
    (TimeoutError(), 504, None),
])
def test_failed_generation_has_no_ticket_and_safe_category(dataset, tmp_path, monkeypatch, failure, status, code):
    store, did, _ = dataset

    async def model(*_):
        raise failure

    with app_client(monkeypatch, tmp_path, model) as client:
        r = suggest(client, did, "统计资料")
        assert r.status_code == status
        assert "private provider detail" not in r.text
        assert "preview_id" not in r.json()
        if code:
            assert r.json()["reference_failure"]["code"] == code
        assert not store.get(did)["cases"]


def test_empty_output_is_retried_once_before_independent_proof(dataset, tmp_path, monkeypatch):
    _, did, _ = dataset
    calls = []
    complete = provider("SELECT COUNT(*) AS metric FROM orders")

    async def model(stage, payload, settings):
        calls.append(stage)
        if len(calls) == 1:
            raise reference_generation.ReferenceFormatError("")
        return await complete(stage, payload, settings)

    with app_client(monkeypatch, tmp_path, model) as client:
        r = suggest(client, did, "统计 orders 表所有订单条数")
        assert r.json()["preview"]["reference_review"]["semantic_status"] == "verified"
    assert calls == ["compose", "compose", "crosscheck"]


def test_malformed_format_repair_cannot_exchange_sql_ownership():
    a, b = "SELECT 1 AS metric", "SELECT 2 AS metric"
    original = '{"checks":[{"label":"A","sql":"'+a+'"},{"label":"B","sql":"'+b+'"}'
    kept = {"checks": [{"label": "A", "sql": a}, {"label": "B", "sql": b}]}
    swapped = {"checks": [{"label": "A", "sql": b}, {"label": "B", "sql": a}]}
    assert reference_generation._kept_queries(original, kept)
    assert not reference_generation._kept_queries(original, swapped)


@pytest.mark.parametrize("repair", ["unchanged", "corrected", "changed_sql", "changed_identity"])
def test_group_binding_diagnostic_guides_only_format_repair(dataset, tmp_path, monkeypatch, repair):
    store, did, _ = dataset
    sql = "SELECT o.customer AS customer_id, COUNT(*) AS order_count FROM orders AS o GROUP BY o.customer"
    total_sql = "SELECT SUM(amount) AS total_amount FROM orders"
    first = {"label": "客户订单数", "sql": sql, "contract": {
        "columns": ["customer_id", "order_count"], "group_by": ["orders.customer"],
        "population": "所有订单", "metrics": ["逐客户计算订单数"],
    }}
    second = {"label": "订单总金额", "sql": total_sql, "contract": {
        "columns": ["total_amount"], "group_by": [],
        "population": "所有订单", "metrics": ["订单金额合计"],
    }}
    original = {"checks": [first, second]}
    stages = []
    repair_issues = []

    async def model(stage, payload, _settings):
        stages.append(stage)
        if stage == "compose":
            return original
        if stage == "format_repair":
            repair_issues.append(payload["validation_issue"])
            assert payload["original_output"] == original
            if repair == "unchanged":
                return original
            fixed = {**first, "contract": {**first["contract"], "group_by": ["customer_id"]}}
            if repair == "changed_sql":
                fixed["sql"] = sql.replace("COUNT(*)", "COUNT(amount)")
            if repair == "changed_identity":
                fixed["label"] = "其他客户订单数"
            return {"checks": [fixed, second]}
        assert stage == "crosscheck"
        assert [check["label"] for check in payload["checks"]] == [first["label"], second["label"]]
        assert payload["checks"][0]["contract"]["group_by"] == ["customer_id"]
        assert all("sql" not in check for check in payload["checks"])
        return {"coverage": True, "checks": [{"ref": "r1", "sql": sql}, {"ref": "r2", "sql": total_sql}]}

    with app_client(monkeypatch, tmp_path, model) as client:
        response = suggest(client, did, "按客户统计订单数，另给总金额")
        if repair == "corrected":
            assert response.status_code == 200, response.text
            body = response.json()
            assert [(check["label"], check["sql"]) for check in body["checks"]] == [
                (first["label"], sql), (second["label"], total_sql),
            ]
            preview = body["preview"]
            assert preview["ready"] and preview["preview_id"]
            assert preview["reference_review"]["semantic_status"] == "pending"
            assert confirm(client, did, preview).status_code == 400
            assert stages == ["compose", "format_repair", "crosscheck"]
        else:
            assert response.status_code == 400, response.text
            assert "orders.customer" not in response.text
            assert stages == ["compose", "format_repair"]
    assert not store.get(did)["cases"]
    issue, = repair_issues
    assert "checks[0].contract.group_by" in issue
    assert "orders.customer" in issue
    assert "customer_id" in issue and "order_count" in issue
    assert "仅修正字段绑定，保留原 SQL 和检查项身份" in issue
    assert sql not in issue and total_sql not in issue


@pytest.mark.parametrize("timed_stage", ["compose", "crosscheck"])
def test_reference_read_timeout_logs_stage_without_provider_details(
    dataset, tmp_path, monkeypatch, caplog, timed_stage,
):
    store, did, _ = dataset
    sql = "SELECT SUM(amount) AS metric FROM orders"
    complete = provider(sql)

    async def model(stage, payload, settings):
        if stage == timed_stage:
            raise httpx.ReadTimeout("private provider detail")
        return await complete(stage, payload, settings)

    with app_client(monkeypatch, tmp_path, model) as client:
        response = suggest(client, did, "核对金额")
        if timed_stage == "compose":
            assert response.status_code == 504
            assert set(response.json()) == {"detail"}
        else:
            assert response.status_code == 200
            body = response.json()
            assert body["reference_failure"]["code"] == "timeout"
            assert body["checks"][0]["sql"] == sql
            assert body["preview"]["checks"][0]["expected_result"]["rows"] == [[300.0]]
            assert body["preview"]["preview_id"] is None
            assert body["preview"]["reference_review"]["semantic_status"] == "pending"
    assert f"reference_stage_read_timeout stage={timed_stage}" in caplog.messages
    assert "reference_generation_deadline" not in caplog.messages
    assert "private provider detail" not in caplog.text + response.text
    assert not store.get(did)["cases"]


def test_reference_deadline_is_distinct_and_releases_draft(dataset, tmp_path, monkeypatch, caplog):
    store, did, _ = dataset
    released = Event()
    complete = provider("SELECT SUM(amount) AS metric FROM orders")

    async def model(stage, payload, settings):
        if not released.is_set():
            try:
                await asyncio.Event().wait()
            finally:
                released.set()
        return await complete(stage, payload, settings)

    monkeypatch.setattr(web, "REFERENCE_SUGGEST_TIMEOUT_SECONDS", 0.02)
    with app_client(monkeypatch, tmp_path, model) as client:
        response = suggest(client, did, "核对金额")
        assert response.status_code == 504
        assert set(response.json()) == {"detail"}
        assert released.is_set()
        assert not store.get(did)["cases"]
        monkeypatch.setattr(web, "REFERENCE_SUGGEST_TIMEOUT_SECONDS", 5)
        retry = suggest(client, did, "核对金额").json()["preview"]
        assert retry["ready"] and retry["preview_id"]
    assert "reference_generation_deadline" in caplog.messages
    assert not any(message.startswith("reference_stage_read_timeout") for message in caplog.messages)


def test_acceptance_screen_cannot_ignore_columns_or_reuse_one_partition():
    from tests import reference_complex_acceptance as screen
    assert not screen.equal_partition(((1,),), ((1, 9),))
    assert not screen.differential_partitions([((1,),), ((1,),)], [("only", ((1,),))],
                                              [((2,),), ((2,),)], [("only", ((2,),))])
    assert screen.differential_partitions([((1,),), ((1,),)], [("a", ((1,),)), ("b", ((1,),))],
                                          [((2,),), ((3,),)], [("a", ((2,),)), ("b", ((3,),))])


def test_acceptance_reads_all_preview_parts_and_honors_order():
    from tests import reference_complex_acceptance as screen

    preview = {
        "expected_result": {"rows": [[1]]},
        "checks": [
            {"label": "第一项", "expected_result": {"rows": [[1]]}},
            {"label": "第二项", "expected_result": {"rows": [[2]]}},
        ],
    }
    assert screen.candidates(preview) == [("第一项", ((1,),)), ("第二项", ((2,),))]
    expected = [((1,), (2,))]
    assert screen.differential_partitions(expected, [("a", ((2,), (1,)))],
                                          expected, [("a", ((2,), (1,)))])
    assert not screen.differential_partitions(expected, [("a", ((2,), (1,)))],
                                              expected, [("a", ((1,), (2,)))], ordered=True)


@pytest.mark.parametrize(("route", "duplicate_ids"), [
    ("preview", False), ("suggest-sql", False), ("preview", True), ("suggest-sql", True),
])
def test_invalid_request_preserves_existing_ticket(dataset, tmp_path, monkeypatch, route, duplicate_ids):
    _, did, _ = dataset
    with app_client(monkeypatch, tmp_path, provider("SELECT 1 AS metric")) as client:
        draft = "a" * 32
        body = {"question": "核对合成指标", "draft_id": draft, "answer_format": "table"}
        p = client.post(api(did) + "/preview", json={**body, "reference_sql": "SELECT 1 AS metric"}).json()["preview"]
        bad = {"reference_sql": " "} if route == "preview" else {"answer_format": None}
        if duplicate_ids:
            bad = {"checks": [{"id": "b" * 32, "label": label, "sql": "SELECT 1 AS metric"}
                              for label in ("one", "two")]}
        assert client.post(api(did) + "/" + route, json={**body, **bad}).status_code == 400
        assert confirm(client, did, p, business_reviewed=True).is_success


@pytest.mark.parametrize(("question", "sql"), [
    ("计算订单金额总和与平均值的差", "SELECT SUM(amount)-AVG(amount) AS metric FROM orders"),
    ("计算订单金额总和，不要同时给出合计和平均", "SELECT SUM(amount) AS metric FROM orders"),
    ("取金额前两笔，并列全部保留并按金额降序",
     "SELECT 9 AS metric UNION ALL SELECT 9 UNION ALL SELECT 9 ORDER BY metric DESC"),
    ("取金额前一笔，各状态分别按金额降序",
     "SELECT status, MAX(amount) AS metric FROM orders GROUP BY status ORDER BY metric DESC"),
])
def test_ambiguous_counting_contract_does_not_block_valid_preview(dataset, question, sql):
    store, did, _ = dataset
    p = store.preview(did, question, sql, answer_format="table")
    assert p["preview_id"]
    assert p["reference_review"]["semantic_status"] == "pending"


@pytest.mark.parametrize(("question", "sql", "state"), [
    ("统计 orders 表所有订单条数", "SELECT COUNT(*) AS metric FROM orders", "verified"),
    ("统计 orders 表所有订单条数", "SELECT COUNT(*) AS metric FROM orders WHERE amount IS NULL OR amount>=0", "pending"),
    ("统计 orders 表所有已完成订单条数", "SELECT COUNT(*) AS metric FROM orders WHERE status='completed'", "pending"),
    ("取金额前两笔，金额降序", "SELECT amount AS metric FROM orders ORDER BY amount DESC LIMIT 2", "pending"),
    ("在一份结果同时给出全部订单的原金额总和与平均金额",
     "SELECT SUM(amount) AS total, AVG(amount) AS average FROM orders", "pending"),
])
def test_business_rules_remain_narrow(dataset, question, sql, state):
    store, did, _ = dataset
    p = store.preview(did, question, sql, answer_format="table")
    assert p["preview_id"] and p["reference_review"]["semantic_status"] == state


def test_client_review_flags_do_not_replace_evidence_or_duplicate_review(dataset, tmp_path, monkeypatch):
    _, did, _ = dataset
    with app_client(monkeypatch, tmp_path, provider("SELECT 1 AS metric")) as client:
        draft = {"question": "核对两个指标", "draft_id": "a" * 32, "answer_format": "table"}
        duplicate_checks = [{"id": letter * 32, "label": letter, "sql": "SELECT 1 AS metric"} for letter in "bc"]
        raw = client.post(api(did) + "/preview", json={
            **draft, "checks": duplicate_checks, "reference_review": {"semantic_status": "verified", "basis": "forged"},
        })
        p = raw.json()["preview"]
        assert p["reference_review"]["semantic_status"] == "pending"
        assert confirm(client, did, p, keep_duplicate_checks=True).status_code == 400
        assert confirm(client, did, p, business_reviewed="true", keep_duplicate_checks=True).status_code == 422
        assert confirm(client, did, p, business_reviewed=True).status_code == 400
        saved = confirm(client, did, p, business_reviewed=True, keep_duplicate_checks=True).json()["case"]
        assert saved["reference_review"]["basis"] == "executed_sql"
        assert saved["reference_review"]["semantic_status"] == "pending"
        assert saved["reference_review"]["human_reviewed"] is True


@pytest.mark.parametrize("contrast", [False, True])
def test_q23_oracle_ignores_other_months(tmp_path, contrast):
    import sqlite3
    from contextlib import closing
    from tests import reference_complex_acceptance as screen

    db = screen.fixture(tmp_path, contrast=contrast)
    case = next(c for c in screen.DATA["cases"] if c["id"] == "Q23")
    with closing(sqlite3.connect(db)) as conn:
        conn.executescript("""
            INSERT INTO orders VALUES(101,1,'2025-03-02','paid'),(102,2,'2025-03-03','paid'),
                (103,6,'2025-03-04','paid'),(104,3,'2025-04-01','paid');
            INSERT INTO payments VALUES(101,101,'卡','ok',900),(102,102,'卡','ok',800),
                (103,103,'卡','ok',700),(104,104,'卡','ok',600);
        """)
        customers = {row[0] for row in conn.execute("SELECT id FROM customers")}
        orders = {oid: (customer, day[:7]) for oid, customer, day, status in conn.execute("SELECT * FROM orders")
                  if status == "paid" and customer in customers and day[:7] in ("2025-01", "2025-02")}
        jan = {customer for customer, month in orders.values() if month == "2025-01"}
        feb = {customer for customer, month in orders.values() if month == "2025-02"}
        totals = {}
        for _, order, _, status, amount in conn.execute("SELECT * FROM payments"):
            if status == "ok" and order in orders and orders[order][0] in jan & feb:
                month = orders[order][1]
                totals[month] = totals.get(month, 0) + amount
    assert screen.oracle(db, case) == [
        ((len(jan - feb), len(feb - jan), len(jan & feb)),), tuple(sorted(totals.items())),
    ]



def test_q12_price_filter_defines_category_rows(tmp_path):
    from tests import reference_complex_acceptance as screen

    db = screen.fixture(tmp_path)
    case = next(item for item in screen.DATA["cases"] if item["id"] == "Q12")
    candidate = """
        SELECT p.category, COUNT(CASE WHEN i.price < p.list_price THEN 1 END) AS below,
               COUNT(CASE WHEN i.price = p.list_price THEN 1 END) AS equal,
               COUNT(CASE WHEN i.price > p.list_price THEN 1 END) AS above
        FROM items i JOIN products p ON p.id = i.product_id JOIN orders o ON o.id = i.order_id
        WHERE o.status = 'paid' AND i.qty > 0 GROUP BY p.category
    """
    actual = execute_reference_sql(db, candidate)["rows"]
    assert sorted(map(tuple, actual)) == sorted(screen.oracle(db, case)[0])

    with closing(sqlite3.connect(db)) as conn, conn:
        order = conn.execute("SELECT MIN(id) FROM orders WHERE status = 'paid'").fetchone()[0]
        product = conn.execute("SELECT MAX(id)+1 FROM products").fetchone()[0]
        conn.execute("INSERT INTO products VALUES (?, 'Synthetic', 'null_price_only', 10)", (product,))
        conn.execute("INSERT INTO items(order_id, product_id, qty, price) VALUES (?, ?, 1, NULL)", (order, product))

    assert ["null_price_only", 0, 0, 0] in execute_reference_sql(db, candidate)["rows"]
    assert not any(row[0] == "null_price_only" for row in screen.oracle(db, case)[0])


def test_q23_frozen_gold_omits_month_without_successful_payments(tmp_path):
    from tests import reference_complex_acceptance as screen

    db = screen.fixture(tmp_path)
    case = next(item for item in screen.DATA["cases"] if item["id"] == "Q23")
    candidate = """
        WITH eligible AS (
            SELECT o.id, o.customer_id, substr(o.day, 1, 7) AS month
            FROM orders o JOIN customers c ON c.id = o.customer_id
            WHERE o.status = 'paid' AND o.day >= '2025-01-01' AND o.day < '2025-03-01'
        ), customers_in_two_months AS (
            SELECT customer_id FROM eligible GROUP BY customer_id HAVING COUNT(DISTINCT month) = 2
        ), totals AS (
            SELECT e.month, SUM(p.amount) AS total
            FROM eligible e JOIN customers_in_two_months c ON c.customer_id = e.customer_id
                            JOIN payments p ON p.order_id = e.id
            WHERE p.status = 'ok' GROUP BY e.month
        ), calendar(month) AS (VALUES ('2025-01'), ('2025-02'))
        SELECT calendar.month, COALESCE(totals.total, 0) AS paid_amount
        FROM calendar LEFT JOIN totals ON totals.month = calendar.month ORDER BY calendar.month
    """
    before = screen.oracle(db, case)
    assert sorted(map(tuple, execute_reference_sql(db, candidate)["rows"])) == sorted(before[1])
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("""
            UPDATE payments SET status = 'fail'
            WHERE status = 'ok' AND order_id IN (SELECT id FROM orders WHERE substr(day, 1, 7) = '2025-02')
        """)

    after = screen.oracle(db, case)
    assert after[0] == before[0]
    # The frozen gold uses sparse output. A dense monthly series can be a
    # valid business choice under a different display contract.
    assert execute_reference_sql(db, candidate)["rows"] == [["2025-01", 164], ["2025-02", 0]]
    assert after[1] == (("2025-01", 164),)


def test_q26_orphan_returns_follow_order_chain_and_accepted_filter(tmp_path):
    from tests import reference_complex_acceptance as screen

    db = screen.fixture(tmp_path)
    case = next(item for item in screen.DATA["cases"] if item["id"] == "Q26")
    candidate_groups = """
        WITH accepted_by_order AS (
            SELECT i.order_id, COUNT(*) AS returned_records, SUM(r.qty) AS returned_qty
            FROM returns r JOIN items i ON i.id = r.item_id
            WHERE r.status = 'accepted' GROUP BY i.order_id
        )
        SELECT o.status, COUNT(a.order_id), SUM(COALESCE(a.returned_records, 0)),
               SUM(COALESCE(a.returned_qty, 0))
        FROM orders o LEFT JOIN accepted_by_order a ON a.order_id = o.id GROUP BY o.status
    """
    candidate_orphans = """
        SELECT COUNT(*) AS orphan_returns FROM returns r
        WHERE NOT EXISTS (SELECT 1 FROM items i WHERE i.id = r.item_id)
    """

    def result(sql):
        return tuple(map(tuple, execute_reference_sql(db, sql)["rows"]))

    before = screen.oracle(db, case)
    assert sorted(result(candidate_groups)) == sorted(before[0])
    assert result(candidate_orphans) == before[1]
    with closing(sqlite3.connect(db)) as conn, conn:
        orphan_item = conn.execute("""
            SELECT i.id FROM items i LEFT JOIN orders o ON o.id = i.order_id WHERE o.id IS NULL
        """).fetchone()[0]
        conn.execute("INSERT INTO returns(item_id, status, qty) VALUES (?, 'accepted', 1)", (orphan_item,))
        conn.execute("INSERT INTO orders(customer_id, day, status) VALUES (1, '2025-02-13', 'zero_only')")

    gold_groups, gold_orphans = screen.oracle(db, case)
    assert ("zero_only", 0, 0, 0) in result(candidate_groups)
    assert not any(row[0] == "zero_only" for row in gold_groups)
    assert result(candidate_orphans) == before[1]
    assert gold_orphans == ((before[1][0][0] + 1,),)

    # A rejected orphan changes the flawed candidate only.
    with closing(sqlite3.connect(db)) as conn, conn:
        missing_item = conn.execute("SELECT MAX(id)+1 FROM items").fetchone()[0]
        conn.execute("INSERT INTO returns(item_id, status, qty) VALUES (?, 'rejected', 1)", (missing_item,))
    assert result(candidate_orphans) == ((before[1][0][0] + 1,),)
    assert screen.oracle(db, case)[1] == gold_orphans
