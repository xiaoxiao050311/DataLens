"""Short, deterministic business plans for explicit multi-part data analysis.

Progress describes public work products, not the model's private reasoning.
No SQL shape, number of calls, or model claim proves a business hypothesis.
"""
from __future__ import annotations

from copy import deepcopy
import re


_REASON = re.compile(r"为什么|为何|归因|原因|影响因素|驱动因素|找出.*因素|\b(?:why|causes?|drivers?|reasons?)\b", re.I)
_CHANGE = re.compile(
    r"下降|下滑|下跌|跌幅|减少|增加|增长|上涨|提升|降低|波动|异常|变化|差异|变动|涨跌|"
    r"\b(?:declin(?:e|ed|ing)|decrease[ds]?|increase[ds]?|drop(?:ped)?|fall|fell|rise|rose|"
    r"grow|grew|growth|changes?|differences?|spikes?|fluctuations?|anomalies)\b", re.I,
)
_MEASURE = re.compile(
    r"金额|数量|总数|指标|销量|销售|营收|收入|利润|订单|库存|用户|客户|成本|客单价|流量|访问|"
    r"数据|平均|总量|同比|环比|[\u3400-\u9fff](?:率|额|量|价)|"
    r"\b(?:sales|revenue|profit|orders?|volume|rates?|costs?|customers?|users?|metrics?|traffic|gmv)\b", re.I,
)
_COMPARE = re.compile(r"对比|比较|同比|环比|趋势|差异|\b(?:compare|comparison|trends?|versus)\b", re.I)
_FOLLOW_ON = re.compile(
    r"(?:并|然后|再|接着|同时|最后|[，；,;])\s*(?:分别)?(?:找出|定位|分析|拆解|解释|判断|筛选|列出|总结|给出|识别)"
    r"|\b(?:and|then)\s+(?:find|identify|summarize|explain|break down|rank)\b", re.I,
)
_NON_ANALYSIS = re.compile(r"^(?:什么是|如何理解|怎么理解|怎么计算|解释一下什么是|what is (?:a|the definition of)\b)", re.I)


class AnalysisPlan:
    """One object per interactive turn. Every event owns an immutable-in-practice snapshot."""

    @classmethod
    def start(cls, question, emit):
        text = question.strip()
        if not _MEASURE.search(text) or _NON_ANALYSIS.search(text):
            return None
        if _REASON.search(text) and _CHANGE.search(text):
            return cls(emit, "查看可用于分析变化的字段", "整理变化线索与局限",
                       "Check whether the reported change exists. Distinguish evidence from possible causes.")
        if _COMPARE.search(text) and _FOLLOW_ON.search(text):
            return cls(emit, "查看可用于对比的字段", "整理对比结果与局限",
                       "Check the comparability of the requested groups, then explain the supported findings.")
        return None

    def __init__(self, emit, first, last, guidance):
        self.emit = emit
        self.guidance = guidance
        self.status = "running"
        self.steps = [
            {"id": "scope", "title": first, "status": "running", "query_indices": []},
            {"id": "evidence", "title": "收集查询结果", "status": "pending", "query_indices": []},
            {"id": "summary", "title": last, "status": "pending", "query_indices": []},
        ]
        self._publish()

    def _publish(self):
        self.emit({"type": "analysis_plan", "plan": {"status": self.status, "steps": deepcopy(self.steps)}})

    def schema_ready(self):
        if self.steps[0]["status"] == "running":
            self.steps[0]["status"] = "completed"
            self.steps[1]["status"] = "running"
            self._publish()

    def record_evidence(self, index):
        # A validated result proves data collection only, never a diagnosis.
        self.steps[1]["query_indices"].append(index)
        self.steps[1]["status"] = "completed"
        self.steps[2]["status"] = "running"
        self._publish()

    def finish(self, response_complete):
        if self.status != "running":
            return
        self.status = "completed" if response_complete and self.steps[1]["query_indices"] else "paused"
        for step in self.steps:
            if step["status"] == "running":
                step["status"] = self.status
        self._publish()
