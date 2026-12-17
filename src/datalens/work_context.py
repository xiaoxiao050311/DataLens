"""Source-local, user-evidenced working state and bounded historical recall."""

from copy import deepcopy
import json
import re
from uuid import uuid4

from .compaction import ContextBudgetExceeded
from .context import _historical_sample, _QUERY_MENTION, _QUERY_REF, basic_chat, prompt_terms

RECENT_CANDIDATES = 32
RECALL_CANDIDATES = 256
RECALL_BUDGET = 3_200
TASK_BUDGET = 2_400
TASK_MARKER = "[Current analysis task]"
RECALL_MARKER = "[Earlier conversation evidence]"
_SWITCH = re.compile(r"^(?:先不看|先不管|换个话题|换成分析|另一个(?:分析|问题)|重新分析|新(?:的)?分析|new (?:topic|analysis)|different question)", re.I)
_RECALL = re.compile(r"最开始|最早|最初|第一轮|首轮|还记得|回顾|回忆|\b(?:at the beginning|first turn|earlier in (?:this|our) conversation|do you remember)\b", re.I)
_FIRST = re.compile(r"最开始|最早|最初|第一轮|首轮|\b(?:at the beginning|first turn)\b", re.I)
_TEMP = re.compile(r"这次|这回|本轮|仅此一次|\b(?:this time|this turn|just for (?:now|this request))\b", re.I)
_RULE = re.compile(
    r"^(?:以后|后续|接下来|今后|从现在起)[^。？！]{0,40}(?:都|统一|继续|一律|按|用|排除|只算|记住|沿用)"
    r"|(?:[，,；;。]\s*)(?:以后|后续|今后)\s*(?:都|按|用|统一|沿用|一律)"
    r"|^(?:from now on|for the rest of this analysis|going forward)\b", re.I,
)
# Only an omitted subject may implicitly update the current topic. A named new
# subject ("以后库存都排除次品") has to match it independently.
_IMPLICIT_RULE = re.compile(
    r"^(?:以后|后续|接下来|今后|从现在起)[，, ]*(?:都|统一|继续|一律)?"
    r"(?:按|用|改用|改成|排除|包含|包括|不含|不排除|不剔除|剔除|含|纳入|只算|沿用|扣除|不扣除)"
    r"|^(?:from now on|going forward|for the rest of this analysis)[, ]+(?:include|exclude|use)\b", re.I,
)
_PERIOD = r"(?:去年|今年|前年|上个月|这个月|上月|本月|上季度|本季度|上半年|下半年|(?<!\d)(?:19|20|21)\d{2}\s*年)"
_GROUP = r"(?:再?按(?:月(?:份)?|日|季度|周|年|地区|城市|门店|品类))"
_REGION = r"(?:华[南北东西中]|东北|西[南北])(?:地区)?"
_TOPIC_NOISE = re.compile(
    rf"{_PERIOD}|{_GROUP}|{_REGION}|帮我|请|查看|看看|复盘|分析|做个|做一下|是多少|怎么样|如何|"
    r"\b(?:this|last|next) (?:year|month|quarter)\b"
    r"|\b(?:analy[sz]e|show|compare|help|calculate|report|please)\b", re.I,
)
_TEMP_PREFIX = re.compile(r"^(?:这次|这回|本轮|仅此一次|this time|this turn)[，, \s]*", re.I)
_CHOICE = re.compile(
    r"^(?:第[一二三四1234]个|选[一二三四1234ab]|(?:就?选)?[前后]者|(?:the )?(?:first|second|third)(?: one)?|"
    r"(?:the )?(?:former|latter)|是|是的|对|yes|no)[。.!！?？\s]*$", re.I,
)
_BARE_FOLLOWUP = re.compile(
    rf"^(?:(?:那(?:么)?)?(?:改成|换成)?(?:{_PERIOD}|{_GROUP}(?:拆开|拆分|分组|汇总|分|看|统计|对比)?|"
    rf"(?:(?:再)?看看|只看|继续按之前的方式分析)?{_REGION})(?:呢|的呢|吗|怎么样|如何)?"
    r"|哪个(?:月|季度|地区|城市|门店|品类)(?:最高|最低|最好|最差)?"
    r"|(?:what|how) about (?:(?:this|last|next) (?:year|month|quarter)|(?:19|20|21)\d{2})"
    r"|by (?:month|year|day|region))[。.!！?？\s]*$", re.I,
)
# Match *all* remaining words, not just a handful of recognised fragments.
# New nouns ("2025年华东库存呢") must never be erased by a catch-all.
_DIMENSION_PART = re.compile(
    rf"(?:只看|再看|改成|换成|看)?\s*(?:{_PERIOD}|{_REGION}|{_GROUP})(?:拆开|拆分|分组|汇总|对比|统计|分)?"
)
_DIMENSION_END = re.compile(r"(?:看看|看一下|看)?(?:呢|吗|怎么样|如何)?[。.!！?？\s]*$")
_FACETS = {
    "period": re.compile(rf"{_PERIOD}|\b(?:(?:last|this|next) (?:year|month|quarter)|(?:19|20|21)\d{{2}})\b", re.I),
    "grouping": re.compile(rf"{_GROUP}|\bby (?:month|year|day|region)\b", re.I),
    "region": re.compile(_REGION),
}
_CLAUSES = re.compile(r"[,，;；。]|(?:并且|并|且)(?=排除|包含|剔除|纳入|不含|不剔除|不排除)")
_FILTER = re.compile(
    r"(?:不再排除|不包含|不包括|不含|不排除|不剔除|排除|包含|包括|剔除|含|纳入|不扣除|扣除|"
    r"\b(?:include|exclude)\s+)\s*([\w ]{1,32})[。！？?!.\s]*$", re.I,
)
_RECENT_RESULT = re.compile(
    r"^(?:刚才的?(?:结果|数字)|上一轮的?(?:结果|查询)|再说一遍(?:刚才的)?(?:结果|总额)|"
    r"(?:what was |repeat )?(?:that |the )?(?:last |earlier )?(?:result|total|number)(?: again)?)[。.!?？\s]*$", re.I,
)
_RECENT_POINTER = re.compile(r"^(?:刚才|刚刚|上一轮|上轮)(?:的|那个|那条)?(?:查询\s*#?\s*\d{1,2})?(?:结果|数字|合计|总额)(?:是什么|是多少|呢)?[。！？?!\s]*$")
_RECALL_NO_VALUES = re.compile(r"口径|定义|计算方式|怎么算|筛选条件|\b(?:definition|method|formula)\b", re.I)
_RECALL_VALUES = re.compile(r"结果|数值|是多少|合计|总额|returned|result|\b(?:SQL|total|how much)\b", re.I)
_TEMP_ACTION = re.compile(r"(?:包含|包括|排除|不含|纳入|只算)\s*(.{1,14}?)[。！!？?]*$")
_EXPLICIT_QUERY = _QUERY_MENTION
# Explicit references can change the requested measure (e.g. revenue to order
# count) without starting a new topic. Every other clause must be a bounded
# dimension or follow-up, so an explicit new subject still cannot inherit.
_ORIGINAL_BASIS = re.compile(r"(?:还是|继续|重新|仍然|恢复)?\s*(?:按|用|沿用|回到|恢复)?\s*(?:原来(?:的)?|原先(?:的)?|原|之前(?:的)?)口径(?:来算|计算|呢)?")
_ANCHORED_DETAIL = re.compile(
    r"(?:(?:还是|仍然|再|继续)?(?:只看|看|查))?\s*"
    rf"(?:(?:{_REGION}\s*(?:{_PERIOD}\s*)?|{_PERIOD}\s*(?:{_REGION}\s*)?))?"
    r"(?:还是(?:下降|上升|增长|减少)(?:吗|么)?|(?:一共|还有|有|是)?(?:几|多少)(?:笔订单|个订单|笔|单)(?:呢|吗)?|呢)?"
)
_TEMP_CHANGE = re.compile(
    r"(?:临时\s*)?(?:把[^，,；;。！？?!]{1,24}?(?:也算进去|算进去|也算上|算上|也计入|计入)"
    r"|(?:包含|包括|排除|不含|纳入|只算)[^，,；;。！？?!]{1,18})"
)



