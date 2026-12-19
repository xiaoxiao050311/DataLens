"""Frozen synthetic regression fixtures for deterministic reference compilation."""
from __future__ import annotations

import json
from pathlib import Path
import sqlite3

import pytest

from datalens.evaluation.datasets import execute_reference_sql, EvaluationDatasetError
from datalens.evaluation.reference_intent import compile_reference_intent, reference_intent_schema
DATA=json.loads(Path(__file__).with_name("reference_complex_acceptance_cases.json").read_text("utf-8"))


def fixture(root, contrast=False):
    data=root/"fixture.db"
    with sqlite3.connect(data) as db:
        db.executescript(DATA["fixture_sql"])
        if contrast:
            db.executescript(DATA["contrast_sql"])
    return data


def oracle(data,case):
    with sqlite3.connect(data) as db:
        return [tuple(map(tuple,db.execute(sql).fetchall())) for sql in case["oracle_sql"]]



def edge(table, left, right, kind="inner"):
    return {"table":table,"left":[left],"right":[right],"kind":kind}


def op(name, lhs, rhs=None):
    node={"op":name,"left":lhs}
    if rhs is not None: node["right"]=rhs
    return node


def col(ref): return {"col":ref}


def existence(table, outer, inner, where=(), negate=False):
    return {"op":"not_exists" if negate else "exists","table":table,
            "outer":outer,"inner":inner,"where":list(where)}


def part(label, source, groups, measures, *, joins=(), where=(), derived=()):
    return {"label":label,"source":source,"joins":list(joins),"where":list(where),"groups":list(groups),
            "metrics":list(measures),"derived":list(derived)}


def metric(name, aggregate, table, *, value=None, joins=(), where=(), zero=False):
    return {"as":name,"op":aggregate,"entity":table,"value":value,"joins":list(joins),"where":list(where),
            "zero":zero}


def date_is(month):
    return op("eq",{"month":"orders.day"},month)


paid = op("eq","orders.status","paid")
cancelled = op("eq","orders.status","cancelled")
successful = op("eq","payments.status","ok")
accepted = op("eq","returns.status","accepted")
positive = op("gt","items.qty",0)
price = op("not_null","items.price")
customer = edge("customers","orders.customer_id","customers.id")
items = edge("items","orders.id","items.order_id")
order_from_item = edge("orders","items.order_id","orders.id")
product = edge("products","items.product_id","products.id")
payments = edge("payments","orders.id","payments.order_id")
returns = edge("returns","items.id","returns.item_id")
status_has_any = existence("payments","orders.id","payments.order_id")
status_has_success = existence("payments","orders.id","payments.order_id",[successful])
qty_times_price = {"multiply":["items.qty","items.price"]}


PLANS = {
    "Q02":[
        part("按地区的有效销量","orders",[{"as":"region","by":"customers.region"}],[
            metric("orders","count","orders"),metric("units","sum","items",value="items.qty"),
            metric("amount","sum","items",value=qty_times_price),
        ],joins=[customer,items],where=[paid,date_is("2025-02"),positive,price]),
        part("未匹配客户的订单","orders",[],[metric("orders","count","orders")],
             where=[paid,date_is("2025-02"),existence("customers","orders.customer_id","customers.id",negate=True)]),
    ],
    "Q03":[
        part("逐月的支付覆盖","orders",[{"as":"month","by":{"month":"orders.day"}}],[
            metric("orders","count","orders"),metric("with_payment","count","orders",where=[status_has_any]),
            metric("paid_amount","sum","payments",value="payments.amount",joins=[payments],where=[successful],zero=True),
        ],where=[paid]),
    ],
    "Q04":[
        part("品类销量和退货","items",[{"as":"category","by":"products.category"}],[
            metric("sales_qty","sum","items",value="items.qty"),
            metric("return_qty","sum","returns",value="returns.qty",joins=[returns],where=[accepted],zero=True),
        ],joins=[order_from_item,product],where=[paid,positive],
             derived=[{"as":"net_qty","op":"subtract","left":"sales_qty","right":"return_qty"}]),
    ],
    "Q05":[
        part("有成功付款的取消订单","orders",[{"as":"order_id","by":"orders.id"}],[
            metric("success_amount","sum","payments",value="payments.amount",joins=[payments],where=[successful]),
        ],where=[cancelled,status_has_success]),
        part("孤立付款","payments",[],[metric("amount","sum","payments",value="payments.amount")],
             where=[successful,existence("orders","payments.order_id","orders.id",negate=True)]),
    ],
}


