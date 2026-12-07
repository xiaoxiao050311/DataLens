"""Public execution events; never include private reasoning, prompts or credentials."""
from __future__ import annotations

from time import perf_counter


class GenerationStopped(Exception):
    """Cooperative cancellation, distinct from a model or SQL failure."""


def check_stop(cancelled):
    if cancelled and cancelled():
        raise GenerationStopped()


def token_usage(response):
    usage = getattr(response, 'usage', None)
    if usage is None:
        return None
    def get(key):
        return usage.get(key) if isinstance(usage, dict) else getattr(usage, key, None)
    prompt = get('input_tokens')
    completion = get('output_tokens')
    if prompt is None:
        prompt = get('prompt_tokens')
    if completion is None:
        completion = get('completion_tokens')
    if type(prompt) is not int or type(completion) is not int or min(prompt, completion) < 0:
        return None
    return {'input_tokens': prompt, 'output_tokens': completion, 'total_tokens': prompt + completion}


class ExecutionTrace:
    def __init__(self):
        self.started = perf_counter()
        self.steps = []

    def record(self, event):
        if event['type'] in ('model_start', 'model_end', 'tool_start', 'tool_end', 'tool_skipped', 'schema_start', 'schema_end'):
            self.steps.append(event)

    def summary(self):
        models = [s for s in self.steps if s['type'] == 'model_end']
        tools = [s for s in self.steps if s['type'] == 'tool_start']
        usage = [s.get('usage') for s in models]
        complete = bool(usage) and all(u is not None for u in usage)
        return {'duration_ms': round((perf_counter() - self.started) * 1000, 1),
                'model_calls': len([s for s in self.steps if s['type'] == 'model_start']),
                'tool_calls': len(tools),
                'usage': {k: sum(u[k] for u in usage) for k in ('input_tokens','output_tokens','total_tokens')} if complete else None,
                'steps': self.steps}
