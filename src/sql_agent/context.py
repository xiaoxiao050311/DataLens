"""Small, source-local prompt context selection for interactive chat only."""

import json
import re

HISTORY_BUDGET = 5_200
HISTORY_EVIDENCE_BUDGET = 1_800
MODEL_RESULT_BYTES = 8_192
MODEL_RESULTS_TOTAL_BYTES = 20_480
SEMANTIC_CHARS = 4_500

_SOCIAL = {
    "hi", "hello", "hey", "good morning", "good evening", "thanks", "thank you",
    "你好", "您好", "嗨", "哈喽", "早上好", "晚上好", "谢谢", "谢谢你", "多谢", "在吗",
}
_CAPABILITIES = {
    "what can you do", "what does datalens do", "你能做什么", "你可以做什么",
    "你有什么功能", "datalens 能做什么", "datalens有什么功能",
}
_FOLLOWUP = re.compile(
    r"刚才|刚刚|之前的(?:结果|结论|查询|回答|数字)|之前那个|上[一1]轮|上一条|上次|那次|前面的(?:结果|分析)|这个结果|那个结果|同样|"
    r"上一问|再说一遍|这次呢|\b(?:again|(?:earlier|previous|last) (?:answer|result|query|metric|number|analysis|total)|"
    r"same (?:query|result|metric)|that (?:result|total|number)|instead|as before)\b", re.I,
)
_CONTINUATION = re.compile(
    r"^(?:那(?:么)?|改成|换成|再按|只看|只算|(?:今|去|明)年(?:呢|的)|"
    r"(?:what|how) about\b|(?:and|instead)\b)", re.I,
)
_SHORT_REPLY = re.compile(
    r"^(?:是|是的|对|对的|可以|就这样|按这个|按那个|第[一二三四1234]个|选[一二三四1234ab]|"
    r"yes|no|ok|the (?:first|second|third) one)[。！!\s]*$", re.I,
)
_QUERY_REF = re.compile(r"\[\[query:(\d{1,6})\]\]", re.I)
_QUERY_MENTION = re.compile(
    r"(?:查询|\bquery)\s*#?\s*(\d{1,2})(?!\d|\s*(?:年|月|日|号|天|周|季度|小时|分钟|元|万|个|%|％|[-/.]\d))",
    re.I,
)
_STOP = frozenset(("the and for what was how from with are you can about total tell show give "
                   "which into have this that please would were last need").split())
_HAN_STOP = frozenset(("请问 帮我 一下 多少 什么 怎么 告诉 可以 统计 查询 分析 数据 "
                       "上个 这个 那个 结果 之前 刚才 时候 能不").split())


def basic_chat(question: str) -> bool:
    key = re.sub(r"\s+", " ", question.strip().casefold()).strip(" .!?,。！？、，~～")
    return key in _SOCIAL or key in _CAPABILITIES


def prompt_terms(text: str) -> set[str]:
    """Bounded lexical hints; not a claim to understand the meaning of a question."""
    words = {w for w in re.findall(r"[a-z][a-z0-9]+", text.casefold()) if w not in _STOP}
    for chunk in re.findall(r"[\u3400-\u9fff]+", text):
        words.update(chunk[i:i+2] for i in range(len(chunk)-1) if chunk[i:i+2] not in _HAN_STOP)
    return words


def _historical_sample(turn, requested_index):
    indexed = [(i, q) for i, q in enumerate(turn["query_results"], 1)
               if q.get("status") == "success"]
    if not indexed:
        return ""
    cited = set(map(int, _QUERY_REF.findall(turn["answer"])))
    if requested_index is not None and not any(i == requested_index for i, _ in indexed):
        return ""
    indexed.sort(key=lambda item: (item[0] == requested_index, item[0] in cited, item[0]), reverse=True)
    index, result = indexed[0]
    columns = result.get("columns", [])
    rows = result.get("rows", [])
    clip_label = lambda v: v[:100] if isinstance(v, str) else v
    shown = [clip_label(v) for v in columns[:8]]
    sample = {"historical_query": index, "sql": result["sql"][:500], "columns": shown,
              "rows": [], "returned_rows": len(rows), "sample_only": True}
    render = lambda: json.dumps(sample, ensure_ascii=False, separators=(",", ":"))
    if len(render()) > HISTORY_EVIDENCE_BUDGET:
        sample.pop("sql")
        if len(render()) > HISTORY_EVIDENCE_BUDGET:
            return ""
    for row in rows[:8]:
        sample["rows"].append([clip_label(v) for v in row[:len(shown)]])
        if len(render()) > HISTORY_EVIDENCE_BUDGET:
            sample["rows"].pop()
            break
    return render()