def empty_plan():
    return {"send": None, "next": None, "recalls": [], "recall_requested": False,
            "continued": False, "temporary": False}


def needs_recall(question):
    return bool(_RECALL.search(question))


def recent_pointer(question):
    return bool(_RECENT_POINTER.fullmatch(question.strip()))


def starts_new_task(text):
    return bool(_SWITCH.match(_TEMP_PREFIX.sub("", text.strip())))


def followup_without_subject(text):
    """A bounded composition of dimensions, not a new analysis with a named subject."""
    bare = _TEMP_PREFIX.sub("", text.strip())
    if _BARE_FOLLOWUP.fullmatch(bare) or _RECENT_RESULT.fullmatch(bare):
        return True
    if _TEMP.search(text) and (_FILTER.fullmatch(bare) or _TEMP_ACTION.fullmatch(bare)):
        return True
    remaining = re.sub(r"^那么?[，,\s]*", "", bare)
    for _ in range(len(_FACETS)):
        part = _DIMENSION_PART.match(remaining)
        if not part:
            return False
        remaining = remaining[part.end():].lstrip("，, ").removeprefix("的").lstrip()
        if _DIMENSION_END.fullmatch(remaining):
            return True
    return False


def _anchored_clauses(text):
    return [part.strip().rstrip("？?！!。").strip() for part in _CLAUSES.split(text)
            if part.strip()]


