from asyncio import run

from datalens.evaluation import evaluate_case
from datalens.evaluation.datasets import EvaluationDatasetStore
from datalens.sources import SourceStore
from datalens.web import create_app
from fastapi.testclient import TestClient
import pytest


QUESTION = "分别找出已完成和已取消订单的最早和最晚时间，同时找出缺失时间的记录总数。"
DRAFT = "b" * 32


def fixture_app(tmp_path, replies):
    prompts = []
    async def model(stage, payload, settings):
        prompts.append((stage, payload))
        reply = replies(stage, payload)
        if isinstance(reply, str):
            from datalens.evaluation.reference_generation import _object
            return _object(reply)
        return reply
    db = tmp_path / "history.db"
    sources = SourceStore(tmp_path / "sources")
    seed = b"status,ordered_at\nplaced,2026-02-01\nplaced,2026-03-01\ncancelled,2026-01-01\ncancelled,2026-04-01\ncancelled,\n"
    source = sources.import_file("orders.csv", seed, name="Orders")
    store = EvaluationDatasetStore(tmp_path / "evaluation_sets", sources)
    return create_app(db, reference_model=model), store.create(source["id"], "fixture")["id"], prompts


@pytest.mark.parametrize("duplicate", [False, True])
def test_one_request_verifies_and_can_save_without_another_preview(tmp_path, duplicate):
    def model(stage, payload):
        if stage == "compose":
            return {"checks": [{"label": "已完成时间范围", "purpose": "已完成最早最晚时间", "sql":
                               "SELECT MIN(ordered_at) AS first, MAX(ordered_at) AS last FROM orders WHERE status='placed'"},
                               {"label": "已取消时间范围", "purpose": "已取消最早最晚时间", "sql":
                               ("select  MIN(ordered_at) AS first, MAX(ordered_at) AS last from orders where status='placed'"
                                if duplicate else
                                "SELECT MIN(ordered_at) AS first, MAX(ordered_at) AS last FROM orders WHERE status='cancelled'")}]}
        assert payload["checks"][0]["status"] == "success"
        assert payload["checks"][1]["status"] == "success"
        return {"coverage": True, "changes": [], "add": [{"label": "时间缺失", "purpose": "缺失时间行数",
                "sql": "SELECT COUNT(*) AS missing FROM orders WHERE ordered_at IS NULL"}], "uncovered": []}
    app, did, calls = fixture_app(tmp_path, model)
    prefix = f"/api/evaluation/datasets/{did}"
    with TestClient(app, base_url="http://127.0.0.1") as client:
        result = client.post(prefix + "/cases/suggest-sql", json={"question": QUESTION, "answer_format": "table", "draft_id": DRAFT})
        assert result.status_code == 200, result.text
        verdict = result.json()
        assert verdict["preview"]["ready"]
        assert not verdict["coverage_unverified"]
        assert [part["expected_result"]["rows"] for part in verdict["preview"]["checks"]] == [
            [["2026-02-01", "2026-03-01"]],
            [["2026-02-01", "2026-03-01"]] if duplicate else [["2026-01-01", "2026-04-01"]], [[1]]]
        assert client.get(prefix).json()["dataset"]["cases"] == []
        confirm = {"preview_id": verdict["preview"]["preview_id"], "business_reviewed": True, "confirmed": True,
                   "draft_id": DRAFT, "answer_format": "table"}
        if duplicate:
            assert verdict["preview"]["duplicate_check_groups"] == [[check["id"] for check in verdict["checks"][:2]]]
            assert client.post(prefix + "/cases/confirm", json=confirm).status_code == 400
            confirm["keep_duplicate_checks"] = True
        saved = client.post(prefix + "/cases/confirm", json=confirm)
        assert saved.status_code == 200, saved.text
        case = saved.json()["case"]
        assert client.get(prefix).json()["dataset"]["cases"][0] == case
        assert case["reference_checks"][0]["expected_result"]["columns"] == case["reference_checks"][1]["expected_result"]["columns"]
    assert [stage for stage, _ in calls] == ["compose", "review"]


