"""Offline evidence that diagnosis separates the stages without executing SQL."""
from asyncio import run
from copy import deepcopy
from pathlib import Path
import sys

import pytest

sys.path.insert(0,str(Path(__file__).parent))
from reference_intent_diagnostic import analyze_binding, analyze_meaning, diagnose
from test_reference_intent import PLANS, DATA, fixture
from datalens.evaluation.reference_facts import reference_facts
from datalens.evaluation.reference_generation import _object
from datalens.evaluation.reference_intent import reference_intent_schema


@pytest.mark.parametrize(("case_id","kind"),[
    ("Q01","naming"),("Q02","binding"),("Q03","grain"),("Q04","format"),
    ("Q06","binding"),("Q21","binding"),("Q23","naming"),("Q25","naming"),
])
def test_recreated_v8_failure_class_is_isolated_and_redacted(tmp_path,monkeypatch,case_id,kind):
    from datalens.evaluation import datasets
    def must_not_call(*args,**kwargs):
        raise AssertionError("L0 diagnostics must not execute proposed SQL")
    monkeypatch.setattr(datasets,"execute_reference_sql",must_not_call)
    source=fixture(tmp_path,contrast=True)
    schema,facts=reference_intent_schema(source),reference_facts(source)
    selected=next(case for case in DATA["cases"] if case["id"]==case_id)
    payload={"intent":{"parts":deepcopy(PLANS[case_id])}}
    first=payload["intent"]["parts"][0]
    if kind=="naming":
        first["metrics"][0]["as"]=""
    elif kind=="binding":
        first["metrics"][0]["where"]=[{"op":"eq","left":"badref.unbound","right":"synthetic-private-value-to-redact"}]
    elif kind=="grain":
        first["metrics"][2]["entity"]="orders"

    async def model(data,settings):
        assert not set(data) & {"rows","response","oracle","sql"}
        if kind=="format":
            return _object("这次没有有效 JSON。")
        return payload
    record=run(diagnose("binding",selected,model,None,schema,facts))
    assert record["first_failure"]==kind
    assert selected["question"] not in repr(record)
    assert "synthetic-private-value-to-redact" not in repr(record)
    if kind=="format":
        assert "replay" not in record
    else:
        assert "metrics" in record["path"]
        replay=analyze_binding(record["replay"],schema,facts,selected["question"])
        assert replay["first_failure"]==kind
        if kind=="binding":
            assert record["received_field"]=="badref.unbound"
            assert "orders.id" in record["visible_fields"] or record["visible_fields"]


def test_meaning_is_for_humans_not_mistaken_for_correctness():
    record=analyze_meaning({"results":[{"name":"成功支付","group_by":"地区","shared":"匹配客户",
        "metrics":[{"name":"金额","entity":"付款记录","criteria":"只计成功，不显示 1234@example.test"}]}],
        "unclear":[]})
    assert record["first_failure"] is None
    assert record["semantic_verdict"]=="needs_independent_review"
    assert "1234@example.test" not in repr(record)



def test_meaning_accepts_named_result_map_and_filter_clauses():
    value={"results":{"按地区":{"group_by":["地区"],"shared":["只算已完成订单"],"metrics":{"成功金额":{
        "entity":"付款项","criteria":["仅成功","排除找不到原单的付款"]}}}},"unclear":"无"}
    result=analyze_meaning(value)
    assert result["first_failure"] is None
    assert result["semantic_verdict"]=="needs_independent_review"
    assert result["meaning"][0]["metrics"][0]["criteria"]=="仅成功；排除找不到原单的付款"
    assert result["unclear"]==[]


def test_missing_details_preserve_readable_partial_meaning_but_never_claim_pass():
    value={"results":[{"name":"按地区","group_by":"地区","shared":"已完成订单","metrics":[
        {"name":"订单数","entity":"独立订单","criteria":"只计有任意支付记录的订单"},
        {"name":"成功金额","entity":"付款项"},
    ]}]}
    result=analyze_meaning(value)
    assert result["first_failure"]=="meaning_incomplete"
    assert "$.results[0].metrics[1].criteria" in result["missing"]
    assert "任意支付" in repr(result["meaning"])


def test_plain_business_note_preserves_meaning_but_ignores_sql_and_secrets():
    from reference_intent_diagnostic import analyze_meaning_lite
    text="按品类分组：已接受退货只统计原订单已完成。\nSELECT 42\n邮件 demo@example.test"
    result=analyze_meaning_lite(text)
    assert result["first_failure"] is None
    assert result["semantic_verdict"]=="needs_independent_review"
    assert "品类分组" in result["business_note"]
    assert "SELECT" not in result["business_note"]
    assert "demo@" not in result["business_note"]
    assert analyze_meaning_lite("SELECT 42")["first_failure"]=="meaning_format"