def _restores_original_basis(text):
    found = False
    for part in _anchored_clauses(text):
        if anchor := _ORIGINAL_BASIS.match(part):
            found = True
            if not (part := part[anchor.end():].strip()):
                continue
        if not part or not (_ANCHORED_DETAIL.fullmatch(part) or followup_without_subject(part)):
            return False
    return found


def _temporary_compound_followup(text):
    bare = _TEMP_PREFIX.sub("", text)
    parts = _anchored_clauses(bare)
    return (bare != text and len(parts) == 2 and bool(_TEMP_CHANGE.fullmatch(parts[0]))
            and bool(parts[1] and _ANCHORED_DETAIL.fullmatch(parts[1])))


def _same_topic(question, goal):
    """A single shared Chinese bigram is weak evidence for two longer subjects."""
    left, right = (_TOPIC_NOISE.sub(" ", s).casefold() for s in (question, goal))
    shared = prompt_terms(left) & prompt_terms(right)
    if not shared:
        return False
    if any(s.isascii() for s in shared):
        return True
    for part in re.findall(r"[\u3400-\u9fff]{2,}", right):
        if len(part) == 2 and part in shared:
            return True
        if any(part[i:i+3] in left for i in range(len(part)-2)):
            return True
    return False


def _slot(clause):
    """Conservative identity, not a semantic guess: change one filter at a time."""
    match = _FILTER.search(clause)
    if match:
        return "filter:" + match[1].strip().casefold()
    if "按" in clause and not _FACETS["grouping"].search(clause):
        if re.search(r"日期|时间|时点", clause):
            return "date_basis"
        if re.search(r"金额|实收|应收|总额|单价|实付|应付", clause):
            return "value_basis"
    return None


def _retire_replaced(state, question, *, through=None):
    """Keep the original row immutable, but do not replay replaced clauses."""
    current = {key for part in _CLAUSES.split(question) if (key := _slot(part))}
    if not current:
        return
    removed = set()
    # The first request may itself name the topic and a rule. Keep its original
    # subject fragment; replaying the complete goal would reintroduce that rule.
    goal = state["goal"]
    fragments = []
    for part in _CLAUSES.split(goal["text"]):
        if (through is None or goal["turn_id"] <= through) and _slot(part) in current:
            removed.add(goal["turn_id"])
            action = _FILTER.search(part)
            prefix = part[:action.start() if action else part.index("按")]
            part = re.sub(r"^(?:以后|后续|接下来|今后|从现在起)|(?:都|一律|统一)$", "", prefix)
        if part.strip():
            fragments.append(part)
    if removed:
        goal["text"] = "，".join(fragments)
    for key in ("decisions", "directives"):
        remaining = []
        for old in state[key]:
            if through is not None and old["turn_id"] > through:
                remaining.append(old)
                continue
            parts = _CLAUSES.split(old["text"])
            keep = [part for part in parts if _slot(part) not in current]
            if len(keep) == len(parts):
                remaining.append(old)
            else:
                removed.add(old["turn_id"])
                if text := "，".join(part for part in keep if part.strip()):
                    remaining.append({**old, "text": text})
        state[key] = remaining
    if removed:
        changes = state.get("superseded", []) + [
            {"turn_id": old_id, "replaced_by": None} for old_id in sorted(removed)
        ]
        state["superseded"] = changes[-RECENT_CANDIDATES:]


def reconcile_scope_rules(scope, plan):
    """Project only applicable clauses, leaving both the saved UI scope and original turns unchanged."""
    through = scope.get("confirmed_through") or scope.get("source_turn_id") or 0
    if plan.get("send"):
        # Hide pre-confirmation clauses from both the task and the ordinary history.
        _retire_replaced(plan["send"], "；".join(scope["rules"]), through=through)
    task = plan.get("next") or {}
    newer = {slot for key in ("decisions", "directives") for item in task.get(key, [])
             if item["turn_id"] is None or item["turn_id"] > through
             for part in _CLAUSES.split(item["text"]) if (slot := _slot(part))}
    if not newer:
        return scope
    rules = []
    for rule in scope["rules"]:
        parts = _CLAUSES.split(rule)
        kept = [part for part in parts if _slot(part) not in newer]
        text = rule if len(parts) == len(kept) else "，".join(kept)
        if text.strip():
            rules.append(text)
    return {**scope, "rules": rules} if rules else None