@pytest.mark.parametrize("mode", ["omitted", "invalid-sql"])
def test_incomplete_coverage_does_not_produce_confirmation_token(tmp_path, mode):
    def model(stage, payload):
        if stage == "compose":
            return {"checks": [{"label": "已完成时间范围", "purpose": "已完成最早最晚时间", "sql":
                               "SELECT MIN(ordered_at) AS first, MAX(ordered_at) AS last FROM orders WHERE status='placed'"}]}
        if mode == "invalid-sql":
            return {"coverage": True, "changes": [], "add": [{"label": "时间缺失", "purpose": "缺失时间行数",
                    "sql": "SELECT COUNT(unknown_field) AS missing FROM orders"}], "uncovered": []}
        return {"coverage": False, "changes": [], "add": [], "uncovered": ["缺失统计未核实"]}
    app, did, _ = fixture_app(tmp_path, model)
    prefix = f"/api/evaluation/datasets/{did}"
    with TestClient(app, base_url="http://127.0.0.1") as client:
        result = client.post(prefix + "/cases/suggest-sql", json={"question": QUESTION, "answer_format": "table", "draft_id": DRAFT})
        assert result.status_code == 200, result.text
        verdict = result.json()
        assert not verdict["preview"]["ready"]
        assert verdict["preview"]["preview_id"] is None
        assert client.get(prefix).json()["dataset"]["cases"] == []


def test_scoring_distinguishes_same_column_names_by_scoped_query(tmp_path):
    _, did, _ = fixture_app(tmp_path, lambda *args: None)
    store = EvaluationDatasetStore(tmp_path / "evaluation_sets", SourceStore(tmp_path / "sources"))
    left = {"id": "a" * 32, "label": "已完成时间", "sql":
            "SELECT MIN(ordered_at) AS first, MAX(ordered_at) AS last FROM orders WHERE status='placed'"}
    right = {"id": "f" * 32, "label": "已取消时间", "sql":
             "SELECT MIN(ordered_at) AS first, MAX(ordered_at) AS last FROM orders WHERE status='cancelled'"}
    preview = store.preview(did, QUESTION, checks=[left, right], draft_id=DRAFT, answer_format="table")
    assert preview["ready"]
    case = store.confirm_case(did, preview["preview_id"], business_reviewed=True, confirmed=True, draft_id=DRAFT, answer_format="table")
    results = [part["expected_result"] for part in case["reference_checks"]]
    tables = "\n".join(f'[[answer:{part["id"]}]]\n| first | last |\n| --- | --- |\n| ' +
                       " | ".join(part["expected_result"]["rows"][0]) + " |" for part in case["reference_checks"])
    async def runner(prompt, indexes):
        return {"answer": tables + "\n" + "\n".join(
            f'[[check:{part["id"]}:{index}]]' for part, index in zip(case["reference_checks"], indexes)),
            "query_results": results}
    assert run(evaluate_case(case, None, lambda p: runner(p, [1, 2])))["passed"]
    assert not run(evaluate_case(case, None, lambda p: runner(p, [2, 1])))["passed"]
    assert not run(evaluate_case(case, None, lambda p: runner(p, [1, 1])))["passed"]


def test_known_status_and_date_facts_prevent_bogus_zero_from_approval(tmp_path):
    seen = []
    def model(stage, payload):
        seen.append(payload)
        if stage == "compose":
            return {"checks": [{"label": "已完成数", "purpose": "只算已完成记录",
                                "sql": "SELECT COUNT(*) AS count FROM orders AS o WHERE o.status='completed'"}]}
        return {"coverage": True, "changes": [], "add": [], "uncovered": []}
    app, did, _ = fixture_app(tmp_path, model)
    prefix = f"/api/evaluation/datasets/{did}"
    with TestClient(app, base_url="http://127.0.0.1") as client:
        response = client.post(prefix + "/cases/suggest-sql", json={
             "question": "只算已完成记录，并核实涉及的时间范围", "answer_format": "table", "draft_id": DRAFT})
        assert response.status_code == 200, response.text
        assert response.json()["preview"]["preview_id"] is None
        assert not response.json()["preview"]["ready"]
    facts = seen[0]["facts"]
    assert facts["codes"]["orders"]["status"] == {"values": ["cancelled", "placed"], "complete": True}
    assert facts["dates"]["orders"]["ordered_at"] == {"format": "ISO-8601", "years": [2026, 2026]}
    assert "2026-02-01" not in repr(facts)
    assert seen[1]["checks"][0]["result_shape"]["numeric_zero_or_null"] is True
    assert "completed" in seen[1]["checks"][0]["contradictions"][0]



