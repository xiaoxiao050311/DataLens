from asyncio import run
from copy import deepcopy

import pytest
from fastapi.testclient import TestClient

from datalens.evaluation import evaluate_case
from datalens.evaluation.datasets import EvaluationDatasetError, EvaluationDatasetStore
from datalens.sources import SourceStore
from datalens.web import create_app

CHECKS = [
    {"id": "a" * 32, "label": "缺失值", "sql": "SELECT 2 AS missing"},
    {"id": "b" * 32, "label": "重复行", "sql": "SELECT 2 AS duplicates"},
    {"id": "c" * 32, "label": "异常值", "sql": "SELECT 5 AS outliers"},
]
QUESTION = "检查缺失、重复和异常"
DRAFT = "e" * 32

@pytest.fixture
def store(tmp_path):
    sources = SourceStore(tmp_path / "sources")
    source = sources.import_file("metrics.csv", b"label,amount\nA,10\nB,20\n", name="Metrics")
    store = EvaluationDatasetStore(tmp_path / "evaluation_sets", sources)
    dataset_id = store.create(source["id"], "reference checks")["id"]
    return store, dataset_id


def test_preview_requires_complete_checks_and_invalidates_previous_preview(store):
    db, did = store
    first = db.preview(did, QUESTION, checks=CHECKS, draft_id=DRAFT, answer_format="table")
    assert first["ready"]
    invalid = deepcopy(CHECKS)
    invalid[1]["sql"] = ""
    invalid[2]["sql"] = "SELECT unknown_column FROM metrics"
    pending = db.preview(did, QUESTION, checks=invalid, draft_id=DRAFT, answer_format="table")
    assert not pending["ready"] and not pending["preview_id"]
    assert [item["status"] for item in pending["checks"]] == ["success", "missing", "failed"]
    assert db.get(did)["cases"] == []
    with pytest.raises(EvaluationDatasetError):
        db.confirm_case(did, first["preview_id"], business_reviewed=True, confirmed=True, answer_format="table", draft_id=DRAFT)


def test_multi_reference_persists_only_confirmed_version_and_all_rows(store):
    db, did = store
    checks = deepcopy(CHECKS)
    checks[0]["sql"] = "SELECT 1 AS missing UNION ALL SELECT 2 UNION ALL SELECT 3 UNION ALL SELECT 4 UNION ALL SELECT 5 UNION ALL SELECT 6"
    preview = db.preview(did, QUESTION, checks=checks, draft_id=DRAFT, answer_format="table")
    with pytest.raises(EvaluationDatasetError):
        db.confirm_case(did, preview["preview_id"], business_reviewed=True, confirmed=True, answer_format="scalar", draft_id=DRAFT)
    assert db.get(did)["cases"] == []
    case = db.confirm_case(did, preview["preview_id"], business_reviewed=True, confirmed=True, answer_format="table", draft_id=DRAFT)
    assert db.get(did)["cases"][0] == case
    assert [part["id"] for part in case["reference_checks"]] == [part["id"] for part in CHECKS]
    assert case["reference_checks"][0]["expected_result"]["rows"] == [[1],[2],[3],[4],[5],[6]]
    assert db.get(did)["confirmed_count"] == 1


def test_v3_preserves_different_business_checks_with_identical_results(store):
    db, did = store
    checks = [
        {"id": "a" * 32, "label": "A 类条数", "sql": "SELECT COUNT(*) AS total FROM metrics WHERE label = 'A'"},
        {"id": "b" * 32, "label": "金额为 20 的条数", "sql": "SELECT COUNT(*) AS total FROM metrics WHERE amount = 20"},
    ]
    preview = db.preview(did, "分别核对两种条件", checks=checks, draft_id=DRAFT, answer_format="table")
    assert preview["duplicate_check_groups"] == []
    case = db.confirm_case(did, preview["preview_id"], business_reviewed=True, confirmed=True, draft_id=DRAFT)
    expected = [part["expected_result"] for part in case["reference_checks"]]
    assert expected[0] == expected[1]
    answer = "\n".join(f'[[answer:{part["id"]}]]\n|total|\n|---|\n|1|' for part in checks)
    answer += "\n" + "\n".join(f'[[check:{part["id"]}:{i}]]' for i, part in enumerate(checks, 1))
    async def runner(_):
        return {"answer": answer, "query_results": expected}
    outcome = run(evaluate_case(case, None, runner))
    assert outcome["passed"] is True
    assert [part["id"] for part in outcome["check_results"]] == [check["id"] for check in checks]