def filter_superseded(turns, plan):
    """Ordinary recent context / compaction only. As-of recall reads original rows."""
    hidden = {entry["turn_id"] for entry in (plan.get("send") or {}).get("superseded", [])}
    return [turn for turn in turns if turn["id"] not in hidden]


def select_working(question, recent, prior_state):
    if needs_recall(question) or recent_pointer(question):
        return {**empty_plan(), "recall_requested": True}
    if basic_chat(question):
        return empty_plan()
    prior = prior_state
    text = question.strip()
    forced_new = starts_new_task(text)
    temp = bool(_TEMP.search(question))
    original_basis = not temp and _restores_original_basis(text)
    pending = prior.get("pending") if prior else None
    answer_to_pending = bool(pending and not original_basis and len(text) <= 120 and
                             (_CHOICE.fullmatch(text) or _FILTER.fullmatch(text)
                              or re.match(r"^(?:就)?(?:按(?!月|季度|周|年|地区|城市)|用|以(?!后)|算)", text)
                              or prompt_terms(text) & prompt_terms(pending["question"])))
    implicit_rule = bool(_IMPLICIT_RULE.match(text))
    durable = implicit_rule or bool(_RULE.search(text))
    continuing = bool(prior and not forced_new and (
        answer_to_pending or followup_without_subject(text) or original_basis
        or (temp and _temporary_compound_followup(text))
        or _same_topic(text, prior["goal"]["text"]) or implicit_rule
    ))
    if temp and not continuing:
        return {**empty_plan(), "temporary": True}
    state = deepcopy(prior) if continuing else {
        "id": str(uuid4()), "goal": {"text": question, "turn_id": None},
        "decisions": [], "directives": [], "facets": {}, "pending": None,
    }
    # Hide obsolete clauses before this request is sent; bind the replacement only
    # on successful append. The current user message itself is never rewritten.
    if continuing and not temp and (answer_to_pending or durable):
        _retire_replaced(state, question)
    carry = deepcopy(state) if continuing else None
    if not temp:
        if continuing and answer_to_pending:
            state["decisions"].append({
                "text": question, "turn_id": None,
                "clarified_question": pending["question"], "question_turn_id": pending["turn_id"],
            })
        if durable:
            state["directives"].append({"text": question, "turn_id": None})
        for key, pattern in _FACETS.items():
            if match := pattern.search(question):
                state["facets"][key] = {"text": match[0], "turn_id": None}
        state["pending"] = None
        if durable or answer_to_pending:
            working_message(state)  # Reject before a too-large rule can be committed.
    return {"send": carry, "next": state, "recalls": [], "recall_requested": False,
            "continued": continuing, "temporary": temp}


def state_reference_ids(state):
    if not state:
        return set()
    refs = [state["goal"], *state["decisions"], *state["directives"], *state["facets"].values()]
    if state["pending"]:
        refs.append(state["pending"])
    return {item[key] for item in refs for key in ("turn_id", "question_turn_id") if item.get(key) is not None}


def prune_state(state, existing_ids):
    state = deepcopy(state)
    if not state or state["goal"]["turn_id"] not in existing_ids:
        return None
    def exists(item):
        return all(item[key] in existing_ids for key in ("turn_id", "question_turn_id") if key in item)
    for key in ("decisions", "directives"):
        state[key] = [item for item in state[key] if exists(item)]
    state["facets"] = {k: v for k, v in state["facets"].items() if exists(v)}
    if state["pending"] and not exists(state["pending"]):
        state["pending"] = None
    return state


def bind_state_to_turn(state, turn_id):
    """Called only inside the transaction that saves this completed turn."""
    state = deepcopy(state)
    items = [state["goal"], *state["decisions"], *state["directives"], *state["facets"].values()]
    if state["pending"]:
        items.append(state["pending"])
    for item in items:
        if item["turn_id"] is None:
            item["turn_id"] = turn_id
    for change in state.get("superseded", []):
        if change["replaced_by"] is None:
            change["replaced_by"] = turn_id
    return state