def grp(name, field):
    return {"as":name,"by":field}


def missing(ref):
    return op("null",ref)


def negative(ref):
    return op("lt",ref,0)


def count(ref, table, *where):
    return metric(ref,"count",table,where=where)


def distinct(ref, table, key, *where):
    return metric(ref,"count_distinct",table,value=key,where=where)


def total(ref, table, value, *where, joins=(), zero=False):
    return metric(ref,"sum",table,value=value,where=where,joins=joins,zero=zero)


def alone(label, table, condition):
    return part(label,table,[],[count("n",table,condition)])


def missing_relation(table, outer, inner):
    return existence(table,outer,inner,negate=True)


category=grp("category","products.category")
region=grp("region","customers.region")
month=grp("month",{"month":"orders.day"})
order_id=grp("order_id","orders.id")
order_status=grp("state","orders.status")
payments_status=grp("state","payments.status")
payment_to_order=edge("orders","payments.order_id","orders.id")
item_to_order=edge("orders","items.order_id","orders.id",kind="left")
orders_from_customer=edge("orders","customers.id","orders.customer_id")
items_from_product=edge("items","products.id","items.product_id")
item_from_return=edge("items","returns.item_id","items.id")
accepted_items=op("eq","returns.status","accepted")
negative_present=missing_relation("payments","orders.id","payments.order_id")
not_success=existence("payments","orders.id","payments.order_id",[successful],negate=True)
no_customer=missing_relation("customers","orders.customer_id","customers.id")
no_product=missing_relation("products","items.product_id","products.id")
no_child=missing_relation("items","orders.id","items.order_id")

