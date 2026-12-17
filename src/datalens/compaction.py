
"""Budget the outgoing chat request and compress completed history without an LLM."""

import json
import re

from .context import model_result

DEFAULT_INPUT_BUDGET = 9_000  # Application soft cap for providers with no window metadata.
PROTECTED_TURNS = 3
MAX_EVENTS = 10
VERSION = 1
MARKER = "[Compacted earlier conversation index; not current rules or query results]"
_REFS = re.compile(r"\[\[query:(\d+)\]\]", re.I)


class ContextBudgetExceeded(ValueError):
    pass


def _json(value):
    def encode(obj):
        if hasattr(obj, "model_dump"):
            return obj.model_dump()
        if hasattr(obj, "__dict__"):
            return vars(obj)
        return str(obj)

    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=encode)


def estimate_input(arguments):
    """Conservative heuristic, not the provider's billing count or a tokenizer."""
    text = _json({k: v for k, v in arguments.items() if k in ("system", "messages", "tools")})
    other_bytes = len(text.encode("utf-8")) - len(text)
    # ASCII ~3 chars/token, non-ASCII ~1.5 tokens per Han character.
    return (len(text) + 2) // 3 + (other_bytes * 3 + 4) // 5 + 4 * len(arguments["messages"])


def input_budget(context_window=None, output_reserve=4500):
    if not isinstance(context_window, int) or context_window < 1024:
        return DEFAULT_INPUT_BUDGET
    return max(1, min(DEFAULT_INPUT_BUDGET, context_window - output_reserve - max(256, context_window // 20)))


def _shrink_old_results(messages):
    coords = [(i, j) for i, m in enumerate(messages) if m["role"] == "user" and isinstance(m["content"], list)
              for j, b in enumerate(m["content"]) if isinstance(b, dict) and b.get("type") == "tool_result"
              and isinstance(b.get("content"), str) and b["content"].startswith('{"evidence_ref":')]
    changes = 0
    out = list(messages)
    # Newest result stays at its prior fidelity; preserve every tool ID/response pair.
    for i, j in coords[:-1]:
        blocks = list(out[i]["content"])
        block = blocks[j]
        raw = block["content"]
        if len(raw.encode("utf-8")) <= 1200:
            continue
        try:
            obj = json.loads(raw)
            ref = obj.pop("evidence_ref")
            preview = model_result(obj, ref, budget=1200)
            if len(preview.encode("utf-8")) >= len(raw.encode("utf-8")):
                continue
        except (ValueError, TypeError, KeyError, OverflowError):
            continue
        blocks[j] = {**block, "content": preview}
        out[i] = {**out[i], "content": blocks}
        changes += 1
    return out, changes


def _event(record):
    text = " ".join(_REFS.sub(r"(historical query \1)", record["question"]).split())
    return {"turn_id": record["turn_id"], "requested": text[:145],
            "has_query_evidence": bool(record.get("has_evidence"))}


def pack_chat_request(arguments, records, checkpoint, *, limit=None):
    """Protect the trailing current request and active tool chain; compact older Q/A pairs."""
    limit = DEFAULT_INPUT_BUDGET if limit is None else limit
    before = estimate_input(arguments)
    messages = arguments["messages"]
    budget = {"estimated": True, "input_tokens_before": before, "input_tokens_after": before,
              "input_budget": limit, "mode": "unchanged", "compacted_turns": 0, "dropped_turns": 0,
              "trimmed_tool_results": 0, "checkpoint_used": False}
    packed = {**arguments}
    if before * 100 >= 70 * limit:
        messages, changed = _shrink_old_results(messages)
        if changed:
            budget.update(mode="trimmed", trimmed_tool_results=changed)
    # Only independently mapped, complete historical Q/A pairs are eligible.
    for i in range(len(records)):
        q, a = messages[2*i:2*i+2] if len(messages) > 2*i+1 else ({}, {})
        if q.get("role") != "user" or a.get("role") != "assistant" or not (
            isinstance(q.get("content"), str) and isinstance(a.get("content"), str)
        ):
            records = []
            break
    current_estimate = estimate_input({**arguments, "messages": messages})
    previous = checkpoint if checkpoint and checkpoint.get("v") == VERSION else None
    events = {e["turn_id"]: e for e in (previous or {}).get("events", [])}
    covered = (previous or {}).get("through", 0)
    target = limit * 60 // 100
    removed = 0
    if current_estimate * 100 >= limit * 85:
        for r in records[:max(0, len(records) - PROTECTED_TURNS)]:
            removed += 1
            events[r["turn_id"]] = _event(r)
            covered = max(covered, r["turn_id"])
            if estimate_input({**arguments, "messages": messages[2*removed:]}) <= target:
                break
    # Recent Q/A is preferred; only sacrifice the older part of that window
    # when it cannot fit even without an index. Never remove the latest pair.
    while removed < len(records) - 1 and estimate_input(
        {**arguments, "messages": messages[2*removed:]}
    ) > limit:
        r = records[removed]
        events[r["turn_id"]] = _event(r)
        covered = max(covered, r["turn_id"])
        removed += 1
    kept_ids = {r["turn_id"] for r in records[removed:]}
    available = [event for turn_id, event in sorted(events.items()) if turn_id not in kept_ids]
    available = available[-MAX_EVENTS:]
    suffix = messages[2*removed:]
    payload = None
    projected = available[:]
    while projected:
        block = {"role":"user", "content": MARKER + "\n" + _json(projected)}
        with_events = [block, *suffix]
        if estimate_input({**arguments, "messages": with_events}) <= limit:
            payload = with_events
            break
        projected.pop(0)
    final = payload if payload is not None else suffix
    after = estimate_input({**arguments, "messages": final})
    if after > limit:
        raise ContextBudgetExceeded("The required conversation context exceeds the model input budget.")
    if removed or payload is not None:
        budget["mode"] = ("compacted" if payload is not None else "degraded")
    # Freshly truncated rows not represented in the bounded snapshot are still recallable by raw history.
    represented = {e["turn_id"] for e in projected}
    count = sum(r["turn_id"] in represented for r in records[:removed])
    budget.update(input_tokens_after=after, compacted_turns=len(projected), dropped_turns=removed-count,
                  checkpoint_used=payload is not None)
    packed["messages"] = final
    if payload is not None:
        checkpoint = {"v": VERSION, "through": covered, "events": projected}
    else:
        checkpoint = previous
    return packed, budget, checkpoint
