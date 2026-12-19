"""User-confirmed business rules for the current source-bound conversation."""

import json
import re

from .context import basic_chat
from .work_context import followup_without_subject, reconcile_scope_rules, starts_new_task

SCOPE_MARKER = "[Confirmed analysis scope]"


class ScopeError(ValueError):
    pass


class ScopeConflict(ScopeError):
    pass


def scope_topic_matches(scope, question):
    # Scope label is chosen by the user, not an inferred sector/metric.
    phrase = scope["topic"].casefold()
    return bool(re.search(
        (r"(?<![a-z0-9_])" if phrase[0].isascii() and phrase[0].isalnum() else "")
        + re.escape(phrase)
        + (r"(?![a-z0-9_])" if phrase[-1].isascii() and phrase[-1].isalnum() else ""),
        question.casefold(),
    ))


def effective_scope(scope, question, turns, *, plan=None):
    """A manual default must belong to the task selected by the dialogue resolver."""
    if not scope or basic_chat(question) or starts_new_task(question):
        return None
    key = scope.get("task_key") or scope["id"]
    source = scope.get("source_turn_id")
    plan = plan or {}
    current = plan.get("send") or {}
    goal = current.get("goal", {})
    eligible = scope_topic_matches(scope, question)
    if plan.get("continued"):
        eligible = eligible or (
            current.get("scope_task_key") == key
            or (source is not None and goal.get("turn_id") == source)
            or scope_topic_matches(scope, goal.get("text", ""))
        )
    # A rule may have been set from a later turn or a legacy chat without
    # working state. Require that exact source, not just any earlier scope.
    if not eligible and (plan.get("continued") or followup_without_subject(question)):
        prior = next((t for t in reversed(turns) if not basic_chat(t["question"])), None)
        if prior:
            stats = prior.get("run_stats") or {}
            prior_task = (stats.get("working_context") or {}).get("id")
            if not prior_task or prior_task == current.get("id"):
                applied = stats.get("analysis_scope") or {}
                eligible = (prior["id"] == source or (applied.get("task_key") or applied.get("id")) == key)
    if not eligible:
        return None
    if plan.get("next") and not plan.get("temporary"):
        plan["next"]["scope_task_key"] = key
    return reconcile_scope_rules(scope, plan)


def scope_message(scope):
    return SCOPE_MARKER + "\n" + json.dumps(
        {"topic": scope["topic"], "rules": scope["rules"]}, ensure_ascii=False, separators=(",", ":")
    )