def needs_recent_samples(question):
    return bool(_QUERY_MENTION.search(question) or _FOLLOWUP.search(question))


def chat_history(turns, question, *, keep_recent=False, budget=HISTORY_BUDGET, packed_turns=None):
    """Select ordinary Q/A first; include one bounded old result only on a follow-up."""
    if not turns or basic_chat(question):
        return []
    terms = prompt_terms(question)
    relevant = [i for i, t in enumerate(turns)
                if terms & prompt_terms(t["question"] + " " + t["answer"][:400])]
    if packed_turns is not None and keep_recent:
        relevant = [i for i, t in enumerate(turns) if not basic_chat(t['question'])]
    if keep_recent:
        # An explicitly scoped continuation may omit the period/metric altogether.
        recent = [i for i, t in enumerate(turns) if not basic_chat(t["question"])][-2:]
        relevant = sorted(set(relevant + recent))
    mention = _QUERY_MENTION.search(question)
    requested_index = int(mention[1]) if mention else None
    followup = needs_recent_samples(question)
    if followup or _CONTINUATION.match(question.strip()) or _SHORT_REPLY.fullmatch(question.strip()):
        relevant = sorted(set(relevant + list(range(max(0, len(turns)-2), len(turns)))))
    # A short answer to the latest clarification must not lose the question it answers.
    if len(question) <= 42:
        clarification_chain = []
        for index in reversed(range(len(turns))):
            turn = turns[index]
            if turn.get("has_evidence") or turn["query_results"] or not turn["answer"].rstrip().endswith(("?", "？")):
                break
            clarification_chain.append(index)
        relevant = sorted(set(relevant + clarification_chain))

    anchor = None
    sample = ""
    if followup:
        for index in reversed(relevant):
            if not turns[index]["query_results"]:
                continue
            candidate = _historical_sample(turns[index], requested_index)
            if candidate:
                anchor, sample = index, candidate
            # Query numbers are scoped to their turn. Do not silently substitute
            # an older successful result for a failed or missing latest query.
            break

    pairs = []
    total = 0
    # Reserve the evidence-bearing pair first; then fit recent whole pairs.
    priority = ([anchor] if anchor is not None else []) + [i for i in reversed(relevant) if i != anchor]
    for index in priority:
        turn = turns[index]
        user = turn["question"][:1250]
        answer = _QUERY_REF.sub(lambda m: f"(historical query {m[1]})", turn["answer"][:1100])
        if index == anchor:
            answer += ("\n[Historical database result samples; may be incomplete; not current data]\n" + sample)
        size = len(user) + len(answer)
        if total + size > budget:
            continue
        pairs.append((index, ({"role": "user", "content": user}, {"role": "assistant", "content": answer})))
        total += size
    pairs.sort()
    if packed_turns is not None:
        packed_turns.extend({"turn_id": turns[index]["id"], "question": turns[index]["question"][:350],
                             "has_evidence": bool(turns[index].get("has_evidence"))}
                            for index, _ in pairs)
    return [message for _, pair in pairs for message in pair]


def model_result(result, evidence_ref, *, budget=MODEL_RESULT_BYTES):
    """Bound each model-side successful result without changing the stored evidence."""
    copy = {"evidence_ref": evidence_ref, **result}
    def dump():
        return json.dumps(copy, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    def size(blob):
        return len(blob.encode("utf-8"))
    full = dump()
    if size(full) <= budget:
        return full
    # A smaller whole-request budget may clip this preview again. Counts
    # always refer to the SQL result, not to the immediately preceding preview.
    copy.update(rows=[], truncated=True, model_preview_only=True)
    copy.setdefault("original_returned_rows", len(result["rows"]))
    copy.setdefault("original_column_count", len(result["columns"]))
    if size(dump()) > budget:
        # Very wide headers: do not send partial cells with shifted column indices.
        copy["columns"] = []
        return dump()
    for row in result["rows"]:
        copy["rows"].append(row)
        if size(dump()) > budget:
            copy["rows"].pop()
            break
    return dump()
