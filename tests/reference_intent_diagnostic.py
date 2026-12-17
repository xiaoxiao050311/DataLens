"""Isolated L0 diagnostics: model/stub intent only; no query, confirm or case writes.

The two phases are independently selected; one live invocation is exactly one
provider request per selected synthetic case, with no retry.
"""
from __future__ import annotations

import argparse
import asyncio
from collections import Counter
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import tempfile

os.environ["PYTHON_DOTENV_DISABLED"]="1"

from datalens.agent import create_llm_client
from datalens.evaluation.datasets import EvaluationDatasetError
from datalens.evaluation.reference_facts import reference_facts
from datalens.evaluation.reference_generation import ReferenceFormatError, _object, reference_model
from datalens.evaluation.reference_intent import Compiler, compile_reference_intent, reference_intent_schema
from reference_complex_acceptance import DATA, fixture

_DEFAULT="Q01,Q02,Q03,Q04,Q06,Q21,Q23,Q25"
_MEANING=(
    "只说明这道业务评估题的含义，不生成 SQL，不填数据库字段名，不计算任何值。"
    "请用中文列出每份结果的分组，以及共同条件和每个指标各自的计数对象、纳入条件，不得遗漏原题独立要求。"
    "如果不能从题目和来源的已知事实确定某个业务定义，标出需要澄清的点，不要猜。"
    '只返回 {"results":[{"name":"结果","group_by":"分组或无分组","shared":"共同条件",'
    '"metrics":[{"name":"指标","entity":"计算对象","criteria":"此指标独立的范围和条件"}]}],"unclear":[]}。'
)
_MEANING_LITE=(
    "用简短业务语言复述这道题。每份结果一条：按什么分组、每个指标计算什么对象、"
    "共同筛选和哪些指标拥有额外筛选。不要写 SQL、字段名、JSON 或计算结果。"
    "只有影响答案而来源又不能决定的业务定义才列为疑问；不要把实现细节或谨慎提示列为疑问。"
    "尽量在 220 字内，但不能因为长度遗漏独立要求。"
)

_SAFE_KEYS=set((
    "intent unsupported parts label source joins where groups metrics derived as by op left right kind table entity "
    "value zero ref outer inner children col month month_of bucket threshold below otherwise related count "
    "multiply results name group_by shared entity criteria unclear"
).split())
_ENUMS=set((
    "count count_distinct min max sum avg left inner exists not_exists null not_null blank eq neq gt gte lt lte "
    "in any all subtract add"
).split())
_WORD=re.compile(r"^(?:[A-Za-z_]\w{0,31}\.)?[A-Za-z_]\w{0,31}$")
_DATE=re.compile(r"^[12][0-9]{3}-[01][0-9]$")
_SENSITIVE=re.compile(r"https?://\S+|[\w.+-]+@[\w.-]+\.[a-z]{2,}|(?:Bearer|sk[-_]|token=|api[_ -]?key[:=])\S+|[A-Za-z0-9]{28,}", re.I)


def _paths(value,path="$",output=None):
    if output is None:
        output={}
    if isinstance(value,(dict,list)):
        output[id(value)]=path
    if isinstance(value,dict):
        for key, child in value.items():
            _paths(child, path+"."+(key if key in _SAFE_KEYS else "[unknown]"), output)
    if isinstance(value,list):
        for i,child in enumerate(value):
            _paths(child,f"{path}[{i}]",output)
    return output


class TraceCompiler(Compiler):
    def __init__(self,schema,facts,question,plan):
        super().__init__(schema,facts,question)
        self.paths=_paths(plan)
        self.active=[]
        self.first=None

    @contextmanager
    def at(self,node,sub=""):
        path=self.paths.get(id(node))
        if path is None:
            path=(self.active[-1]+sub) if self.active else "$"
        self.active.append(path)
        try:
            yield
        except EvaluationDatasetError as issue:
            if self.first is None:
                self.first={"path":path,"detail":str(issue)}
            raise
        finally:
            self.active.pop()

    def part(self,spec):
        with self.at(spec):
            return super().part(spec)

    def metric(self,source,base_joins,base_filters,groups,metric,n):
        with self.at(metric):
            return super().metric(source,base_joins,base_filters,groups,metric,n)

    def predicate(self,node,tables,aliases=None,depth=0):
        with self.at(node,".where"):
            return super().predicate(node,tables,aliases,depth)

    def column(self,reference,tables):
        with self.at(reference,".field"):
            try:
                return super().column(reference,tables)
            except EvaluationDatasetError:
                known={f"{t}.{c}" for t in tables for c in self.schema.get(t,{}).get("columns",{})}
                self.first={"path":self.active[-1], "visible_fields":sorted(known)[:40],
                            "received_field":reference if isinstance(reference,str) and _WORD.fullmatch(reference) else "[redacted]"}
                raise

    def expr(self,value,tables,aliases=None,**options):
        # The regular compiler decides the diagnostic; tracing only adds path.
        with self.at(value,".value"):
            return super().expr(value,tables,aliases,**options)