def test_new_case_requires_scored_format_and_legacy_remains_readable(store, tmp_path):
    db, did = store
    preview = db.preview(did, "求值", "SELECT 2 AS missing")
    with pytest.raises(EvaluationDatasetError):
        db.confirm_case(did, preview["preview_id"], business_reviewed=True, confirmed=True, answer_format="none")
    app = create_app(tmp_path / "history.db")
    with TestClient(app, base_url="http://127.0.0.1") as client:
        result = client.post(f"/api/evaluation/datasets/{did}/cases", json={"question":"新的探索题"})
        assert result.status_code == 400


def response(columns, values, *, truncated=False):
    return {"status":"success","columns":columns,"rows":[values],"truncated":truncated}


TABLES = [
    "[[answer:" + CHECKS[0]["id"] + "]]\n| missing |\n| --- |\n| 2 |",
    "[[answer:" + CHECKS[1]["id"] + "]]\n| duplicates |\n| --- |\n| 2 |",
    "[[answer:" + CHECKS[2]["id"] + "]]\n| outliers |\n| --- |\n| 5 |",
]


@pytest.mark.parametrize(("results","ref_indexes","answers","expected"), [
    ([response(["duplicates","outliers","missing"],[2,5,2])], [1,1,1], TABLES, True),
    ([response(["duplicates"],[2]), response(["missing","outliers"],[2,5])], [2,1,2], TABLES[::-1], True),
    ([response(["duplicates","near","outliers"],[2,2,5])], [1,1,1], TABLES, False),
    ([response(["duplicates","duplicates","outliers"],[2,2,5])], [1,1,1], TABLES, False),
    ([response(["missing","duplicates","outliers"],[2,2,5], truncated=True)], [1,1,1], TABLES, False),
    ([response(["missing","duplicates","outliers"],[2,2,5])], [1,1,None], TABLES, False),
    ([response(["missing","duplicates","outliers"],[2,2,5])], [1,1,1], TABLES[1:], False),
    ([response(["missing","duplicates","outliers"],[2,2,5])], [1,1,1], [TABLES[0].replace("| missing |","| duplicates |"),*TABLES[1:]], False),
])
def test_multi_checks_use_identity_columns_and_allow_shared_query(store, results, ref_indexes, answers, expected):
    db, did = store
    preview = db.preview(did, QUESTION, checks=CHECKS, draft_id=DRAFT, answer_format="table")
    case = db.confirm_case(did, preview["preview_id"], business_reviewed=True, confirmed=True, answer_format="table", draft_id=DRAFT)
    tags = [f'[[check:{part["id"]}:{index}]]' for part,index in zip(CHECKS,ref_indexes) if index is not None]
    async def runner(prompt):
        assert all(part["id"] in prompt for part in CHECKS)
        return {"answer":"\n".join([*answers,*tags]),"query_results":results}
    result = run(evaluate_case(case, None, runner))
    assert result["passed"] is expected
    assert len(result["reference_checks"]) == 3
    assert len(result["check_results"]) == 3


def test_suggestion_keeps_queries_and_explicitly_leaves_missing_checks_unfilled():
    from datalens.evaluation.datasets import reference_suggestions
    answer = '{"checks":[{"label":"缺失值","query":1},{"label":"重复行","query":null}]}'
    result = reference_suggestions({
        "answer": answer,
        "executed_sql": ["SELECT 2 AS missing", "SELECT 5 AS outliers"],
        "query_results": [{"status": "success"}, {"status": "success"}],
    })
    assert [(item["label"], item["sql"], item["status"]) for item in result["checks"]] == [
        ("缺失值", "SELECT 2 AS missing", "candidate"),
        ("重复行", "", "missing"),
    ]
    assert [item["sql"] for item in result["unassigned"]] == ["SELECT 5 AS outliers"]


