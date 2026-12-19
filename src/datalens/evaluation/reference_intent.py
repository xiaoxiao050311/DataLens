"""Compile a deliberately closed analytical intent, not model-authored SQL.

Every metric has its own entity grain and additional conditions. Shared
filters select the report cohort; measure filters cannot change other metrics.
"""
from __future__ import annotations

from contextlib import closing
import json
import math
from pathlib import Path
import sqlite3
import re
from time import perf_counter
from uuid import uuid4

from ..guardrails import MAX_SQL_CHARS
from .datasets import EvaluationDatasetError, MAX_PREVIEW_COLUMNS, check_reference_draft_budget


_BOUNDS = "参考答案无法确定地编译："


def _invalid(reason):
    raise EvaluationDatasetError(_BOUNDS + reason)


def _quote(value):
    return '"' + value.replace('"', '""') + '"'


def _array(value):
    if not isinstance(value, list):
        _invalid("分析结构缺少明确的列表。")
    return value


def _fields(value, allowed, required=()):
    if (not isinstance(value, dict) or set(value) - set(allowed) or not set(required) <= value.keys()):
        _invalid("分析结构存在不支持或缺少的字段。")
    return value


def _name(value):
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= 60 or any(ord(ch) < 32 for ch in value):
        _invalid("组、指标或结果名称不明确。")
    return value.strip()


def _literal(value):
    if type(value) is bool:
        return "1" if value else "0"
    if type(value) is int and -(2**63) <= value < 2**63:
        return str(value)
    if type(value) is float and math.isfinite(value):
        return repr(value)
    if isinstance(value, str) and len(value) <= 256 and not any(ord(ch) < 32 for ch in value):
        return "'" + value.replace("'", "''") + "'"
    _invalid("筛选值不是可验证的数字、布尔或短文本；空值请使用专门条件。")