def test_automatic_correction_resolves_bad_sql_without_user_review(tmp_path):
    def replies(stage, payload):
        if stage == "compose":
            return {"checks": [
                {"label": "时间缺失", "purpose": "计算缺失时间数量",
                 "sql": "SELECT COUNT(unknown_field) AS missing FROM orders"},
                {"label": "已取消时间范围", "purpose": "查已取消订单的最早和最晚时间",
                 "sql": "SELECT MIN(ordered_at) AS first,MAX(ordered_at) AS last FROM orders WHERE status='cancelled'"},
            ]}
        assert [check["status"] for check in payload["checks"]] == ["failed", "success"]
        return {"coverage": True, "changes": [{"ref": "r1",
                 "sql": "SELECT COUNT(*) AS missing FROM orders WHERE ordered_at IS NULL"}],
                "add": [], "uncovered": []}
    app, did, _ = fixture_app(tmp_path, replies)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        response = client.post(f"/api/evaluation/datasets/{did}/cases/suggest-sql", json={
            "question": "核对缺失时间记录数和已取消订单的最早及最晚时间",
            "answer_format": "table", "draft_id": DRAFT})
        assert response.status_code == 200, response.text
        result = response.json()["preview"]
        assert result["ready"] and result["preview_id"]
        assert [check["expected_result"]["rows"] for check in result["checks"]] == [
            [[1]], [["2026-01-01", "2026-04-01"]]]


def test_metadata_facts_do_not_send_other_codes_or_raw_rows(tmp_path):
    import sqlite3
    from datalens.evaluation.reference_facts import reference_facts, reference_contradictions
    path = tmp_path / "ordinary.db"
    with sqlite3.connect(path) as db:
        db.executescript("""
          CREATE TABLE payments(order_id INTEGER, status TEXT, payment_date TEXT, memo TEXT);
          INSERT INTO payments VALUES
            (99000, 'ok', '2025-01-02', 'not-a-public-note'),
            (99000, 'customer-specific-code', '2026-03-04', 'another-note');
        """)
    facts = reference_facts(path)
    assert facts["codes"]["payments"]["status"] == {"values": ["ok"], "complete": False}
    assert facts["dates"]["payments"]["payment_date"] == {"format": "ISO-8601", "years": [2025, 2026]}
    assert facts["non_unique_keys"] == {"payments": ["order_id"]}
    assert all(value not in repr(facts) for value in ["99000", "customer-specific-code", "2026-03-04", "note"])
    # Unknown partial vocabulary must not be treated as exhaustive.
    assert not reference_contradictions("SELECT COUNT(*) FROM payments WHERE status='custom'", facts, "数量")
    assert reference_contradictions("SELECT COUNT(*) FROM payments AS p WHERE p.payment_date LIKE '%2'", facts, "二月的记录")



def test_absent_tail_and_left_join_scope_leak_are_concrete_conflicts():
    from datalens.evaluation.reference_facts import reference_contradictions
    facts = {"codes": {"charges":{"status":{"values":["ok","fail"],"complete":True}}},
             "dates": {"records":{"day":{"format":"ISO-8601","years":[2025, 2025]}}},
             "non_unique_keys": {"charges":["record_id"]}}
    bad_date = "SELECT count(*) FROM records r WHERE r.day LIKE '%-02-'"
    assert reference_contradictions(bad_date, facts, "二月的笔数")
    sql = "SELECT r.id,count(DISTINCT c.record_id),sum(c.value) FROM records r LEFT JOIN charges c ON c.record_id=r.id AND c.status='ok' GROUP BY r.id"
    assert reference_contradictions(sql, facts, "统计有收费记录的交易数、成功收费总额")
    assert reference_contradictions(sql, facts, "列出每个存在成功收费的交易及金额")
    assert not reference_contradictions(sql.replace("LEFT JOIN", "JOIN"), facts, "列出每个存在成功收费的交易及金额")
    assert not reference_contradictions(sql, facts, "按交易列出成功收费数，未成功的也保留")