def _bad_kind(message):
    if "粒度" in message:
        return "grain"
    if "字段" in message:
        return "binding"
    if "名称" in message or "列名" in message:
        return "naming"
    if "状态编码" in message or "年份" in message or "YYYY-MM" in message:
        return "literal"
    return "structure"


def analyze_binding(value,schema,facts,question):
    if not isinstance(value,dict) or set(value)-{"intent","unsupported"}:
        return {"first_failure":"structure","path":"$","detail":"模型未按意图包装返回"}
    if value.get("unsupported"):
        return {"first_failure":"unsupported","path":"$.unsupported","detail":"模型未认为题意可确定表达"}
    plan=value.get("intent")
    try:
        compiled=compile_reference_intent(plan,schema,facts=facts,question=question)
    except EvaluationDatasetError as issue:
        trace={"path":"$.intent"}
        if isinstance(plan,dict) and isinstance(plan.get("parts"),list):
            tracer=TraceCompiler(schema,facts,question,plan)
            try:
                for part in plan["parts"]:
                    tracer.part(part)
            except EvaluationDatasetError:
                trace=tracer.first or trace
        return {**trace,"first_failure":_bad_kind(str(issue)),"detail":str(issue)}
    return {"first_failure":None,"compiled_outputs":len(compiled),"semantic_verdict":"not_assessed"}


def redacted_replay(value,schema,facts):
    """Keep fixture identifiers and safe enums, not arbitrary model text or SQL."""
    fields={f"{t}.{c}" for t,meta in schema.items() for c in meta.get("columns",{})}
    tables=set(schema)
    codes={item for group in facts.get("codes",{}).values()
           for field in group.values() for item in field.get("values",[])}
    known=fields|tables|codes|_ENUMS
    labels={}
    masked=[]
    shape=[]
    def visit(node,key,path):
        nonlocal labels
        if len(shape)<320:
            shape.append({"path":path,"type":type(node).__name__,
                          **({"enum":node} if isinstance(node,str) and node in known else {})})
        if isinstance(node,dict):
            out={}
            for i,(label,child) in enumerate(node.items()):
                safe=label if label in _SAFE_KEYS else f"unknown_key_{i}"
                pos=path+"."+safe
                if safe!=label:
                    masked.append(pos)
                label_role = safe in {"left","right"} and node.get("op") in ("add","subtract")
                out[safe]=visit(child,"as" if label_role else safe,pos)
            return out
        if isinstance(node,list):
            return [visit(item,key,f"{path}[{i}]") for i,item in enumerate(node)]
        if isinstance(node,str):
            if node in known or _DATE.fullmatch(node) or key in {"left","right","value","by","outer","inner","col","month","source","entity","table"} and _WORD.fullmatch(node) and "." in node:
                return node
            if key in {"label","as","below","otherwise"}:
                if not (0 < len(node.strip()) <= 60) or any(ord(c)<32 for c in node):
                    masked.append(path)
                    return "" if not node.strip() else "X"*61
                if node not in labels:
                    labels[node]=f"label_{len(labels)+1}"
                masked.append(path)
                return labels[node]
            masked.append(path)
            return "[redacted]"
        return node
    replay=visit(value,"","$")
    return replay,shape,masked


def _brief(value,label):
    if not isinstance(value,str) or not value.strip():
        raise ValueError(label)
    return _SENSITIVE.sub("[已隐藏]", " ".join(value.split()))[:180]


def _named_blocks(value):
    if isinstance(value,list):
        return value
    if isinstance(value,dict) and value and all(isinstance(item,dict) for item in value.values()):
        return [{"name":name,**item} for name,item in value.items()]
    return []