PLANS.update({
 "Q01":[
     alone("客户姓名空白","customers",op("blank","customers.name")),
     alone("订单找不到客户","orders",no_customer),
     alone("明细找不到商品","items",no_product),
     alone("负数量明细","items",negative("items.qty")),
     alone("退货找不到明细","returns",missing_relation("items","returns.item_id","items.id")),
 ],
 "Q07":[part("商品覆盖","products",[category],[
     count("products","products"),
     count("no_items","products",missing_relation("items","products.id","items.product_id")),
     count("only_non_paid","products",
           existence("items","products.id","items.product_id"),
           existence("items","products.id","items.product_id",
                     [existence("orders","items.order_id","orders.id",[paid])],negate=True)),
 ])],
 "Q08":[part("逐客户对账","customers",[grp("customer_id","customers.id")],[
     count("orders","orders"),metric("success_count","count","payments",joins=[payments],where=[successful]),
     total("amount","payments","payments.amount",successful,joins=[payments],zero=True),
 ],joins=[orders_from_customer],where=[paid])],
 "Q10":[
     part("月度支付状态","payments",[month,payments_status],[
         count("payments","payments"),total("amount","payments","payments.amount"),
     ],joins=[payment_to_order]),
     part("孤立支付状态","payments",[payments_status],[
         count("payments","payments"),total("amount","payments","payments.amount"),
     ],where=[missing_relation("orders","payments.order_id","orders.id")]),
 ],
 "Q11":[part("逐单对账","orders",[order_id],[
     total("items_amount","items",qty_times_price,positive,price,joins=[items],zero=True),
     total("paid_amount","payments","payments.amount",successful,joins=[payments],zero=True),
 ],where=[paid],derived=[{"as":"difference","op":"subtract","left":"paid_amount","right":"items_amount"}])],
 "Q12":[
     part("标价和实际价格","items",[category],[
         count("below","items",op("lt","items.price",col("products.list_price"))),
         count("equal","items",op("eq","items.price",col("products.list_price"))),
         count("above","items",op("gt","items.price",col("products.list_price"))),
     ],joins=[order_from_item,product],where=[paid,positive,price]),
     part("单价缺失","items",[],[count("missing","items")],joins=[order_from_item],
          where=[paid,positive,missing("items.price")]),
 ],
 "Q14":[part("按订单状态完整性","orders",[order_status],[
     count("no_items","orders",no_child),count("no_customer","orders",no_customer),count("no_payment","orders",negative_present),
 ])],
 "Q15":[part("品类退货","returns",[category],[
     distinct("lines","items","items.id"),
     total("accepted","returns","returns.qty",accepted,zero=True),
     total("rejected","returns","returns.qty",op("eq","returns.status","rejected"),zero=True),
 ],joins=[item_from_return,product,order_from_item],where=[paid])],
 "Q16":[part("地区与品类","orders",[region,category],[
     distinct("buyers","customers","customers.id"),distinct("orders","orders","orders.id"),
     total("units","items","items.qty"),
 ],joins=[customer,items,product],where=[paid,positive])],
 "Q17":[part("逐月逐方式","orders",[month,grp("method","payments.method")],[
     total("amount","payments","payments.amount",successful,zero=True),
     distinct("orders","orders","orders.id",successful),
     count("failures","payments",op("eq","payments.status","fail")),
 ],joins=[payments],where=[paid])],
 "Q18":[
     part("品类数据质量","items",[category],[
         count("negative","items",negative("items.qty")),count("zero","items",op("eq","items.qty",0)),
         count("no_price","items",missing("items.price"))
     ],joins=[product]),
     alone("未匹配商品","items",no_product),
 ],
 "Q19":[part("地区客户购买覆盖","customers",[region],[
     count("customers","customers"),
     count("no_paid","customers",existence("orders","customers.id","orders.customer_id",[paid],negate=True)),
     count("no_order","customers",missing_relation("orders","customers.id","orders.customer_id")),
 ])],
 "Q20":[
     part("月度品类和订单","orders",[month,category],[
         total("amount","items",qty_times_price),distinct("orders","orders","orders.id"),
     ],joins=[items,product],where=[paid,positive,price]),
     part("未匹配商品的明细金额","orders",[],[total("amount","items",qty_times_price,zero=True)],
          joins=[items],where=[paid,positive,price,no_product]),
 ],
 "Q22":[part("地区付款覆盖","orders",[region],[
     count("with_payment","orders",status_has_success),count("without_payment","orders",not_success),
     total("amount","payments","payments.amount",successful,joins=[payments],zero=True),
 ],joins=[customer],where=[paid])],
 "Q26":[
     part("订单状态和接受退货","orders",[order_status],[
         count("orders","orders"),count("ret_records","returns"),total("ret_qty","returns","returns.qty"),
     ],joins=[items,returns],where=[accepted]),
     part("孤立的接受退货","returns",[],[count("n","returns")],
          joins=[edge("items","returns.item_id","items.id","left"),item_to_order],
          where=[accepted,missing("orders.id")]),
 ],
 "Q27":[part("品类对照","orders",[category],[
     total("with_success","items",qty_times_price,status_has_success,zero=True),
     total("no_success","items",qty_times_price,not_success,zero=True),
 ],joins=[items,product],where=[paid,positive,price])],
 "Q28":[part("姓名空值的关联记录","customers",[region],[
     count("customers","customers"),count("orders","orders"),count("paid_orders","orders",paid),
 ],joins=[edge("orders","customers.id","orders.customer_id","left")],where=[op("blank","customers.name")])],
 "Q29":[part("净销售额","orders",[month],[
     total("sales","items",qty_times_price),
     total("returns","returns",{"multiply":["returns.qty","items.price"]},accepted,joins=[returns],zero=True),
 ],joins=[items],where=[paid,positive,price],
 derived=[{"as":"net","op":"subtract","left":"sales","right":"returns"}])],
 "Q30":[part("二月队列","orders",[],[
     count("orders","orders"),count("has_payment","orders",status_has_success),
     count("has_items","orders",existence("items","orders.id","items.order_id",[positive,price])),
     count("has_both","orders",status_has_success,existence("items","orders.id","items.order_id",[positive,price])),
 ],joins=[customer],where=[paid,date_is("2025-02")])],
})


def related(source,outer,inner,aggregate,value=None,where=(),joins=()):
    return {"related":{"source":source,"outer":outer,"inner":inner,"op":aggregate,"value":value,
                       "where":list(where),"joins":list(joins)}}


