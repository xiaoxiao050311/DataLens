"""Unimplemented V9 delivery experiment contracts.

Run this file explicitly; these contracts are not release gates for the current
version and implementation has not been authorized.
"""

import pytest

from tests.test_reference_intent import DATA, PLANS, fixture, oracle


@pytest.mark.parametrize(("case_id","failure"),[
    ("Q01","unsupported"),("Q02","format"),("Q03","binding"),("Q04","unsupported"),
    ("Q06","unsupported"),("Q21","binding"),("Q23","unsupported"),("Q25","good"),
])
@pytest.mark.parametrize("contrast",[False,True])
def test_delivery_repairs_exactly_one_step_without_changing_valid_outputs(tmp_path,case_id,failure,contrast):
    from copy import deepcopy
    from fastapi.testclient import TestClient
    from datalens.evaluation.reference_generation import ReferenceFormatError
    from datalens.sources import SourceStore
    from datalens.evaluation.datasets import EvaluationDatasetStore
    from datalens.web import create_app

    data=fixture(tmp_path,contrast)
    sources=SourceStore(tmp_path/"sources")
    source=sources.import_file("synthetic.db",data.read_bytes(),name="双库")
    did=EvaluationDatasetStore(tmp_path/"evaluation_sets",sources).create(source["id"],"交付回放")["id"]
    selected=next(case for case in DATA["cases"] if case["id"]==case_id)
    calls=[]
    async def fake(stage,payload,settings):
        calls.append(stage)
        assert "schema" not in payload and "catalog" in payload
        if stage=="intent_delivery":
            if failure=="unsupported": return {"unsupported":"模型第一次没整理出来"}
            if failure=="format": raise ReferenceFormatError("格式不完整")
            parts=deepcopy(PLANS[case_id])
            if failure=="binding":
                if case_id=="Q03":
                    parts[0]["metrics"][2]["joins"]=[]
                else:
                    parts[0]["metrics"][2]["value"]="unbound.qty"
            return {"intent":{"parts":parts}}
        assert stage=="intent_delivery_repair"
        if failure=="binding":
            assert payload["action"]=="patch"
            assert [part["index"] for part in payload["failed_parts"]]==[0]
            return {"repairs":[{"index":0,"part":PLANS[case_id][0]}]}
        assert payload["action"]=="submit"
        return {"intent":{"parts":PLANS[case_id]}}
    app=create_app(tmp_path/"history.db",reference_model=fake,enable_reference_intent=True,
                   enable_reference_delivery=True)
    with TestClient(app,base_url="http://127.0.0.1") as client:
        base=f"/api/evaluation/datasets/{did}/cases"
        resp=client.post(base+"/suggest-sql",json={"question":selected["question"],
            "answer_format":"table","draft_id":"a"*32})
        assert resp.status_code==200,resp.text
        out=resp.json()
        assert out["engine"]=="structured-delivery"
        assert out["preview"]["ready"],out
        rows=[tuple(map(tuple,part["expected_result"]["rows"])) for part in out["preview"]["checks"]]
        assert [sorted(part,key=repr) for part in rows]==[sorted(part,key=repr) for part in oracle(data,selected)]
    assert len(calls)==(1 if failure=="good" else 2)


@pytest.mark.parametrize("which",["unresolved","condition_dropped"])
def test_delivery_never_uses_free_sql_or_drops_the_analytical_scope(tmp_path,which):
    from copy import deepcopy
    from fastapi.testclient import TestClient
    from datalens.sources import SourceStore
    from datalens.evaluation.datasets import EvaluationDatasetStore
    from datalens.web import create_app

    db=fixture(tmp_path,True)
    src=SourceStore(tmp_path/"sources")
    source=src.import_file("sales.db",db.read_bytes(),name="隔离")
    did=EvaluationDatasetStore(tmp_path/"evaluation_sets",src).create(source["id"],"负向")["id"]
    instances=[]
    fixed=deepcopy(PLANS["Q05"][0])
    async def fake(stage,payload,settings):
        instances.append(stage)
        if which=="unresolved":
            return {"unsupported":"先让用户写一条 SQL"}
        if stage=="intent_delivery":
            invalid=deepcopy(fixed)
            invalid["metrics"][0]["value"]="unknown.amount"
            return {"intent":{"parts":[invalid]}}
        changed=deepcopy(fixed)
        changed["where"]=changed["where"][1:]
        return {"repairs":[{"index":0,"part":changed}]}
    app=create_app(tmp_path/"history.db",reference_model=fake,enable_reference_intent=True,
                   enable_reference_delivery=True)
    with TestClient(app,base_url="http://127.0.0.1") as client:
        base=f"/api/evaluation/datasets/{did}"
        row=client.post(base+"/cases/suggest-sql",json={
            "question":"筛选存在成功付款的取消记录，逐单给金额","answer_format":"table","draft_id":"b"*32})
        assert row.status_code==200,row.text
        assert row.json()["preview"]["preview_id"] is None
        assert not row.json()["preview"]["ready"]
        assert client.get(base).json()["dataset"]["cases"]==[]
    assert instances==["intent_delivery","intent_delivery_repair"]