def reference_intent_schema(path: Path) -> dict:
    """Read metadata only. A compiled path never guesses uniqueness from row samples."""
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    output = {}
    weight = 0
    with closing(sqlite3.connect(uri, uri=True, timeout=1)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        deadline=perf_counter()+2.0
        db.set_progress_handler(lambda: int(perf_counter()>=deadline),1000)
        names = db.execute("SELECT name FROM sqlite_master WHERE type='table' "
                           "AND name NOT LIKE 'sqlite_%' AND sql NOT LIKE 'CREATE VIRTUAL TABLE%' ORDER BY name").fetchall()
        for (table,) in names:
            rows = db.execute('SELECT name,type,pk,"notnull" FROM pragma_table_info(?)', (table,)).fetchall()
            keyed = [(name,kind,non_null) for name,kind,order,non_null in sorted(rows, key=lambda row: row[2]) if order]
            declared = [name for name,_,_ in keyed]
            unique = [declared] if declared else []
            has_primary_index=False
            for index,origin in db.execute('SELECT name,origin FROM pragma_index_list(?) WHERE "unique"=1 AND partial=0', (table,)):
                has_primary_index |= origin=="pk"
                fields = [name for (name,) in db.execute("SELECT name FROM pragma_index_info(?) ORDER BY seqno", (index,))]
                if fields and all(fields) and fields not in unique:
                    unique.append(fields)
            guaranteed=(keyed and all(non_null for _,_,non_null in keyed)) or (
                len(keyed)==1 and keyed[0][1].strip().upper()=="INTEGER" and not has_primary_index)
            output[table] = {"columns": {col:kind for col,kind,_,_ in rows},
                             "key": declared if guaranteed else [], "unique": unique}
            weight+=len(json.dumps({table:output[table]},ensure_ascii=False).encode("utf-8"))
            if weight>96*1024:
                _invalid("数据结构超过当前的核对预算。")
    return output


class Compiler:
    def __init__(self, schema, facts=None, question=""):
        self.schema = schema
        self.facts=facts or {}
        self.question=question
        self.exists_count = 0

    def table(self, name):
        if not isinstance(name, str) or name not in self.schema:
            _invalid("数据源中的实际表不匹配。")
        return name

    def column(self, reference, tables):
        if not isinstance(reference, str):
            _invalid("列必须明确到实际表和字段。")
        table, dot, field = reference.partition(".")
        if not dot or table not in tables or field not in self.schema[table]["columns"]:
            _invalid("引用了当前范围不存在的字段。")
        return table, field

    def column_sql(self, reference, tables, aliases):
        table, field = self.column(reference, tables)
        return f"{_quote(aliases.get(table, table))}.{_quote(field)}"

    def expr(self, value, tables, aliases=None, *, numeric=False, entity=None, depth=0):
        if depth > 6:
            _invalid("表达式嵌套过深，无法核实范围。")
        aliases = aliases or {}
        if isinstance(value, str):
            table, field = self.column(value, tables)
            if entity and table not in entity:
                _invalid("指标取值与声明的计数实体粒度不一致。")
            if numeric:
                affinity = self.schema[table]["columns"][field].upper()
                if not any(term in affinity for term in ("INT", "REAL", "FLOA", "DOUB", "NUM", "DEC")):
                    _invalid("要汇总的量没有明确数字类型。")
            return self.column_sql(value, tables, aliases)
        _fields(value, {"month", "multiply", "month_of", "bucket", "related"})
        if len(value) != 1:
            _invalid("不支持任意表达式；请选择一项已经定义的计算。")
        if "month" in value and not numeric:
            return "strftime('%Y-%m'," + self.column_sql(value["month"], tables, aliases) + ")"
        if "month_of" in value and not numeric and entity is None:
            nested=_fields(value["month_of"],{"related"},{"related"})
            if not isinstance(nested["related"],dict) or nested["related"].get("op") not in ("min","max"):
                _invalid("按首次或最晚月份划分需要明确的日期极值。")
            return "strftime('%Y-%m'," + self.expr(nested,tables,aliases,depth=depth+1) + ")"
        if "related" in value and entity is None:
            return self.related(value["related"], tables, aliases, depth+1)
        if "bucket" in value and not numeric and entity is None:
            row=_fields(value["bucket"],{"by","threshold","below","otherwise"},
                        {"by","threshold","below","otherwise"})
            if type(row["threshold"]) not in (int,float) or not isinstance(row["by"],str):
                _invalid("分桶需要实际数字列和一个明确阈值。")
            column=self.expr(row["by"],tables,aliases,numeric=True,depth=depth+1)
            below,otherwise=_name(row["below"]),_name(row["otherwise"])
            if below==otherwise:
                _invalid("分桶后的两个组必须有不同的名称。")
            return f"(CASE WHEN {column} < {_literal(row['threshold'])} THEN {_literal(below)} ELSE {_literal(otherwise)} END)"
        if "multiply" in value:
            factors = _array(value["multiply"])
            if len(factors) != 2 or not all(isinstance(term, str) for term in factors):
                _invalid("金额只支持两个明确数字字段的乘积。")
            return "(" + "*".join(self.expr(term, tables, aliases, numeric=True, entity=entity) for term in factors) + ")"
        _invalid("该指标的计算方式不在当前支持范围。")

    def predicate(self, node, tables, aliases=None, depth=0):
        aliases = aliases or {}
        if depth > 6:
            _invalid("嵌套条件过深，无法核实范围。")
        _fields(node, {"op", "left", "right", "children", "table", "outer", "inner", "where"}, {"op"})
        mode = node["op"]
        if not isinstance(mode, str):
            _invalid("筛选操作不明确。")
        if mode in {"any", "all"}:
            _fields(node, {"op", "children"}, {"children"})
            children = _array(node["children"])
            if not children:
                _invalid("组合条件不能是空的。")
            return "(" + (" OR " if mode=="any" else " AND ").join(
                self.predicate(term, tables, aliases, depth+1) for term in children) + ")"
        if mode in {"exists", "not_exists"}:
            _fields(node, {"op", "table", "outer", "inner", "where"}, {"table", "outer", "inner"})
            inner = self.table(node["table"])
            # A correlated condition does not bring child rows into the measure.
            outer = self.column_sql(node["outer"], tables, aliases)
            self.exists_count += 1
            inner_alias = f"__match_{self.exists_count}"
            foreign = self.column_sql(node["inner"], {inner}, {inner:inner_alias})
            predicate = [f"{foreign} = {outer}"]
            predicate.extend(self.predicate(term, {inner}, {inner:inner_alias}, depth+1) for term in _array(node.get("where",[])))
            prefix = "NOT EXISTS" if mode == "not_exists" else "EXISTS"
            return f"{prefix} (SELECT 1 FROM {_quote(inner)} AS {_quote(inner_alias)} WHERE " + " AND ".join(predicate) + ")"
        _fields(node, {"op", "left", "right"}, {"left"})
        field = self.expr(node["left"], tables, aliases, depth=depth+1)
        if mode in {"null", "not_null", "blank"}:
            if "right" in node:
                _invalid("空值条件不应该再指定比较值。")
            if mode == "blank":
                return f"({field} IS NULL OR trim({field}) = '')"
            return f"{field} IS " + ("NOT NULL" if mode == "not_null" else "NULL")
        if "right" not in node:
            _invalid("比较条件缺少值。")
        right = node["right"]
        if not isinstance(right,dict):
            self.check_known_values(node["left"],mode,right,tables)
        if mode == "in":
            values = _array(right)
            if not values:
                _invalid("筛选集合不能为空。")
            return f"{field} IN (" + ", ".join(_literal(item) for item in values) + ")"
        operands = {"eq":"=","neq":"<>","gt":">","gte":">=","lt":"<","lte":"<="}
        if mode not in operands:
            _invalid("还不能自动核验这种条件。")
        if isinstance(right, dict):
            _fields(right, {"col"}, {"col"})
            value = self.column_sql(right["col"], tables, aliases)
        else:
            value = _literal(right)
        return f"{field} {operands[mode]} {value}"

    def check_known_values(self,left,mode,right,tables):
        values=right if mode=="in" and isinstance(right,list) else [right]
        if isinstance(left,dict) and ("month" in left or "month_of" in left):
            if not all(isinstance(value,str) and re.fullmatch(r"[12][0-9]{3}-(?:0[1-9]|1[0-2])",value)
                       for value in values):
                _invalid("月份条件必须使用实际 YYYY-MM，不能猜日期后缀。")
            if "month" in left and mode in ("eq","in"):
                table,column=self.column(left["month"],tables)
                years=self.facts.get("dates",{}).get(table,{}).get(column,{}).get("years")
                if years and any(not years[0]<=int(value[:4])<=years[-1] and value[:4] not in self.question
                                 for value in values):
                    _invalid("题目没有指定所用年份，数据源里也没有这个年份。")
        if isinstance(left,str) and mode in ("eq","neq","in"):
            table,column=self.column(left,tables)
            domain=self.facts.get("codes",{}).get(table,{}).get(column,{})
            if domain.get("complete") and any(isinstance(item,str) and item not in domain["values"]
                                              and item not in self.question for item in values):
                _invalid("筛选使用了数据源中没有的状态编码，不能当成零记录。")

    def relations(self, source, joins, aliases=None):
        def table_sql(name):
            return _quote(name)+(f" AS {_quote(aliases[name])}" if aliases and name in aliases else "")
        source = self.table(source)
        tables = {source}
        edges = []
        lines = [table_sql(source)]
        for join in _array(joins):
            _fields(join, {"table","left","right","kind"}, {"table","left","right","kind"})
            next_table = self.table(join["table"])
            if next_table in tables:
                _invalid("同一张表在关系链中出现多次，当前不能证明关联粒度。")
            left, right = _array(join["left"]), _array(join["right"])
            lcols = [self.column(ref, tables) for ref in left]
            rcols = [self.column(ref, {next_table}) for ref in right]
            if (not lcols or len(lcols) != len(rcols) or len(set(lcols)) != len(lcols)
                    or len(set(rcols)) != len(rcols) or len({tbl for tbl, _ in lcols}) != 1):
                _invalid("连接需要明确成对的键，且关联应从同一个实体出发。")
            join_type = join["kind"]
            if join_type not in ("inner","left"):
                _invalid("当前只支持明确的匹配或保留左侧实体。")
            linked = lcols[0][0]
            left_cols, right_cols = [col for _, col in lcols], [col for _, col in rcols]
            left_unique,right_unique=self.is_unique(linked,left_cols),self.is_unique(next_table,right_cols)
            if not (left_unique or right_unique):
                _invalid("关联两侧都不是唯一键，当前无法证明关联粒度。")
            edges.append((linked,next_table,left_unique,right_unique))
            lines.append(("JOIN" if join_type=="inner" else "LEFT JOIN") + " " + table_sql(next_table) + " ON " + " AND ".join(
                self.column_sql(lref,tables,aliases or {}) + "=" + self.column_sql(rref,{next_table},aliases or {})
                for lref,rref in zip(left,right)))
            tables.add(next_table)
        return " ".join(lines), tables, edges

    def is_unique(self, table, cols):
        names=set(cols)
        return any(set(unique) <= names for unique in self.schema[table]["unique"])

    def dimension_tables(self, group, tables):
        ref=group["by"]
        if isinstance(ref,dict):
            if "month" in ref: ref=ref["month"]
            elif "bucket" in ref: ref=ref["bucket"]["by"]
            else: _invalid("当前只能按实际列、月份或明确分桶分组。")
        return self.column(ref,tables)[0]

    @staticmethod
    def relation_reach(entity, edges):
        reachable={entity}
        for _ in range(len(edges)):
            for left,right,l_unique,r_unique in edges:
                if left in reachable and r_unique: reachable.add(right)
                if right in reachable and l_unique: reachable.add(left)
        return reachable

    def condition(self,nodes,tables,aliases=None,depth=0):
        values=[self.predicate(node,tables,aliases,depth) for node in _array(nodes)]
        return " WHERE " + " AND ".join(values) if values else ""

    def related(self,node,outer_tables,outer_aliases,depth):
        """A bounded count/min/sum at the related entity grain, tied to an outer key."""
        if depth > 6:
            _invalid("关联统计嵌套过深，无法核实范围。")
        _fields(node,{"source","outer","inner","op","value","joins","where"},{"source","outer","inner","op"})
        subject=self.table(node["source"])
        mode=node["op"]
        if mode not in ("count","count_distinct","min","max","sum","avg"):
            _invalid("关联统计方式不受支持。")
        joins=_array(node.get("joins",[]))
        scope_tables=[subject]+[self.table(_fields(j,{"table","left","right","kind"},{"table"})["table"]) for j in joins]
        self.exists_count+=1
        aliases={table:f"__nested{self.exists_count}_{i}" for i,table in enumerate(scope_tables)}
        from_sql,tables,edges=self.relations(subject,joins,aliases)
        foreign=self.column_sql(node["inner"],{subject},aliases)
        anchor=self.column_sql(node["outer"],outer_tables,outer_aliases)
        filters=[f"{foreign}={anchor}"]
        filters.extend(self.predicate(p,tables,aliases,depth+1) for p in _array(node.get("where",[])))
        field=node.get("value")
        if mode=="count_distinct":
            value=self.expr(field,tables,aliases,depth=depth+1)
            return f"(SELECT COUNT(DISTINCT {value}) FROM {from_sql} WHERE "+" AND ".join(filters)+")"
        key=self.schema[subject]["key"]
        if not key and joins:
            _invalid("关联统计的主体缺少可验证记录粒度。")
        qualified=[self.column_sql(subject+"."+item,tables,aliases) for item in key]
        filters.extend(col+" IS NOT NULL" for col in qualified)
        if mode=="count":
            if field is not None:
                _invalid("记录数和字段数量不能混用。")
            value,aggr="1","COUNT(*)"
        else:
            value=self.expr(field,tables,aliases,numeric=mode in ("sum","avg"),
                            entity=self.relation_reach(subject,edges),depth=depth+1)
            aggr=f"{mode.upper()}(__value)"
        columns=[*[f"{col} AS __k{i}" for i,col in enumerate(qualified)],value+" AS __value"]
        inner="SELECT "+("DISTINCT " if qualified else "")+", ".join(columns)+" FROM "+from_sql+" WHERE "+" AND ".join(filters)
        return f"(SELECT {aggr} FROM ({inner}))"

    def metric(self, source, base_joins, base_filters, groups, metric, n):
        _fields(metric, {"as","op","entity","value","joins","where","zero","source"}, {"as","op","entity"})
        if "source" in metric:
            if groups or base_filters or base_joins:
                _invalid("另一个独立来源只可用于无公共过滤、无分组的标量指标组合。")
            source=self.table(metric["source"])
        name, aggregate, entity = _name(metric["as"]), metric["op"], self.table(metric["entity"])
        if not isinstance(aggregate,str) or aggregate not in {"count","count_distinct","sum","avg","min","max"}:
            _invalid("当前不支持这种汇总指标。")
        zero = metric.get("zero",False)
        if type(zero) is not bool:
            _invalid("空组是否按零统计必须明确。")
        from_sql, tables, edges = self.relations(source,[*base_joins,*_array(metric.get("joins",[]))])
        if entity not in tables:
            _invalid("计数实体没有纳入这项指标的查询范围。")
        field = metric.get("value")
        filters = self.condition([*base_filters,*_array(metric.get("where",[]))],tables)
        group_exprs=[self.expr(group["by"],tables) for group in groups]
        aliases=[f"__g{i}" for i in range(len(groups))]
        dims=[f"{expr} AS {alias}" for expr,alias in zip(group_exprs,aliases)]
        if aggregate=="count_distinct":
            if not field:
                _invalid("独立数量必须给出要去重的实际列。")
            expr=self.expr(field,tables,entity={entity})
            selection=[*dims,f"{expr} AS __value"]
            aggregate_sql="COUNT(__value)"
        else:
            reachable=self.relation_reach(entity,edges)
            if not {self.dimension_tables(g,tables) for g in groups}.issubset(reachable):
                _invalid("分组并非该指标实体的确定粒度；请明确去重对象或拆分指标。")
            key=self.schema[entity]["key"]
            if not key and len(tables)!=1:
                _invalid("缺少可确定实体粒度的主键，不能把重复行当成正确统计。")
            if key:
                key_sql=[self.column_sql(entity+"."+col,tables,{}) for col in key]
                filters += (" AND " if filters else " WHERE ")+" AND ".join(k+" IS NOT NULL" for k in key_sql)
            else:
                key_sql=[]
            # Carry the actual record key before the measure is aggregated. A
            # one-to-many relationship cannot multiply that entity's contribution.
            selection=[*dims,*[f"{key_expr} AS __k{i}" for i,key_expr in enumerate(key_sql)]]
            if aggregate=="count":
                if field is not None:
                    _invalid("记录数与字段非空数不是同一指标；请显式加非空条件。")
                selection.append("1 AS __value")
                aggregate_sql="COUNT(*)"
            else:
                expr=self.expr(field,tables,numeric=aggregate in {"sum","avg"},entity=reachable)
                selection.append(f"{expr} AS __value")
                aggregate_sql=f"{aggregate.upper()}(__value)"
        distinct="DISTINCT " if aggregate=="count_distinct" or self.schema[entity]["key"] else ""
        source_sql=f"SELECT {distinct}"+", ".join(selection)+f" FROM {from_sql}"+filters
        dim_text=", ".join(aliases)
        return name, f"__m{n} AS (SELECT " + (dim_text+", " if aliases else "") + aggregate_sql + (
            " AS __value FROM ("+source_sql+")"+(" GROUP BY "+dim_text if aliases else "")+")"
        ), bool(zero or aggregate in {"count","count_distinct"})

    def part(self,spec):
        _fields(spec,{"label","source","joins","where","groups","metrics","derived"},{"label","source","groups","metrics"})
        label,source=_name(spec["label"]),self.table(spec["source"])
        joins,filters,groups,metrics,derived=map(_array,(spec.get("joins",[]),spec.get("where",[]),
            spec["groups"],spec["metrics"],spec.get("derived",[])))
        if not metrics or len(groups)+len(metrics)+len(derived)>MAX_PREVIEW_COLUMNS:
            _invalid("结果需要明确的指标，并在当前列容量以内。")
        base_sql,tables,_=self.relations(source,joins)
        dims=[]
        for i,group in enumerate(groups):
            _fields(group,{"as","by"},{"as","by"})
            dims.append((_name(group["as"]),f"__g{i}",self.expr(group["by"],tables)))
        namespaces={name.casefold() for name,_,_ in dims}
        if len(namespaces)!=len(dims):
            _invalid("同张结果表的分组列名不能重复。")
        # In grouped answers the cohort defines which rows must exist. Measure
        # scopes can supply zeroes and cannot drop or add groups to this universe.
        clause=[("__groups AS (SELECT DISTINCT "+", ".join(f"{expr} AS {key}" for _,key,expr in dims)
                 +f" FROM {base_sql}"+self.condition(filters,tables)+")")] if dims else ["__groups AS (SELECT 1 AS __one)"]
        display=[f"__groups.{alias} AS {_quote(name)}" for name,alias,_ in dims]
        selectors={}
        joined=[]
        for i,metric in enumerate(metrics):
            name,sql,zero=self.metric(source,joins,filters,groups,metric,i)
            if name.casefold() in namespaces:
                _invalid("同张结果表的指标列名不能重复。")
            namespaces.add(name.casefold())
            clause.append(sql)
            value=f"__m{i}.__value"
            selectors[name] = f"coalesce({value},0)" if zero else value
            display.append(f"{selectors[name]} AS {_quote(name)}")
            joined.append(f" LEFT JOIN __m{i} ON "+(" AND ".join(
                f"__groups.{alias} IS __m{i}.{alias}" for _,alias,_ in dims) if dims else "1=1"))
        for item in derived:
            _fields(item,{"as","op","left","right"},{"as","op","left","right"})
            name=_name(item["as"])
            if name.casefold() in namespaces or item["op"] not in ("subtract","add") or any(
                not isinstance(item[key], str) or item[key] not in selectors for key in ("left","right")
            ):
                _invalid("派生指标必须只引用当前已明确定义的两项数字。")
            namespaces.add(name.casefold())
            operator="-" if item["op"]=="subtract" else "+"
            display.append(f"({selectors[item['left']]} {operator} {selectors[item['right']]}) AS {_quote(name)}")
        sql="WITH "+", ".join(clause)+" SELECT "+", ".join(display)+" FROM __groups"+"".join(joined)
        if len(sql)>MAX_SQL_CHARS:
            _invalid("该查询层级超出当前只读执行预算。")
        return {"id":uuid4().hex,"label":label,"sql":sql}


def compile_reference_intent(plan: dict, schema: dict, *, facts=None, question="") -> list[dict]:
    _fields(plan,{"parts"},{"parts"})
    sections = _array(plan["parts"])
    if not sections:
        _invalid("没有足以确认的分析指标。")
    check_reference_draft_budget(sections)
    compiler = Compiler(schema,facts,question)
    result = [compiler.part(spec) for spec in sections]
    if len({row["label"].casefold() for row in result}) != len(result):
        _invalid("结果名称无法区分。")
    check_reference_draft_budget(result)
    return result



INTENT_PROMPT = """
你只提取题意，不写 SQL，也不输出结果数据。给定原问题、回答格式、已知表结构和可信数据事实，输出一个 JSON 对象。
如果范围、状态解释、分组或有效口径无法确定，或本结构无法表达这道题，输出 {"unsupported":"用一句普通话说明缺什么"}。不要把部分题意当成全题，不要猜不存在的列、主键、日期和状态。
能完整表达时，输出 {"intent":{"parts":[结果定义]}}。每个不同粒度的结果是一项，一道题可有多项。定义支持：
- 结果定义 {"label":"简短名称","source":"起始表","joins":[],"where":[],"groups":[],"metrics":[],"derived":[]}。
- joins 的每项 {"table":"需关联的表","left":["已加入表.字段"],"right":["新表.字段"],"kind":"inner 或 left"}。只用真实键，数组支持组合键，按路径顺序加入表。
- where 的每项放整张表都适用的过滤条件。单项指标条件放在 metrics[i].where，不能影响别的指标。要只包含存在某记录的实体，就在共享 where 放 exists；仅统计该记录的金额不应让别的指标丢行。
- groups 每项 {"as":"输出列名","by":"表.字段"}，月份用 {"as":"月份","by":{"month":"表.日期"}}。分桶可用 {"as":"价格组","by":{"bucket":{"by":"表.标价","threshold":50,"below":"低价","otherwise":"其他"}}}。按几项基准分组就明确给几个，不用总计代替分组。
- 指标 {"as":"输出列名","op":"count/count_distinct/sum/avg/min/max 之一","entity":"确切的计数或金额粒度表","value":null,"joins":[],"where":[],"zero":false}。
- count 是该实体的实际记录数，value 必须留空。count_distinct 必须有去重字段。sum/avg/min/max 必须给明确字段，金额乘积可写 {"multiply":["表.单价","表.数量"]}。若字段来自另一张表，其值必须由当前计数实体唯一决定。不要用 COUNT 代替数量字段求和。joins 仅添加当前指标额外需要的关联；zero 仅在空组应按零时 true。
- 普通条件 {"op":"eq/neq/gt/gte/lt/lte/in/null/not_null/blank","left":"表.字段","right":"常量或 {col: 字段}"}；in 的 right 是常量数组，null/not_null/blank 不带 right。月份可放在 left {"month":"表.日期"}，right 是完整 YYYY-MM。组合条件 {"op":"any 或 all","children":[条件]}。
- 相关存在性 {"op":"exists 或 not_exists","table":"子表","outer":"外表.关联键","inner":"子表.关联键","where":[子表条件]}；不把子表的多行带入外层求和。
- 要按外表实体筛选子表聚合（例如某客户至少几笔、某明细退货合计大于原数量），条件 left 可以是 {"related":{"source":"子表","outer":"外表.关联键","inner":"子表.关联键","op":"count/count_distinct/min/max/sum/avg","value":"求值字段，count 则 null","joins":[],"where":[]}}。先在每个外部实体内部聚合，再用于外层条件。用 {"month_of":{"related":上述 related 内对象}} 把子表最早日期转换到月份。跨月集合用带不同月份条件的 exists/not_exists 组合，不把同时发生错成任一发生。
- 多个完全独立的无分组标量要落在同一行时，可在指标指定自己的 source；不允许同时宣称共享分组、全局条件或共享关联。
- derived 支持基于当前已定义指标的加减 {"as":"返回名","op":"subtract 或 add","left":"指标名","right":"指标名"}。
明确独立指标实体、共有/独立条件、分组及匹配与缺失含义；不要从用词或样本臆造数据字典。新的模型输出不允许包含 SQL 或任意表达式。
""".strip()


async def prepare_compiled_reference(model, settings, question, answer_format, schema, facts, verify):
    proposed=await model("intent", {"question":question,"answer_format":answer_format,
                                   "schema":schema,"facts":facts}, settings)
    _fields(proposed,{"intent","unsupported"})
    if proposed.get("unsupported"):
        if proposed.get("intent"):
            _invalid("输出同时表示全部可编译和不可编译。")
        reason=_name(proposed["unsupported"])
        return {"engine":"structured-intent","checks":[],"unassigned":[],
                "coverage_unverified":True,"generation_incomplete":True,
                "preview":{"preview_id":None,"ready":False,"checks":[],"reason":reason}}
    compiled=compile_reference_intent(proposed.get("intent"),schema,facts=facts,question=question)
    preview=await verify(compiled,True)
    status=preview.get("checks") or []
    return {"engine":"structured-intent",
            "checks":[{**item,"status":"candidate" if part["status"]=="success" else part["status"]}
                      for item,part in zip(compiled,status)],
            "unassigned":[],"coverage_unverified":not preview["ready"],
            "generation_incomplete":not preview["ready"],"preview":preview}
