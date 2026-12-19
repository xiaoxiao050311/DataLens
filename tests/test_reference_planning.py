import sqlite3
from contextlib import closing

import pytest

from datalens.evaluation.datasets import EvaluationDatasetError, execute_reference_sql
from datalens.evaluation.reference_facts import explicit_order, reference_contradictions, reference_facts
from datalens.evaluation.reference_generation import prepare_reference_answer, reference_schema


@pytest.fixture
def source(tmp_path):
    path = tmp_path / "fixture.db"
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
            CREATE TABLE orders(id INTEGER, status TEXT, amount REAL);
            INSERT INTO orders VALUES (1, 'paid', NULL), (2, 'cancelled', 2), (3, '', 2);
            CREATE TABLE people(id INTEGER, "he""s" TEXT, "o'k" TEXT);
        """)
    return path


async def prepare(path, question, model=None, **kwargs):
    async def verify(checks, issue_confirmation, **options):
        results = [{**part, "status": "success", "expected_result": execute_reference_sql(path, part["sql"])}
                   for part in checks]
        review = options.get("verify_agreement")
        issue_confirmation = issue_confirmation and (review is None or review({"checks": results}) is None)
        return {"checks": results, "ready": issue_confirmation, "preview_id": "ok" if issue_confirmation else None}

    return await prepare_reference_answer(
        model, None, question, "table", reference_schema(path), reference_facts(path, include_columns=True),
        verify, **kwargs,
    )


@pytest.mark.parametrize("question", ["分别统计 orders 表的 status 和 amount 的 NULL 数量",
                                      "检查 orders.amount、orders.status 的 NULL 值个数"])
async def test_explicit_fields_are_grouped_by_real_schema_key(source, question):
    generated = await prepare(source, question)
    assert generated["local_only"] and generated["preview"]["ready"]
    check, = generated["preview"]["checks"]
    assert check["label"] == "订单字段缺失统计" and "NULL" in check["purpose"]
    assert check["expected_result"]["columns"] == ["字段名", "缺失数量"]
    assert check["expected_result"]["rows"] == [["amount", 1], ["status", 0]]


@pytest.mark.parametrize("question", ["请帮我统计一下订单表每一列有多少个缺失值？", "订单表中各字段的空值数量",
                                      "看看订单表每个字段有多少条记录为空", "订单表各列分别缺失多少条",
                                      "订单表每列的缺失值有多少？"])
async def test_plain_language_missing_counts_state_default(source, question):
    generated = await prepare(source, question)
    assert generated["local_only"] and generated["preview"]["ready"]
    check, = generated["preview"]["checks"]
    assert check["label"] == "订单字段缺失统计"
    assert "默认" in check["purpose"] and "空字符串" in check["purpose"]
    assert check["expected_result"]["rows"] == [["amount", 1], ["id", 0], ["status", 0]]


async def test_missing_rates_use_each_tables_own_row_count_and_preserve_empty_tables(source):
    generated = await prepare(source, "请统计各表每个字段的缺失数量和缺失率")
    check, = generated["preview"]["checks"]
    assert generated["local_only"] and generated["preview"]["ready"]
    assert "空表" in check["purpose"] and "总行数" in check["purpose"]
    assert check["expected_result"]["columns"] == ["表名", "字段名", "缺失数量", "缺失率"]
    assert check["expected_result"]["rows"] == [
        ["orders", "amount", 1, 1/3], ["orders", "id", 0, 0], ["orders", "status", 0, 0],
        ["people", 'he"s', 0, None], ["people", "id", 0, None], ["people", "o'k", 0, None],
    ]
    result = await prepare(source, "统计订单表各列的缺失率")
    assert result["preview"]["checks"][0]["expected_result"]["columns"] == ["字段名", "缺失率"]


async def test_chinese_columns_keep_schema_binding_and_title(source):
    with closing(sqlite3.connect(source)) as db:
        db.executescript("CREATE TABLE 客户表(姓名, 电话, 地区); INSERT INTO 客户表 VALUES(NULL, '', '华东');")
    generated = await prepare(source, "分别统计客户表中姓名和电话的缺失值数量")
    check, = generated["preview"]["checks"]
    assert check["label"] == "客户字段缺失统计"
    assert check["expected_result"]["rows"] == [["姓名", 1], ["电话", 0]]


@pytest.mark.parametrize("question", [
    "统计 orders 表的 order date 的 NULL 数量", "统计 orders.order date 的缺失数量",
])
async def test_column_spaces_are_part_of_the_identifier(source, question):
    with closing(sqlite3.connect(source)) as db:
        db.executescript('ALTER TABLE orders ADD COLUMN "order date"; ALTER TABLE orders ADD COLUMN orderdate DEFAULT 1;')
    result = await prepare(source, question)
    check, = result["preview"]["checks"]
    assert result["preview"]["ready"] and check["expected_result"]["rows"] == [["order date", 3]]
    assert "field_scope" not in check


async def test_all_tables_retain_zeroes_shared_names_and_quoted_identifiers(source):
    generated = await prepare(source, "统计所有表各字段的 NULL 数量")
    check, = generated["preview"]["checks"]
    assert check["label"] == "各表字段缺失统计"
    assert check["expected_result"]["columns"] == ["表名", "字段名", "缺失数量"]
    assert check["expected_result"]["rows"] == [
        ["orders", "amount", 1], ["orders", "id", 0], ["orders", "status", 0],
        ["people", 'he"s', 0], ["people", "id", 0], ["people", "o'k", 0],
    ]
    subset = await prepare(source, "统计 orders.amount 和 people.id 的 NULL 数量")
    assert subset["preview"]["checks"][0]["expected_result"]["rows"] == [["orders", "amount", 1], ["people", "id", 0]]


@pytest.mark.parametrize(("question", "columns", "rows"), [
    ("订单表各字段 NULL 数量", ["字段名", "缺失数量"], [["amount", 1], ["id", 0], ["status", 0]]),
    ("订单表每列的缺失数量和缺失率", ["字段名", "缺失数量", "缺失率"],
     [["amount", 1, 1 / 3], ["id", 0, 0], ["status", 0, 0]]),
])
def test_local_check_survives_preview_confirmation_and_reload(source, tmp_path, question, columns, rows):
    from fastapi.testclient import TestClient
    from datalens.evaluation.datasets import EvaluationDatasetStore
    from datalens.sources import SourceStore
    from datalens.web import create_app

    async def no_model(*args):
        pytest.fail("deterministic NULL counts must not call a provider")

    sources = SourceStore(tmp_path / "sources")
    source_id = sources.import_file("orders.db", source.read_bytes(), name="sample")["id"]
    store = EvaluationDatasetStore(tmp_path / "evaluation_sets", sources)
    prefix = "/api/evaluation/datasets/" + store.create(source_id, "checks")["id"]
    options = {"draft_id": "d" * 32, "ordered": False, "tolerance": 0}
    with TestClient(create_app(tmp_path / "history.db", reference_model=no_model), base_url="http://127.0.0.1") as client:
        reply = client.post(prefix + "/cases/suggest-sql", json={**options, "question": question, "answer_format": "auto"})
        assert reply.status_code == 200, reply.text
        preview = reply.json()["preview"]
        assert preview["ready"] and preview["answer_format"] == "table"
        assert client.get(prefix).json()["dataset"]["cases"] == []
        confirmed = client.post(prefix + "/cases/confirm", json={**options, "business_reviewed": True, "confirmed": True, "preview_id": preview["preview_id"]})
        assert confirmed.status_code == 200, confirmed.text
        case, = client.get(prefix).json()["dataset"]["cases"]
        part, = case["reference_checks"]
        assert part["label"] == "订单字段缺失统计" and part["purpose"] == preview["checks"][0]["purpose"]
        assert part["expected_result"]["columns"] == columns and part["expected_result"]["rows"] == rows


async def test_wide_schema_splits_without_truncation(source):
    with closing(sqlite3.connect(source)) as db:
        db.execute("CREATE TABLE wide(" + ",".join(f"v{i:03}" for i in range(101)) + ")")
    result = await prepare(source, "统计 wide 表所有字段 NULL 数量")
    checks = result["preview"]["checks"]
    assert result["preview"]["ready"] and len({part["label"] for part in checks}) == 2
    rows = [row for part in checks for row in part["expected_result"]["rows"]]
    assert rows == [[f"v{i:03}", 0] for i in range(101)]
    for check, spec in zip(checks, result["checks"]):
        assert check["field_scope"] == spec["field_scope"] == {
            "table": "wide", "columns": [row[0] for row in check["expected_result"]["rows"]],
        }


async def test_model_cannot_supply_local_field_scope(source):
    async def model(stage, payload, settings):
        response = await pair("SELECT COUNT(*) AS n FROM orders")(stage, payload, settings)
        response["checks"][0]["field_scope"] = {"table": "orders", "columns": ["status"]}
        return response

    result = await prepare(source, "计算所有订单数", model)
    assert result["preview"]["ready"]
    assert "field_scope" not in result["checks"][0] and "field_scope" not in result["preview"]["checks"][0]


async def test_local_budget_and_scalar_limits_reject_before_model_or_preview(source):
    async def forbidden(*args):
        pytest.fail("invalid local requests must stop before preview or model")

    async def run(question, answer_format, catalog):
        await prepare_reference_answer(forbidden, None, question, answer_format, "", {"table_columns": catalog}, forbidden)

    catalog = {"orders": ["id", "amount"]}
    with pytest.raises(EvaluationDatasetError, match="表格"):
        await run("统计订单表各字段的缺失数量", "scalar", catalog)
    with pytest.raises(EvaluationDatasetError, match="表格"):
        await run("统计 orders.amount 的缺失数量和缺失率", "scalar", catalog)
    with pytest.raises(EvaluationDatasetError, match="缩小"):
        await run("统计订单表各字段的缺失数量", "table", {"orders": ["列" * 80 + str(i) for i in range(500)]})


async def test_local_disagreement_does_not_trigger_a_model_or_issue_confirmation(source):
    async def forbidden(*args):
        pytest.fail("local verification must not use a model as a tiebreaker")

    async def verify(checks, issue_confirmation, **_):
        assert not issue_confirmation
        check, = checks
        result = execute_reference_sql(source, check["sql"])
        if "CASE WHEN" in check["sql"]:
            result["rows"][0][-1] += 1
        return {"ready": False, "checks": [{**check, "status": "success", "expected_result": result}]}

    generated = await prepare_reference_answer(
        forbidden, None, "订单表每列的缺失数量", "table", "", reference_facts(source, include_columns=True), verify,
    )
    assert generated["local_only"] and "复算结果不一致" in generated["preview"]["reason"]


async def test_local_manual_name_stays_with_its_fields(source):
    original = await prepare(source, "统计 orders.amount 的缺失数量")
    draft = {**original["checks"][0], "label": "金额缺失"}
    same = await prepare(source, "统计 orders.amount 的缺失数量", drafted_checks=[draft])
    assert same["preview"]["ready"] and same["checks"][0]["label"] == "金额缺失"
    changed = await prepare(source, "统计 orders.status 的缺失数量", drafted_checks=[draft])
    assert not changed["preview"]["ready"] and changed["checks"][0]["label"] != draft["label"]


@pytest.mark.parametrize("question", ["统计 orders 表各字段 NULL 或空字符串数量", "统计已完成订单各字段的 NULL 数量",
                                      "统计已付款订单每个字段的缺失数量", "统计订单表中金额大于零的各字段缺失数量",
                                      "统计每个字段的缺失数量", "订单表每列有多少个空白或缺失值",
                                      "统计订单表的 people.id 的缺失数量",
                                      "分别按表输出所有表各字段的 NULL 数量", "统计 orders.amount 的 NULL 数量和缺失率"])
async def test_non_equivalent_missing_definitions_remain_in_model_review(source, question):
    async def model(stage, payload, settings):
        assert stage == "compose"
        assert "table_columns" not in payload["facts"]
        raise EvaluationDatasetError("交给模型核对")

    with pytest.raises(EvaluationDatasetError, match="交给模型核对"):
        await prepare(source, question, model)


async def test_missing_named_field_does_not_silently_drop_from_plan(source):
    with pytest.raises(EvaluationDatasetError, match="missing"):
        await prepare(source, "统计 orders.status 和 orders.missing 的 NULL 数量")


def test_explicit_order_detects_direction():
    assert explicit_order("订单数由大到小") and explicit_order("按销售额升序")
    assert not explicit_order("无需降序") and not explicit_order("各月订单数")


def pair(primary, secondary=None):
    async def model(stage, payload, settings):
        if stage == "compose":
            return {"checks": [{"label": "订单统计", "purpose": "按题意计算", "sql": primary, "contract": {
                "columns": ["n"], "group_by": [], "population": "所有订单", "metrics": ["数量"]}}]}
        assert "sql" not in payload["checks"][0]
        return {"coverage": True, "checks": [{"ref": "r1", "sql": secondary or primary}]}
    return model


@pytest.mark.parametrize(("question", "sql"), [
    ("订单按数量降序", "SELECT id AS n FROM orders ORDER BY n ASC"),
    ("订单按数量降序", "SELECT id AS n FROM (SELECT id FROM orders ORDER BY id DESC)"),
    ("订单按数量升序", "SELECT id AS n FROM orders ORDER BY n DESC, id ASC"),
    ("计算订单数量，不限制订单状态", "WITH p AS (SELECT * FROM orders WHERE status='paid') SELECT COUNT(*) AS n FROM p"),
    ("计算订单数量，不限制订单状态", "SELECT COUNT(*) AS n FROM orders o WHERE o.status IN ('paid')"),
])
async def test_matching_wrong_queries_do_not_confirm(source, question, sql):
    async def model(stage, payload, settings):
        assert stage != "reconcile"  # no valid candidate exists to agree with a third query
        return await pair(sql)(stage, payload, settings)

    result = await prepare(source, question, model, ordered=True)
    assert not result["preview"]["ready"] and result["preview"]["preview_id"] is None
    assert ("排序" if "按数量" in question else "状态") in result["preview"]["reason"]


def test_order_status_exclusion_does_not_block_other_tables_or_conditional_metrics(source):
    facts = reference_facts(source)
    sql = ("SELECT COUNT(*), COUNT(CASE WHEN o.id>1 AND o.status='paid' THEN 1 END) "
           "FROM orders o JOIN payments p ON p.id=o.id WHERE p.status='ok'")
    assert not reference_contradictions(sql, facts, "不限制订单状态，统计所有成功支付和其中已付订单数")
    assert not reference_contradictions("SELECT COUNT(*) FROM orders WHERE payment_status='ok'", facts, "不限制订单状态")
    assert not reference_contradictions("SELECT COUNT(*), COUNT(*) FILTER (WHERE status='paid') FROM orders",
                                        facts, "不限制订单状态")
    assert not reference_contradictions("SELECT COUNT(*) FROM orders WHERE note='AND status=paid'",
                                        facts, "不限制订单状态")


@pytest.mark.parametrize("sql", [
    "SELECT COUNT(*) FROM orders o WHERE id > 1 AND (o.status = 'paid')",
    "SELECT COUNT(*) FROM payments p JOIN orders o ON p.id=o.id AND o.status='paid'",
    "SELECT COUNT(*) FROM payments p JOIN orders o ON p.id=o.id WHERE p.status='ok' AND order_status='paid'",
    "SELECT COUNT(*) FROM orders WHERE amount IS NULL AND order_status NOT IN ('paid')",
    "SELECT COUNT(*) FROM orders WHERE id > 1 AND (订单状态 = '已取消')",
])
def test_coupled_status_filters_still_conflict(source, sql):
    assert reference_contradictions(sql, reference_facts(source), "不限制订单状态")


async def test_order_and_tolerance_govern_reconciliation(source):
    asc = "SELECT id AS n FROM orders ORDER BY id"
    desc = asc + " DESC"
    assert (await prepare(source, "按数量降序", pair(asc, desc), ordered=True))["preview"]["ready"]
    assert (await prepare(source, "订单", pair(asc, desc)))["preview"]["ready"]
    assert (await prepare(source, "订单", pair(asc, desc), ordered=True))["checks"][0]["sql"] == desc
    close = pair("SELECT 1.0 AS n", "SELECT 1.05 AS n")
    assert (await prepare(source, "金额", close, tolerance=0.1))["checks"][0]["sql"] == "SELECT 1.0 AS n"
    assert (await prepare(source, "金额", close, tolerance=0))["checks"][0]["sql"] == "SELECT 1.05 AS n"


@pytest.mark.parametrize(("question", "order", "ready"), [
    ("按金额降序列出订单，另列订单总数", "amount DESC, id", True),
    ("按金额降序列出订单，另列订单总数", "amount DESC", False),
    ("按金额降序，相同金额按编号升序列出订单，另列订单总数", "amount DESC, id DESC", False),
    ("按金额降序，相同金额按编号升序列出订单，另列订单总数", "amount DESC, id ASC", True),
    ("按金额降序，相同金额按编号升序列出订单，另列订单总数", "2 DESC, 1", True),
])
async def test_ordered_details_require_deterministic_order_but_total_does_not(source, question, order, ready):
    sql = [f"SELECT id, amount FROM orders ORDER BY {order}", "SELECT COUNT(*) AS n FROM orders"]

    async def model(stage, payload, settings):
        if stage == "compose":
            return {"checks": [
                {"purpose": label, "sql": query, "contract": {
                    "columns": columns, "group_by": keys, "population": "全部订单", "metrics": [metric],
                }}
                for label, query, columns, keys, metric in [
                    ("订单明细", sql[0], ["id", "amount"], ["id"], "金额"),
                    ("订单总数", sql[1], ["n"], [], "总数"),
                ]
            ]}
        return {"coverage": True, "checks": [{"ref": "r1", "sql": sql[0]}, {"ref": "r2", "sql": sql[1]}]}

    result = await prepare(source, question, model, ordered=True)
    assert result["preview"]["ready"] is ready
    if not ready:
        assert "订单明细" in result["preview"]["reason"] and "订单总数" not in result["preview"]["reason"]


async def test_manual_names_survive_unique_matches_but_not_changed_plans(source):
    draft = {"label": "我命名的检查", "id": "a" * 32}
    model = pair("SELECT COUNT(*) AS n FROM orders")
    result = await prepare(source, "订单数", model, drafted_checks=[draft], semantic_context="订单含所有状态")
    check, = result["preview"]["checks"]
    assert check["id"] == draft["id"] and check["label"] == draft["label"] and check["purpose"] == "按题意计算"
    changed = await prepare(source, "订单数", model, drafted_checks=[draft, {"id": "b" * 32, "label": "金额"}])
    assert not changed["preview"]["ready"] and changed["checks"][0]["id"] != draft["id"]


async def test_duplicate_keys_are_not_a_complete_grouped_answer(source):
    async def model(stage, payload, settings):
        sql = "SELECT amount, COUNT(*) AS n FROM orders GROUP BY amount,id"
        if stage == "compose":
            return {"checks": [{"purpose": "各金额订单数", "sql": sql, "contract": {
                "columns": ["amount", "n"], "group_by": ["amount"], "population": "所有订单", "metrics": ["订单数"]}}]}
        return {"coverage": True, "checks": [{"ref": "r1", "sql": sql}]}

    result = await prepare(source, "按金额汇总订单数", model)
    assert not result["preview"]["ready"] and "行键" in result["preview"]["reason"]
    assert result["checks"][0]["label"] == "各金额订单数"


def test_generated_titles_use_scope_instead_of_placeholder_numbers():
    from datalens.evaluation.reference_generation import _parts

    checks = [{"label": name, "purpose": "", "contract": {
        "population": population, "columns": ["n"], "metrics": ["记录数"], "group_by": [],
    }} for population, name in [("取消订单", "检查项 1"), ("其他订单", "检查项 2")]]
    assert [p["label"] for p in _parts(checks)] == ["取消订单 · 记录数", "其他订单 · 记录数"]
    for c in checks:
        c["label"] = "订单概览"
    assert [p["label"] for p in _parts(checks)] == ["订单概览", "其他订单 · 记录数"]