paid_order_for_customer=existence("orders","customers.id","orders.customer_id",[paid])
paid_orders_count=related("orders","customers.id","orders.customer_id","count",where=[paid])
first_paid=related("orders","customers.id","orders.customer_id","min","orders.day",[paid])
accepted_qty=related("returns","items.id","returns.item_id","sum","returns.qty",[accepted])
paid_jan=existence("orders","customers.id","orders.customer_id",[paid,date_is("2025-01")])
paid_feb=existence("orders","customers.id","orders.customer_id",[paid,date_is("2025-02")])
no_paid_jan=existence("orders","customers.id","orders.customer_id",[paid,date_is("2025-01")],negate=True)
no_paid_feb=existence("orders","customers.id","orders.customer_id",[paid,date_is("2025-02")],negate=True)
number_of_categories=related("items","orders.id","items.order_id","count_distinct","products.category",[positive],[product])

PLANS.update({
 "Q06":[
     part("地区复购","customers",[region],[
         count("buyers","customers"),count("repeat_buyers","customers",op("gte",paid_orders_count,2)),
         metric("orders","count","orders",joins=[orders_from_customer],where=[paid]),
     ],where=[paid_order_for_customer]),
     alone("没有客户的已完成订单","orders",{"op":"all","children":[paid,no_customer]}),
 ],
 "Q09":[
     part("退货数量异常","items",[grp("item","items.id"),grp("original_qty","items.qty")],[
         total("return_qty","returns","returns.qty",accepted,joins=[returns]),
     ],where=[positive,op("gt",accepted_qty,col("items.qty"))]),
     alone("没有原明细的已接受退货","returns",{"op":"all","children":[accepted,missing_relation("items","returns.item_id","items.id")]}),
 ],
 "Q13":[part("非空地区首购","customers",[region],[
     count("customers_with_purchase","customers"),count("jan","customers",op("eq",{"month_of":first_paid},"2025-01")),
     count("feb","customers",op("eq",{"month_of":first_paid},"2025-02")),
 ],where=[op("not_null","customers.region"),paid_order_for_customer])],
 "Q21":[part("标价分桶与销量","products",[
     grp("bucket",{"bucket":{"by":"products.list_price","threshold":50,"below":"低价","otherwise":"其他"}})
 ],[
     count("products","products"),
     count("sold_products","products",existence("items","products.id","items.product_id",[
         positive,existence("orders","items.order_id","orders.id",[paid])])),
     total("sold_qty","items","items.qty",paid,positive,joins=[items_from_product,order_from_item],zero=True),
 ])],
 "Q23":[
     part("跨月客户集合","customers",[],[
         count("jan_only","customers",paid_jan,no_paid_feb),count("feb_only","customers",paid_feb,no_paid_jan),
         count("both","customers",paid_jan,paid_feb),
     ]),
     part("两月都有的客户支付","customers",[month],[
         total("success_amount","payments","payments.amount"),
     ],joins=[orders_from_customer,payments],where=[paid,paid_jan,paid_feb,successful,
                                                op("in",{"month":"orders.day"},["2025-01","2025-02"])]),
 ],
 "Q24":[
     part("多品类订单明细","orders",[order_id],[
         distinct("categories","products","products.category"),total("positive_qty","items","items.qty"),
     ],joins=[items,product],where=[paid,positive,op("gte",number_of_categories,2)]),
     alone("多品类订单数","orders",{"op":"all","children":[paid,op("gte",number_of_categories,2)]}),
 ],
 "Q25":[part("四类孤立记录","orders",[],[
     count("orders","orders",no_customer),
     {**count("items","items",missing_relation("orders","items.order_id","orders.id")),"source":"items"},
     {**count("payments","payments",missing_relation("orders","payments.order_id","orders.id")),"source":"payments"},
     {**count("returns","returns",missing_relation("items","returns.item_id","items.id")),"source":"returns"},
 ])],
})


@pytest.mark.parametrize("case_id",sorted(PLANS))
@pytest.mark.parametrize("contrast",[False,True])
def test_regression_plans_match_independent_oracle_on_two_databases(tmp_path,case_id,contrast):
    case=next(item for item in DATA["cases"] if item["id"]==case_id)
    path=fixture(tmp_path,contrast)
    statements=compile_reference_intent({"parts":PLANS[case_id]},reference_intent_schema(path))
    actual=[tuple(map(tuple,execute_reference_sql(path,item["sql"])["rows"])) for item in statements]
    expected=oracle(path,case)
    assert [sorted(group,key=repr) for group in actual] == [sorted(group,key=repr) for group in expected]