def working_message(state):
    """Project a bounded task without displacing the actual current message."""
    info = deepcopy(state)
    info.pop("superseded", None)
    info.pop("scope_task_key", None)
    result = json.dumps(info, ensure_ascii=False, separators=(",", ":"))
    if len(result) > TASK_BUDGET:
        raise ContextBudgetExceeded("The active analysis conditions exceed the task budget.")
    return TASK_MARKER + "\n" + result


def _first_match(focus, rows):
    # Match the subject first, then order by time. Later corrections often repeat
    # more of the user's wording than the original question ("...，退款怎么算？").
    subject = re.split(r"[，,；;。!?？]|的?(?:口径|定义|计算方式|怎么算|筛选条件)", focus)[0]
    terms = prompt_terms(subject) - {"记得", "开头", "结果", "分析", "what"}
    eligible = sorted(rows, key=lambda row: row["id"])
    if not eligible:
        return []
    if terms:
        # A named location or period is a constraint, not a tie-breaker.
        constraints = [m[0].casefold() for pattern in (_FACETS["region"], _FACETS["period"])
                       if (m := pattern.search(subject))]
        scoped = [r for r in eligible if all(t in r["question"].casefold() for t in constraints)]
        matches = [row for row in scoped if _same_topic(subject, row["question"])]
        if not matches:
            matches = [row for row in scoped if terms & prompt_terms(row["question"])]
        if not matches:
            return []
        anchor = matches[0]
    else:
        anchor = eligible[0]
    picked = [anchor["id"]]
    # A clarification can be the authoritative answer to an earlier question.
    # Its recorded linkage must match, not merely its location in the chat.
    if anchor.get("task_id") and anchor.get("pending_id") == anchor["id"]:
        for row in eligible:
            if (row["id"] > anchor["id"] and row.get("task_id") == anchor["task_id"]
                    and row.get("clarification_id") == anchor["id"]
                    and row.get("clarification_turn_id") == row["id"]):
                picked.append(row["id"])
                break
    return picked


def rank_recall(question, rows):
    if not needs_recall(question):
        return []
    focus = re.sub(r"还记得|最开始|最早|最初|第一轮|首轮|回顾|回忆|讨论的|之前的|结果呢|查询\s*\d+|"
                   r"\b(?:at the beginning|first turn|earlier in our conversation|do you remember)\b", " ", question, flags=re.I)
    eligible = [dict(row) for row in rows if not basic_chat(row["question"]) and not needs_recall(row["question"])]
    if _FIRST.search(question):
        return _first_match(focus.strip(" 的，,"), eligible)
    terms = prompt_terms(focus) - {"记得", "开头", "结果", "分析", "what"}
    ranked = []
    for row in eligible:
        q_score = len(terms & prompt_terms(row["question"]))
        a_score = min(4, len(terms & prompt_terms(row["answer"][:480])))
        # Question overlap is a stronger signal than words generated in the answer.
        score = 3 * q_score + a_score
        ranked.append((score, row["id"]))
    return [item[1] for item in sorted(ranked, reverse=True) if item[0] >= 3][:3]


def needs_recall_samples(question):
    return not _RECALL_NO_VALUES.search(question) and bool(_EXPLICIT_QUERY.search(question) or _RECALL_VALUES.search(question))


def recall_evidence(question, selected_turns):
    if not selected_turns:
        return []
    mention = _EXPLICIT_QUERY.search(question)
    index = int(mention[1]) if mention else None
    picked = []
    for i, turn in enumerate(selected_turns):
        entry = {"turn_id": turn["id"], "queried_at": turn["created_at"],
                 "question": turn["question"][:400],
                 "answer": _QUERY_REF.sub(lambda m: f"(historical query {m[1]})", turn["answer"][:450])}
        if i == 0 and needs_recall_samples(question):
            sample = _historical_sample(turn, index)
            if sample:
                entry["historical_preview"] = json.loads(sample)
                entry["freshness"] = "not_verified; rerun before treating as current"
            elif mention or recent_pointer(question):
                entry["requested_query_available"] = False
        item = [*picked, entry]
        if len(json.dumps(item, ensure_ascii=False, separators=(",", ":"))) > RECALL_BUDGET:
            entry.pop("historical_preview", None)
            item = [*picked, entry]
        if len(json.dumps(item, ensure_ascii=False, separators=(",", ":"))) > RECALL_BUDGET:
            break
        picked = item
    return picked


def recall_message(entries):
    return RECALL_MARKER + "\n" + json.dumps(entries, ensure_ascii=False, separators=(",", ":"))