def _clauses(value,path):
    if isinstance(value,list) and value:
        return "；".join(_brief(item,path) for item in value)
    if isinstance(value,dict) and value and all(isinstance(key,str) for key in value):
        if any(not isinstance(sub,(str,list)) for sub in value.values()):
            raise ValueError(path)
        return "；".join(_brief(key,path)+"："+_clauses(sub,path) for key,sub in value.items())
    return _brief(value,path)


def analyze_meaning(answer):
    if not isinstance(answer,dict):
        return {"first_failure":"meaning_format","path":"$.results","semantic_verdict":"not_assessed"}
    sections=_named_blocks(answer.get("results"))
    if not sections:
        return {"first_failure":"meaning_format","path":"$.results","semantic_verdict":"not_assessed"}
    complete=[]
    missing=[]

    def fields(obj,keys,path):
        out={}
        for key in keys:
            name=path+"."+key
            try:
                out[key]=_clauses(obj.get(key),name)
            except ValueError:
                missing.append(name)
        return out

    for i,item in enumerate(sections):
        path=f"$.results[{i}]"
        if not isinstance(item,dict):
            missing.append(path)
            continue
        metrics=[]
        blocks=_named_blocks(item.get("metrics"))
        if not blocks:
            missing.append(path+".metrics")
        for j,metric in enumerate(blocks):
            metric_path=f"{path}.metrics[{j}]"
            if not isinstance(metric,dict):
                missing.append(metric_path)
                continue
            metrics.append(fields(metric,("name","entity","criteria"),metric_path))
        complete.append({**fields(item,("name","group_by","shared"),path),"metrics":metrics})
    uncertainty=answer.get("unclear",[])
    if isinstance(uncertainty,str):
        uncertainty=[] if uncertainty.strip().rstrip("。.") in {"","无","没有","无不明确"} else [uncertainty]
    if not isinstance(uncertainty,list):
        uncertainty=[]
        missing.append("$.unclear")
    notes=[]
    for i,item in enumerate(uncertainty):
        try:
            notes.append(_brief(item,f"$.unclear[{i}]"))
        except ValueError:
            missing.append(f"$.unclear[{i}]")
    return {"first_failure":"meaning_incomplete" if missing else None,"meaning":complete,"unclear":notes,
            "missing":missing,"semantic_verdict":"needs_independent_review"}


def analyze_meaning_lite(value):
    if not isinstance(value,str):
        return {"first_failure":"meaning_format","path":"$","semantic_verdict":"not_assessed"}
    fence=chr(96)*3
    value=re.sub(fence+r"[\s\S]*?"+fence,"",value)
    lines=[line.strip() for line in value.splitlines() if line.strip()
           and not re.match(r"\s*(?:[-*]\s*)?(?:SELECT\b|WITH\b|INSERT\b|UPDATE\b|DELETE\b)",line,re.I)]
    note=_SENSITIVE.sub("[已隐藏]","\n".join(lines)).strip()
    if not note:
        return {"first_failure":"meaning_format","path":"$","semantic_verdict":"not_assessed"}
    return {"first_failure":"meaning_incomplete" if len(note)>1400 else None,
            "business_note":note[:1400],"truncated":len(note)>1400,"semantic_verdict":"needs_independent_review"}


async def meaning_model(payload,settings,*,lite=False):
    from starlette.concurrency import run_in_threadpool
    def request():
        client=create_llm_client(settings,timeout=45)
        try:
            raw=client.messages.create(model=settings.model,max_tokens=2200,system=_MEANING_LITE if lite else _MEANING,
                messages=[{"role":"user","content":json.dumps(payload,ensure_ascii=False)}])
            public_text="".join(block.text for block in raw.content if getattr(block,"type","")=="text")
            return public_text if lite else _object(public_text)
        finally:
            close=getattr(client,"close",None)
            if close:
                close()
    return await run_in_threadpool(request)