def test_one_bounded_repair_catches_reviewer_oversight(tmp_path):
    def replies(stage, payload):
        if stage == "compose":
            return {"checks": [{"label":"缺失时间","purpose":"没有记录日期的行",
                    "sql": "SELECT COUNT(unknown_field) AS missing FROM orders"}]}
        if stage == "review":
            return {"coverage":True, "changes":[], "add":[], "uncovered":[]}
        assert stage == "repair" and payload["checks"][0]["status"] == "failed"
        return {"coverage":True,"changes":[{"ref":"r1", "sql":
                "SELECT COUNT(*) AS missing FROM orders WHERE ordered_at IS NULL"}],"add":[],"uncovered":[]}
    app, did, stages = fixture_app(tmp_path, replies)
    with TestClient(app,base_url="http://127.0.0.1") as client:
        response = client.post(f"/api/evaluation/datasets/{did}/cases/suggest-sql",json={
            "question":"计算缺失时间的记录数", "answer_format":"table", "draft_id":DRAFT})
        assert response.status_code == 200, response.text
        assert response.json()["preview"]["ready"]
        assert response.json()["preview"]["expected_result"]["rows"] == [[1]]
    assert [stage for stage,_ in stages] == ["compose","review","repair"]



@pytest.mark.parametrize("agree", [False, True])
def test_independent_queries_disagree_on_cte_scope_until_two_match(tmp_path, agree):
    def replies(stage, payload):
        if stage == "compose":
            return {"checks": [{"label":"时间记录","purpose":"只比较有时间记录的订单",
                "sql":"WITH only_placed AS (SELECT * FROM orders WHERE status='placed') SELECT COUNT(*) AS seen FROM only_placed WHERE ordered_at IS NOT NULL",
                "contract":{"group_by":[],"columns":["seen"],"population":"所有具备时间的订单","metrics":["有时间的订单数"]}}]}
        if stage == "crosscheck":
            # By design, the reviewer receives output semantics, but not the candidate SQL or values.
            assert "only_placed" not in repr(payload)
            ref = payload["checks"][0]["ref"]
            return {"coverage":True, "checks":[{"ref":ref,"sql":"SELECT COUNT(*) AS seen FROM orders WHERE ordered_at IS NOT NULL"}],
                    "add":[], "uncovered":[]}
        if stage == "reconcile":
            ref = payload["checks"][0]["ref"]
            sql = "SELECT COUNT(ordered_at) AS seen FROM orders" if agree else "SELECT 9 AS seen"
            return {"coverage":True, "checks":[{"ref":ref,"sql":sql}], "add":[], "uncovered":[]}
        # The v3 content reviewer would bless the syntactically valid but biased CTE.
        return {"coverage":True, "changes":[], "add":[], "uncovered":[]}
    app, did, _ = fixture_app(tmp_path, replies)
    prefix = f"/api/evaluation/datasets/{did}"
    with TestClient(app,base_url="http://127.0.0.1") as client:
        response = client.post(prefix+"/cases/suggest-sql", json={
            "question":"统计所有有时间记录的订单，不限制订单状态",
            "answer_format":"table","draft_id":DRAFT})
        assert response.status_code == 200, response.text
        preview = response.json()["preview"]
        assert preview["ready"] is agree
        if agree:
            assert preview["expected_result"]["rows"] == [[4]]
        else:
            assert preview["preview_id"] is None
        assert client.get(prefix).json()["dataset"]["cases"] == []



