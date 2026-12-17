"""Public execution events; never include private reasoning, prompts or credentials."""
from __future__ import annotations

import json
from copy import deepcopy
from time import perf_counter


class GenerationStopped(Exception):
    """Cooperative cancellation, distinct from a model or SQL failure."""


def check_stop(cancelled):
    if cancelled and cancelled():
        raise GenerationStopped()


TOKEN_FIELDS = ("input_tokens", "output_tokens", "total_tokens")
_CONTEXT_TOOLS = ("get_schema", "run_sql", "ask_clarification")
_FIELD_HEADER = "Selected data-source field metadata follows as JSON."
_HISTORY_HEADER = "\n[Historical database result samples; may be incomplete; not current data]\n"


def _declared_json(text, marker, kind):
    if marker not in text:
        return False
    tail = text.rpartition(marker)[2].strip()
    if marker == _FIELD_HEADER:
        tail = tail.rpartition("\n")[2]
    try:
        data = json.loads(tail)
    except (ValueError, RecursionError):
        return False
    return isinstance(data, dict) and (
        data.get("kind") == kind if kind else type(data.get("historical_query")) is int and isinstance(data.get("rows"), list)
    )


def model_context(arguments, *, analysis_scope=None, working_context=None, recalled_context=None, recall_requested=False):
    """Summarize exactly the assembled model input without retaining any of its text."""
    messages = arguments["messages"]
    system = arguments.get("system") or ""
    users = [i for i, msg in enumerate(messages)
             if msg["role"] == "user" and isinstance(msg["content"], str)]
    current = users[-1] if users else len(messages)
    summary = {
        "system_chars": len(system),
        "question_chars": len(messages[current]["content"]) if users else 0,
        "history_turns": max(0, len(users) - 1 - bool(analysis_scope) - bool(working_context) - bool(recall_requested)),
        "recalled_turns": len(recalled_context or []),
        "history_sample_turns": sum(
            _declared_json(msg["content"], _HISTORY_HEADER, None) for msg in messages[:current]
            if msg["role"] == "assistant" and isinstance(msg["content"], str)
        ),
        "tools": [t["name"] for t in arguments.get("tools", []) if t["name"] in _CONTEXT_TOOLS],
        "field_context": _declared_json(system, _FIELD_HEADER, "field_semantics"),
        "schema_results": 0,
        "sql_results": 0,
        "sql_rows": 0,
        "sql_preview_limited": False,
    }
    if working_context:
        summary["working_context"] = {"carried": True, "decisions": len(working_context["decisions"]),
                                      "directives": len(working_context["directives"]),
                                      "facets": len(working_context["facets"])}
    if analysis_scope:
        summary["analysis_scope"] = {"topic": analysis_scope["topic"], "rule_count": len(analysis_scope["rules"])}
    tool_calls = {}
    for msg in messages[current+1:]:
        blocks = msg["content"]
        if not isinstance(blocks, list):
            continue
        if msg["role"] == "assistant":
            tool_calls.update((block.id, block.name) for block in blocks
                              if getattr(block, "type", None) == "tool_use")
        elif msg["role"] == "user":
            for block in blocks:
                if block.get("type") != "tool_result":
                    continue
                name = tool_calls.get(block.get("tool_use_id"))
                text = block.get("content", "")
                if not isinstance(text, str):
                    continue
                if name == "get_schema" and not block.get("is_error"):
                    summary["schema_results"] += 1
                    summary["field_context"] |= _declared_json(text, _FIELD_HEADER, "field_semantics")
                elif name == "run_sql" and not block.get("is_error"):
                    try:
                        preview = json.loads(text)
                    except (ValueError, RecursionError):
                        continue
                    if isinstance(preview, dict) and isinstance(preview.get("rows"), list):
                        summary["sql_results"] += 1
                        summary["sql_rows"] += len(preview["rows"])
                        summary["sql_preview_limited"] |= preview.get("truncated") is True
    return summary


def token_usage(response):
    usage = getattr(response, 'usage', None)
    if usage is None:
        return None
    def get(key):
        return usage.get(key) if isinstance(usage, dict) else getattr(usage, key, None)
    def measured(value):
        return value if type(value) is int and value >= 0 else None

    prompt = measured(get("prompt_tokens"))
    if prompt is None:
        prompt = measured(get("input_tokens"))
        if prompt is not None:
            # Anthropic reports cached reads/writes separately from base input.
            prompt += sum(measured(get(key)) or 0 for key in ("cache_read_input_tokens", "cache_creation_input_tokens"))
    completion = measured(get("completion_tokens"))
    if completion is None:
        completion = measured(get("output_tokens"))
    total = measured(get("total_tokens"))
    if total is None and prompt is not None and completion is not None:
        total = prompt + completion
    return {key: count for key, count in zip(TOKEN_FIELDS, (prompt, completion, total))
            if count is not None} or None


def pause_analysis_plan(stats):
    """The stored partial is a snapshot; do not pause the still running trace."""
    plan = stats.get("analysis_plan")
    if plan and plan["status"] == "running":
        plan["status"] = "paused"
        for step in plan["steps"]:
            if step["status"] == "running":
                step["status"] = "paused"


def resume_analysis_plan(stats):
    """Only resume the actual summary over saved evidence; no new query was run."""
    plan = stats.get("analysis_plan")
    if not plan or plan.get("status") != "paused":
        return
    steps = {step["id"]: step for step in plan["steps"]}
    if steps.get("evidence", {}).get("query_indices") and steps.get("summary", {}).get("status") == "paused":
        steps["summary"].update(status="completed", title="总结已保存的结果")
        plan["status"] = "completed"


class ExecutionTrace:
    def __init__(self):
        self.started = perf_counter()
        self.steps = []
        self.analysis_plan = None

    def record(self, event):
        if event['type'] == 'analysis_plan':
            self.analysis_plan = event["plan"]
            return
        if event['type'] in ('model_start', 'model_end', 'tool_start', 'tool_end', 'tool_skipped', 'schema_start', 'schema_end'):
            self.steps.append(event)

    def summary(self):
        models = [s for s in self.steps if s['type'] == 'model_end']
        tools = [s for s in self.steps if s['type'] == 'tool_start']
        usage = [s.get('usage') or {} for s in models]
        started_calls = sum(s['type'] == 'model_start' for s in self.steps)
        totals, partial = {}, {}
        for field in TOKEN_FIELDS:
            values = [u[field] for u in usage if type(u.get(field)) is int and u[field] >= 0]
            if values and len(values) == started_calls == len(models):
                totals[field] = sum(values)
            elif values:
                partial[field] = {"tokens": sum(values), "reported_calls": len(values)}
        return {'duration_ms': round((perf_counter() - self.started) * 1000, 1),
                'model_calls': started_calls,
                'tool_calls': len(tools),
                'usage': totals or None,
                'partial_usage': partial or None,
                'steps': self.steps,
                **({'analysis_plan': deepcopy(self.analysis_plan)} if self.analysis_plan else {})}