def test_suggestion_does_not_overwrite_expected_coverage():
    from datalens.evaluation.datasets import reference_suggestions
    existing = [{"id":part["id"],"label":part["label"]} for part in CHECKS]
    answer = '{"checks":[{"id":"' + CHECKS[1]["id"] + '","query":2}]}'
    result = reference_suggestions({
        "answer": answer,
        "executed_sql": ["SELECT 2 AS missing", "SELECT 2 AS duplicates"],
        "query_results": [{"status": "success"}, {"status": "error"}],
    }, existing)
    assert [(item["id"],item["status"]) for item in result["checks"]] == [
        (CHECKS[0]["id"],"missing"),(CHECKS[1]["id"],"failed"),(CHECKS[2]["id"],"missing"),
    ]


def test_suggest_route_preserves_candidates_and_preview_remains_separate(store, tmp_path, monkeypatch):
    ds, did = store
    monkeypatch.setenv("LLM_PROVIDER", "openai")
    monkeypatch.setenv("OPENAI_MODEL", "fixture")
    monkeypatch.setenv("OPENAI_BASE_URL", "http://127.0.0.1:1/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "")
    async def runner(prompt, **kwargs):
        assert "同项重复" in prompt and QUESTION in prompt
        manifest = '{"checks":[{"label":"缺失值","query":1},{"label":"重复行","query":2},' \
                   '{"label":"异常值","query":null}]}'
        return {"messages": [{"role":"assistant","content":[{"type":"text","text":manifest}]}],
                "executed_sql":[CHECKS[0]["sql"],CHECKS[1]["sql"]],
                "query_results":[{"status":"success"},{"status":"success"}]}
    app=create_app(tmp_path/"history.db",agent_runner=runner)
    with TestClient(app,base_url="http://127.0.0.1") as client:
        url=f"/api/evaluation/datasets/{did}"
        assert client.get(url).json()["dataset"]["reference_protocol"] == 2
        response=client.post(url+"/cases/suggest-sql",json={"question":QUESTION})
        assert response.status_code == 200, response.text
        candidate=response.json()
        assert candidate["sql"] is None and [row["status"] for row in candidate["checks"]] == [
            "candidate", "candidate", "missing",
        ]
        assert ds.get(did)["cases"] == []
        body={"question":QUESTION,"checks":candidate["checks"],"answer_format":"table","draft_id":DRAFT}
        preview=client.post(url+"/cases/preview",json=body).json()["preview"]
        assert preview["ready"] is False and preview["preview_id"] is None
        assert ds.get(did)["cases"] == []
        candidate["checks"][-1]["sql"] = CHECKS[-1]["sql"]
        preview=client.post(url+"/cases/preview",json=body).json()["preview"]
        confirmed=client.post(url+"/cases/confirm",json={
            "business_reviewed": True, "confirmed":True,"answer_format":"table","preview_id":preview["preview_id"],"draft_id":DRAFT,
        })
        assert confirmed.status_code == 200
        old=client.post(url+"/cases/preview",json={"question":QUESTION,"reference_sql":"SELECT 3"}).json()["preview"]
        assert client.post(url+"/cases/confirm",json={
            "business_reviewed": True, "confirmed":True,"answer_format":"scalar","preview_id":old["preview_id"],"case_id":confirmed.json()["case"]["id"],
        }).status_code == 409
        assert len(ds.get(did)["cases"][0]["reference_checks"]) == 3


def test_unnamed_checks_get_human_titles_without_a_model_call(store):
    db,did=store
    checks=[
        {"id":"a"*32,"label":"","sql":"SELECT 1 AS missing_count"},
        {"id":"b"*32,"label":"","sql":"SELECT 2 AS value"},
        {"id":"c"*32,"label":"我的自定义名称","sql":"SELECT 3 AS duplicates"},
    ]
    preview=db.preview(did,QUESTION,checks=checks,draft_id=DRAFT,answer_format="table")
    assert preview["ready"]
    assert [item["label"] for item in preview["checks"]] == ["缺失值统计","检查项 2","我的自定义名称"]
    saved=db.confirm_case(did,preview["preview_id"],business_reviewed=True, confirmed=True,answer_format="table",draft_id=DRAFT)
    assert [(item["id"],item["label"]) for item in saved["reference_checks"]] == [
        ("a"*32,"缺失值统计"),("b"*32,"检查项 2"),("c"*32,"我的自定义名称"),
    ]


def test_suggestion_keeps_an_unnamed_planned_check_and_prefers_manual_title():
    from datalens.evaluation.datasets import reference_suggestions
    response={
        "answer": '{"checks":[{"id":"' + CHECKS[0]["id"] + '","label":"各字段缺失值","query":1},'
                  '{"id":"' + CHECKS[1]["id"] + '","label":"AI 标签","query":2}]}',
        "executed_sql":[CHECKS[0]["sql"],CHECKS[1]["sql"]],
        "query_results":[{"status":"success","columns":["missing_count"]},{"status":"success","columns":["duplicates"]}],
    }
    existing=[{"id":CHECKS[0]["id"],"label":""},{"id":CHECKS[1]["id"],"label":"我自己的名字"}]
    named=reference_suggestions(response,existing)["checks"]
    assert [(row["id"],row["label"]) for row in named] == [
        (CHECKS[0]["id"],"各字段缺失值"),(CHECKS[1]["id"],"我自己的名字"),
    ]
    response["answer"]='{"checks":[{"query":1},{"query":null}]}'
    planned=reference_suggestions(response)["checks"]
    assert [(row["label"],row["status"]) for row in planned] == [
        ("缺失值统计","candidate"),("检查项 2","missing"),
    ]


def test_wide_named_reference_preview_is_scorable_without_dropping_columns(store):
    db, did = store
    names = ["missing_count", "missing_rate", "duplicate_count", "outliers", "odd_amount", "total_rows"]
    sql = "SELECT " + ", ".join(f"{i} AS {name}" for i, name in enumerate(names, 1))
    check = {"id": "a" * 32, "label": "数据缺失和质量", "sql": sql}
    preview = db.preview(did, QUESTION, checks=[check], draft_id=DRAFT, answer_format="table")
    assert preview["ready"]
    assert preview["checks"][0]["expected_result"]["columns"] == names
    case = db.confirm_case(did, preview["preview_id"], business_reviewed=True, confirmed=True, answer_format="table", draft_id=DRAFT)
    assert case["reference_checks"][0]["expected_result"]["rows"] == [[1,2,3,4,5,6]]
    answer = "\n".join([
        f'[[answer:{check["id"]}]]',
        "| " + " | ".join(names) + " |",
        "|" + " --- |" * 6,
        "| 1 | 2 | 3 | 4 | 5 | 6 |",
        f'[[check:{check["id"]}:1]]',
    ])
    async def runner(prompt):
        assert all(name in prompt for name in names)
        return {"answer":answer,"query_results":[response(names[::-1],[6,5,4,3,2,1])]}
    assert run(evaluate_case(case,None,runner))["passed"] is True
    async def wrong_runner(prompt):
        wrong_names = names[:-1] + ["different_field"]
        return {"answer":answer,"query_results":[response(wrong_names,[1,2,3,4,5,6])]}
    assert run(evaluate_case(case,None,wrong_runner))["passed"] is False


def test_reference_suggestion_accepts_one_wrapped_manifest_and_actual_query_tags():
    from datalens.evaluation.datasets import reference_suggestions
    result = reference_suggestions({
        "answer": '识别出两项检查。\n```json\n{"checks":[{"label":"缺失值","query":"[[query:1]]"},'
                  '{"label":"重复行","query":"2"}]}\n```\n已生成。',
        "executed_sql": ["SELECT 2 AS missing", "SELECT 5 AS duplicates"],
        "query_results": [{"status":"success"},{"status":"success"}],
    })
    assert result["coverage_unverified"] is False
    assert [(item["label"],item["status"]) for item in result["checks"]] == [
        ("缺失值","candidate"),("重复行","candidate"),
    ]


def test_twelve_independent_checks_preview_persist_and_grade_all(store):
    db,did=store
    question="检查数据中的缺失值和可能的数据质量问题"
    checks=[{"id":f"{i:032x}","label":f"检查 {i}","sql":f"SELECT {i} AS field_{i}"}
            for i in range(1,13)]
    preview=db.preview(did,question,checks=checks,draft_id=DRAFT,answer_format="table")
    assert preview["ready"] and len(preview["checks"])==12
    case=db.confirm_case(did,preview["preview_id"],business_reviewed=True, confirmed=True,answer_format="table",draft_id=DRAFT)
    _,_,[restored]=db.prepare_run(did,[case["id"]])
    assert [part["id"] for part in restored["reference_checks"]]==[part["id"] for part in checks]
    sections=[]
    for i,part in enumerate(checks,1):
        sections.extend([f'[[answer:{part["id"]}]]',f'| field_{i} |','| --- |',f'| {i} |'])
    async def result(prompt, *, whole):
        refs=[f'[[check:{part["id"]}:{i}]]' for i,part in enumerate(checks,1)]
        return {"answer":"\n".join(sections + (refs if whole else refs[:-1])),
                "query_results":[response([f"field_{i}"],[i]) for i in range(1,13)]}
    good=run(evaluate_case(restored,None,lambda prompt:result(prompt,whole=True)))
    missing=run(evaluate_case(restored,None,lambda prompt:result(prompt,whole=False)))
    assert good["passed"] is True and len(good["check_results"])==12
    assert missing["passed"] is False and missing["check_results"][-1]["reason"]=="未标注查询依据"


def test_suggestions_do_not_count_auxiliary_duplicate_or_failed_attempts_as_checks():
    import json
    from datalens.evaluation.datasets import reference_suggestions
    sqls=[f"SELECT {i} AS field_{i}" for i in range(1,13)]+["SELECT 1 AS field_1","SELECT 99 AS auxiliary","SELECT 77 AS failed"]
    environment={
        "answer":json.dumps({"checks":[{"label":f"检查 {i}","query":i} for i in range(1,13)]}),
        "executed_sql":sqls,
        "query_results":[{"status":"success"}]*14+[{"status":"error"}],
    }
    generated=reference_suggestions(environment)
    assert len(generated["checks"])==12
    assert [part["sql"] for part in generated["unassigned"]]==["SELECT 99 AS auxiliary"]
    assert generated["failed_attempts"]==1
    environment["answer"]="没有输出可验证的分项清单"
    generated=reference_suggestions(environment)
    assert generated["checks"]==[]
    assert len(generated["unassigned"])==13
    assert generated["coverage_unverified"]


def test_reference_agent_budget_is_not_the_ordinary_tool_or_turn_cap(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from datalens import agent
    from datalens.sql_result import encode_sql_result

    async def tools(path):
        return [{"name":"get_schema"},{"name":"run_sql"}]
    async def run_tool(name, params, db):
        if name=="get_schema":
            return "CREATE TABLE metrics (value INTEGER)"
        return encode_sql_result(status="success",duration_ms=0,columns=["value"],rows=[[1]])

    class Messages:
        count=0
        def create(self,**_):
            i=self.count
            self.count += 1
            if i<17:
                action=SimpleNamespace(type="tool_use", name="get_schema" if i==0 else "run_sql",
                                       input={} if i==0 else {"query":"SELECT 1 AS value"}, id=str(i))
                return SimpleNamespace(content=[action],stop_reason="tool_use")
            return SimpleNamespace(content=[SimpleNamespace(type="text",text="done")],stop_reason="end_turn")

    monkeypatch.setattr(agent,"load_mcp_tools",tools)
    monkeypatch.setattr(agent,"mcp_tool_runner",run_tool)
    def perform(reference):
        return run(agent.run_agent("检查数据中的缺失值和可能的数据质量问题",
                     llm_client=SimpleNamespace(messages=Messages()),verbose=False,
                     db_path=tmp_path/"unused",mark_sql_evidence=True,reference_mode=reference))
    normal=perform(False)
    assert len(normal["query_results"]) < 8 and normal["analysis_incomplete"]
    reference=perform(True)
    assert len(reference["query_results"]) == 16 and not reference["analysis_incomplete"]
    monkeypatch.setattr(agent,"REFERENCE_EVIDENCE_BYTES",400)
    partial=perform(True)
    assert 0 < len(partial["query_results"]) < 16 and partial["analysis_incomplete"]
    assert partial["incomplete_reason"] == "reference_budget"