@pytest.mark.parametrize("kind", ["region", "fanout", "exists"])
def test_reference_contract_rejects_group_omission_fanout_and_membership(tmp_path, kind):
    import sqlite3
    sql_data = tmp_path / "source_seed.db"
    with sqlite3.connect(sql_data) as db:
        db.executescript("""
          CREATE TABLE sales(id INTEGER PRIMARY KEY, region TEXT, qty INTEGER);
          CREATE TABLE child(id INTEGER PRIMARY KEY, sale_id INTEGER, status TEXT, qty INTEGER);
          INSERT INTO sales VALUES (1,'North',4),(2,'North',3),(3,'South',2);
          INSERT INTO child VALUES (1,1,'ok',1),(2,1,'ok',2),(3,2,'fail',1);
        """)
    sources=SourceStore(tmp_path / "sources")
    source=sources.import_file("sales.db",sql_data.read_bytes(),name="synthetic")
    store=EvaluationDatasetStore(tmp_path/"evaluation_sets",sources)
    did=store.create(source["id"],"synthetic")["id"]
    cases = {
      "region": ("逐地区列出销量", ["region","sales"], ["region"], "SELECT sum(qty) AS sales FROM sales",
                 "SELECT region,sum(qty) AS sales FROM sales GROUP BY region",
                 "SELECT sum(qty) AS sales,region FROM sales GROUP BY region", [["North",7],["South",2]]),
      "fanout": ("比较各地区原销量和成功的子记录数量合计，销量不能重复",["region","sales","accepted"],["region"],
                 "SELECT s.region,sum(s.qty) AS sales,coalesce(sum(c.qty),0) AS accepted FROM sales s LEFT JOIN child c ON c.sale_id=s.id AND c.status='ok' GROUP BY s.region",
                 "WITH x AS (SELECT sale_id,sum(qty) AS n FROM child WHERE status='ok' GROUP BY sale_id) SELECT s.region,sum(s.qty) AS sales,coalesce(sum(x.n),0) AS accepted FROM sales s LEFT JOIN x ON x.sale_id=s.id GROUP BY s.region",
                 "SELECT s.region,sum(s.qty) AS sales,sum(coalesce((SELECT sum(c.qty) FROM child c WHERE c.sale_id=s.id AND c.status='ok'),0)) AS accepted FROM sales s GROUP BY s.region",
                 [["North",7,3],["South",2,0]]),
      "exists": ("仅列出存在成功子记录的销售 ID，每个 ID 一行",["sid"],[],
                 "SELECT DISTINCT s.id AS sid FROM sales s LEFT JOIN child c ON c.sale_id=s.id AND c.status='ok'",
                 "SELECT s.id AS sid FROM sales s WHERE EXISTS(SELECT 1 FROM child c WHERE c.status='ok' AND c.sale_id=s.id)",
                 "SELECT DISTINCT s.id AS sid FROM sales s JOIN child c ON c.sale_id=s.id WHERE c.status='ok'",[[1]])
    }
    question, columns, group, draft, correct, fresh, expected = cases[kind]
    async def model(stage,payload,settings):
        if stage=="compose":
            return {"checks":[{"label":"范围报告","purpose":question,"sql":draft,"contract":{
                     "columns": columns,"group_by":group,"population":question,"metrics":[question]}}]}
        assert stage in {"crosscheck","reconcile"}
        assert all("sql" not in item and "rows" not in item for item in payload["checks"])
        return {"coverage":True,"checks":[{"ref":payload["checks"][0]["ref"],
                "sql":correct if stage=="crosscheck" else fresh}],"add":[],"uncovered":[]}
    app=create_app(tmp_path/"history.db",reference_model=model)
    with TestClient(app,base_url="http://127.0.0.1") as client:
        response=client.post(f"/api/evaluation/datasets/{did}/cases/suggest-sql",json={
               "question":question,"answer_format":"table","draft_id":DRAFT})
        assert response.status_code == 200, response.text
        preview=response.json()["preview"]
        assert preview["ready"]
        data=preview["expected_result"]
        rows=[[row[data["columns"].index(name)] for name in columns] for row in data["rows"]]
        assert sorted(rows)==sorted(expected)



def test_valid_model_response_can_use_surrounding_prose_and_named_scope_objects():
    from datalens.evaluation.reference_generation import _object, _contract, _read_proofs
    parsed = _object('复核结果：{"coverage":true,"checks":{"r1":{"query_sql":"SELECT 1 AS n"}}}，请核对。')
    assert _read_proofs(parsed, [{"ref":"r1"}], accept_add=True)[0] == {"r1":"SELECT 1 AS n"}
    scope = _contract({"columns":[{"alias":"region"},{"name":"count"}],"group_by":[{"column":"c.region"}],
                       "population":"含有效记录的客户","metrics":[{"name":"count","scope":"按客户标识去重"}]})
    assert scope == {"columns":["region","count"],"group_by":["region"],"population":"含有效记录的客户",
                     "metrics":["count: 按客户标识去重"]}
    assert _contract({"columns":["region","count"],"group_by":["country"],
                      "population":"全量","metrics":["count"]}) is None