def test_compiler_does_not_guess_unproven_association_or_measure_grain(tmp_path):
    data=fixture(tmp_path)
    schema=reference_intent_schema(data)
    unsafe=part("错误粒度","orders",[{"as":"category","by":"products.category"}],
        [metric("total_order_records","count","orders")],joins=[items,product])
    with pytest.raises(EvaluationDatasetError,match="粒度"):
        compile_reference_intent({"parts":[unsafe]},schema)
    unsafe=part("错误计数对象","orders",[],
        [metric("amount","sum","orders",value="items.qty")],joins=[items])
    with pytest.raises(EvaluationDatasetError,match="粒度"):
        compile_reference_intent({"parts":[unsafe]},schema)



@pytest.mark.parametrize("contrast",[False, True])
def test_isolated_one_click_route_compiles_without_manual_preview(tmp_path,contrast):
    from fastapi.testclient import TestClient
    from datalens.sources import SourceStore
    from datalens.evaluation.datasets import EvaluationDatasetStore
    from datalens.web import create_app

    source=fixture(tmp_path,contrast)
    sources=SourceStore(tmp_path/"sources")
    imported=sources.import_file("sales.db",source.read_bytes(),name="隔离双库")
    did=EvaluationDatasetStore(tmp_path/"evaluation_sets",sources).create(imported["id"],"测试")["id"]
    stages=[]
    async def model(stage,payload,settings):
        stages.append(stage)
        assert stage=="intent"
        assert payload["schema"]["orders"]["key"]==["id"]
        assert "rows" not in payload
        if payload["question"]=="需要未建立口径":
            return {"unsupported":"未定义有效退款比例的分母。"}
        return {"intent":{"parts":PLANS["Q03"]}}
    app=create_app(tmp_path/"history.db",reference_model=model,enable_reference_intent=True)
    case=next(item for item in DATA["cases"] if item["id"]=="Q03")
    base=f"/api/evaluation/datasets/{did}/cases"
    with TestClient(app,base_url="http://127.0.0.1") as client:
        result=client.post(base+"/suggest-sql",json={"question":case["question"],"answer_format":"table","draft_id":"a"*32})
        assert result.status_code==200,result.text
        out=result.json()
        assert out["engine"]=="structured-intent"
        assert out["preview"]["ready"]
        confirmed=client.post(base+"/confirm",json={
            "answer_format":"table","draft_id":"a"*32,"preview_id":out["preview"]["preview_id"],"business_reviewed": True, "confirmed":True})
        assert confirmed.status_code==200,confirmed.text
        saved=client.get(f"/api/evaluation/datasets/{did}").json()["dataset"]["cases"]
        assert len(saved)==1
        assert tuple(map(tuple,saved[0]["expected_result"]["rows"]))==oracle(source,case)[0]
        rejected=client.post(base+"/suggest-sql",json={"question":"需要未建立口径","answer_format":"table","draft_id":"b"*32})
        assert rejected.status_code==200
        assert rejected.json()["coverage_unverified"] is True
        assert rejected.json()["preview"]["preview_id"] is None
        assert "分母" in rejected.json()["preview"]["reason"]
        assert len(client.get(f"/api/evaluation/datasets/{did}").json()["dataset"]["cases"])==1
    assert stages==["intent","intent"]



@pytest.mark.parametrize(("predicate","why"),[
    (op("eq",{"month":"orders.day"},"02"),"YYYY-MM"),
    (op("eq",{"month":"orders.day"},"2024-02"),"年份"),
    (op("eq","orders.status","completed"),"状态编码"),
])
def test_nonexistent_scope_never_becomes_a_valid_zero(tmp_path,predicate,why):
    from datalens.evaluation.reference_facts import reference_facts
    data=fixture(tmp_path)
    plan={"parts":[part("范围","orders",[],[count("n","orders")],where=[predicate])]}
    with pytest.raises(EvaluationDatasetError,match=why):
        compile_reference_intent(plan,reference_intent_schema(data),facts=reference_facts(data),question="二月已完成订单有多少")