async def diagnose(phase,case,model,settings,schema,facts):
    row={"id":case["id"],"phase":phase}
    payload={"question":case["question"],"schema":schema,"facts":facts}
    if phase=="binding":
        payload["answer_format"]="table"  # The production intent request, unchanged.
    try:
        output=await model(payload,settings)
    except ReferenceFormatError:
        return {**row,"first_failure":"format","detail":"模型未提交可解析结构；不保留原始文本"}
    except Exception as exc:
        return {**row,"first_failure":"provider","kind":type(exc).__name__}
    if phase=="meaning":
        return {**row,**analyze_meaning(output)}
    if phase=="meaning-lite":
        return {**row,**analyze_meaning_lite(output)}
    try:
        replay,shape,masked=redacted_replay(output,schema,facts)
        check=analyze_binding(output,schema,facts,case["question"])
    except (TypeError,ValueError,RecursionError):
        return {**row,"first_failure":"structure","path":"$","detail":"模型返回的结构类型无法核对"}
    return {**row,**check,"shape":shape,"replay":replay,"redacted_paths":masked[:80],
            "replay_note":"只复现结构；若文字被脱敏，不用于判定题意或值"}


async def main_async(args,case_list,emit):
    with tempfile.TemporaryDirectory(prefix="datalens-intent-l0-") as temp:
        # Only the repository's known synthetic seed creates the diagnostic DB.
        # No app, no source import, no business query and no dataset endpoint.
        data=fixture(Path(temp),contrast=args.contrast)
        schema,facts=reference_intent_schema(data),reference_facts(data)
        if args.replay:
            cases={case["id"]:case for case in case_list}
            for line in args.replay.read_text(encoding="utf-8").splitlines():
                entry=json.loads(line)
                if entry.get("id") not in cases or "replay" not in entry:
                    continue
                check=analyze_binding(entry["replay"],schema,facts,cases[entry["id"]]["question"])
                emit({"id":entry["id"],"phase":"replay",**check,"original_first_failure":entry.get("first_failure")})
            return
        if args.fixture:
            from test_reference_intent import PLANS
            async def mock(payload,settings):
                if args.phase=="binding":
                    return {"intent":{"parts":PLANS[case["id"]]}}
                if args.phase=="meaning-lite":
                    return "仅为夹具：按地区比较记录数。这是形状测试，不代表实际口径。"
                return {"results":[{"name":"仅为夹具","group_by":"不代表真实判断","shared":"不代表真实判断",
                                    "metrics":[{"name":"占位对象","entity":"离线","criteria":"形状测试"}]}],
                        "unclear":[]}
            settings,model=None,mock
        else:
            from datalens.model_catalog import ModelCatalogStore
            settings,_=ModelCatalogStore(args.settings_file).current()
            async def binding(payload,settings):
                return await reference_model("intent",payload,settings)
            async def meaning(payload,settings):
                return await meaning_model(payload,settings,lite=args.phase=="meaning-lite")
            model=binding if args.phase=="binding" else meaning
        for case in case_list:
            emit(await diagnose(args.phase,case,model,settings,schema,facts))


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    modes=parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--fixture",action="store_true")
    modes.add_argument("--live",action="store_true",help="exactly one configured-provider request per synthetic case")
    modes.add_argument("--replay",type=Path)
    parser.add_argument("--settings-file",type=Path)
    parser.add_argument("--phase",choices=("binding","meaning","meaning-lite"),default="binding")
    parser.add_argument("--ids",default=_DEFAULT)
    parser.add_argument("--contrast",action="store_true")
    parser.add_argument("--output",type=Path,required=True)
    args=parser.parse_args()
    ids={token.strip() for token in args.ids.split(",") if token.strip()}
    selected=[case for case in DATA["cases"] if case["id"] in ids]
    if not selected or len(selected)!=len(ids):
        parser.error("unknown or empty synthetic selection")
    if args.live and (args.settings_file is None or not args.settings_file.is_file()):
        parser.error("live mode requires --settings-file pointing to an existing model catalog")
    if not args.live and args.settings_file is not None:
        parser.error("settings are not read in offline modes")
    counts=Counter()
    with args.output.open("x",encoding="utf-8") as report:
        def emit(row):
            report.write(json.dumps(row,ensure_ascii=False)+"\n")
            report.flush()
            counts[row["first_failure"] or "no_structural_failure"]+=1
            print(row["id"],row["phase"],row["first_failure"] or "no_structural_failure",flush=True)
        asyncio.run(main_async(args,selected,emit))
    print(dict(counts), "semantic success not counted",flush=True)


if __name__=="__main__":
    main()