def test_sqlite_group_by_does_not_accept_arbitrary_non_grouped_values():
    from datalens.evaluation.reference_facts import reference_contradictions
    facts = {"codes":{},"dates":{},"non_unique_keys":{}, "primary_keys":{"products":["id"]}}
    invalid = ("WITH s AS (SELECT product_id,SUM(qty) AS total FROM sales GROUP BY product_id) "
               "SELECT p.category,s.total FROM products p JOIN s ON s.product_id=p.id GROUP BY p.category")
    assert reference_contradictions(invalid,facts,"按品类统计总数")
    assert not reference_contradictions(invalid.replace("s.total FROM","SUM(s.total) FROM"),facts,"按品类统计总数")
    assert not reference_contradictions("SELECT p.id,p.name,COUNT(*) FROM products p GROUP BY p.id",facts,"按产品")
    assert not reference_contradictions("SELECT p.category AS kind,COUNT(*) FROM products p GROUP BY 1",facts,"按品类")
    assert not reference_contradictions("SELECT p.category AS kind,COUNT(*) FROM products p GROUP BY kind",facts,"按品类")



@pytest.mark.parametrize(("broken","should_pass"),[("scope",True),("json",True),("changed_sql",False),("dropped_sql",False),("twice",False)])
def test_structural_recovery_one_call_preserves_existing_candidates(tmp_path, broken, should_pass):
    primary_sql = "SELECT COUNT(*) AS n FROM orders WHERE ordered_at IS NOT NULL"
    other_sql = "SELECT COUNT(*) AS n FROM orders WHERE ordered_at IS NULL"
    first = {"label":"有时间记录","purpose":"有日期记录数","sql":primary_sql,
             "contract":{"columns":["n"],"group_by":[],"population":"所有记录","metrics":["n: 有日期的数量"]}}
    second = {"label":"缺失时间记录","purpose":"缺失日期记录数","sql":other_sql,
              "contract":{"columns":["n"],"group_by":[],"population":"所有记录","metrics":["n: 没有日期的数量"]}}
    def replies(stage,payload):
        if stage=="compose":
            if broken in {"json","dropped_sql"}:
                return '输出：{"checks":[{"label":"有时间记录","sql":"' + primary_sql + '"},{"label":"缺失时间记录","sql":"' + other_sql + '"}],'
            return {"checks":[{key:value for key,value in first.items() if key!="contract"},second]}
        if stage=="format_repair":
            assert payload["phase"]=="compose"
            assert primary_sql in repr(payload["original_output"])
            replacement = {**first,"sql":"SELECT 100 AS n"} if broken=="changed_sql" else first
            return {"checks":[replacement] if broken=="dropped_sql" else [replacement,second]}
        assert stage=="crosscheck"
        if broken=="twice":
            return '{"checks":['
        return {"coverage":True,"checks":[{"ref":item["ref"],"sql":
                primary_sql if "有时间" in item["label"] else other_sql} for item in payload["checks"]],
                "add":[],"uncovered":[]}
    app,did,calls=fixture_app(tmp_path,replies)
    with TestClient(app,base_url="http://127.0.0.1") as client:
        prefix=f"/api/evaluation/datasets/{did}"
        result=client.post(prefix+"/cases/suggest-sql",json={
            "question":"分别计算有日期和无日期的记录数","answer_format":"table","draft_id":DRAFT})
        if should_pass:
            assert result.status_code==200, result.text
            assert result.json()["preview"]["ready"]
            assert [item["expected_result"]["rows"] for item in result.json()["preview"]["checks"]]==[[[4]],[[1]]]
        elif broken == "twice":
            assert result.status_code == 200
            out = result.json()
            assert out["reference_failure"]["code"] == "model_format"
            assert not out["preview"]["preview_id"]
            assert len(out["checks"]) == 2
            assert client.get(prefix).json()["dataset"]["cases"] == []
        else:
            assert result.status_code==400
            assert client.get(prefix).json()["dataset"]["cases"]==[]
    assert [stage for stage,_ in calls].count("format_repair")==1
