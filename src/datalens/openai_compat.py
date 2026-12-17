"""Translate the existing agent's tool protocol to OpenAI Chat Completions."""

from __future__ import annotations

import json
from types import SimpleNamespace

import httpx

from .execution import check_stop
from .model_settings import should_trust_env


class IncompleteModelResponse(ValueError):
    """A provider stopped without a usable result. Never expose raw provider details."""

    def __init__(self, stop_reason=None):
        if stop_reason in ("length", "max_tokens", "model_context_window_exceeded"):
            self.reason = "truncated"
            detail = "模型回复达到长度限制，未能完成。请缩小问题范围后重试。"
        elif stop_reason in ("content_filter", "refusal"):
            self.reason = "filtered"
            detail = "模型服务拒绝了本次回复，未生成完整回答。"
        else:
            self.reason = "incomplete"
            detail = "未收到模型的完整回复，请重试。"
        super().__init__(detail)


class OpenAICompatibleClient:
    def __init__(self, base_url: str, api_key: str, model: str, transport=None, timeout: float = 120):
        self.base_url = base_url.rstrip('/')
        self.api_key = api_key
        self.model = model
        self.transport = transport
        self.timeout = timeout
        self.trust_env = should_trust_env(self.base_url)
        self.messages = self

    def _payload(self, *, messages, max_tokens, system=None, tools=None, **_):
        converted = [] if system is None else [{'role': 'system', 'content': system}]
        for message in messages:
            content = message['content']
            if isinstance(content, str):
                converted.append({'role': message['role'], 'content': content})
            elif message['role'] == 'assistant':
                text, calls = [], []
                for block in content:
                    if getattr(block, 'type', None) == 'text':
                        text.append(block.text)
                    elif getattr(block, 'type', None) == 'tool_use':
                        calls.append({'id': block.id, 'type': 'function', 'function': {
                            'name': block.name, 'arguments': json.dumps(block.input, ensure_ascii=False)}})
                item = {'role': 'assistant', 'content': '\n'.join(text) or None}
                if calls:
                    item['tool_calls'] = calls
                converted.append(item)
            else:
                for block in content:
                    if block.get('type') == 'tool_result':
                        converted.append({'role': 'tool', 'tool_call_id': block['tool_use_id'],
                                          'content': str(block['content'])})
        payload = {'model': self.model, 'messages': converted, 'max_tokens': max_tokens}
        if tools is not None:
            payload['tools'] = [{'type': 'function', 'function': {
                'name': tool['name'], 'description': tool['description'],
                'parameters': tool['input_schema']}} for tool in tools]
        return payload

    def _headers(self):
        return {'Authorization': f'Bearer {self.api_key}'} if self.api_key else {}

    def create(self, **kwargs):
        with httpx.Client(timeout=self.timeout, transport=self.transport, trust_env=self.trust_env) as client:
            response = client.post(f'{self.base_url}/chat/completions', headers=self._headers(),
                                   json=self._payload(**kwargs))
            response.raise_for_status()
            payload = response.json()
        return self._buffered(payload)

    def _buffered(self, payload):
        choice = payload['choices'][0]
        result = choice.get('message') or {}
        # A few compatible gateways omit this key on complete JSON responses.
        # Explicit null is not the same thing, nor is a stream missing its last chunk.
        implied = 'tool_calls' if result.get('tool_calls') else 'stop'
        return self._message(result, choice.get('finish_reason', implied), payload.get('usage'))

    @staticmethod
    def _message(result, finish, usage=None, mode='buffered'):
        calls = result.get('tool_calls') or []
        if result.get('refusal'):
            raise IncompleteModelResponse('refusal')
        # Check termination before parsing arguments: even syntactically valid
        # calls from a cut-off batch must never be dispatched.
        if finish not in ('stop', 'tool_calls', 'function_call'):
            raise IncompleteModelResponse(finish)
        if (finish != 'stop') != bool(calls):
            raise IncompleteModelResponse()
        blocks = []
        if result.get('content'):
            blocks.append(SimpleNamespace(type='text', text=result['content']))
        for call in calls:
            try:
                name, call_id = call['function']['name'], call['id']
                arguments = json.loads(call['function']['arguments'])
            except (KeyError, TypeError, ValueError):
                raise IncompleteModelResponse() from None
            if not all(isinstance(value, str) and value.strip() for value in (name, call_id)):
                raise IncompleteModelResponse()
            blocks.append(SimpleNamespace(type='tool_use', id=call_id, name=name, input=arguments))
        return SimpleNamespace(content=blocks, stop_reason='tool_use' if calls else 'end_turn',
                               usage=usage, output_mode=mode)


    def stream_create(self, *, on_text, cancelled=None, **kwargs):
        """Consume actual Chat Completions SSE, including fragmented tool calls.

        A gateway returning JSON is supported without inventing streaming deltas.
        Only public content is forwarded; reasoning_content is deliberately ignored.
        """
        payload = {**self._payload(**kwargs), 'stream': True, 'stream_options': {'include_usage': True}}
        url = f'{self.base_url}/chat/completions'
        check_stop(cancelled)
        with httpx.Client(timeout=self.timeout, transport=self.transport, trust_env=self.trust_env) as client:
            # Some compatible gateways reject stream_options. Retry only an
            # explicitly rejected option, before any model output was received.
            with client.stream('POST', url, headers=self._headers(), json=payload) as response:
                if response.status_code in (400, 422):
                    error = response.read().decode('utf-8', errors='replace').lower()
                    retry = 'stream_options' in error or 'include_usage' in error
                    if not retry:
                        response.raise_for_status()
                else:
                    return self._consume(response, on_text, cancelled)
            check_stop(cancelled)
            payload.pop('stream_options')
            with client.stream('POST', url, headers=self._headers(), json=payload) as response:
                return self._consume(response, on_text, cancelled)

    def _consume(self, response, on_text, cancelled):
        response.raise_for_status()
        if 'text/event-stream' not in response.headers.get('content-type', '').lower():
            payload = json.loads(response.read())
            check_stop(cancelled)
            return self._buffered(payload)
        text, calls, usage = [], {}, None
        finish = None
        for line in response.iter_lines():
            check_stop(cancelled)
            if not line.startswith('data:'):
                continue
            data = line[5:].strip()
            if data == '[DONE]':
                # A stream without a terminal choice is incomplete.
                break
            if not data:
                continue
            chunk = json.loads(data)
            if chunk.get('error'):
                raise ValueError('Provider stream error')
            if chunk.get('usage') is not None:
                usage = chunk['usage']
            for choice in chunk.get('choices', []):
                if choice.get('index', 0) != 0:
                    continue
                delta = choice.get('delta') or {}
                if delta.get('refusal'):
                    raise IncompleteModelResponse('refusal')
                if finish is not None and (delta.get('content') or delta.get('tool_calls')):
                    raise IncompleteModelResponse()
                piece = delta.get('content')
                if isinstance(piece, str) and piece:
                    text.append(piece)
                    on_text(piece)
                for fragment in delta.get('tool_calls') or []:
                    call = calls.setdefault(fragment['index'], {'id': '', 'function': {'name': '', 'arguments': ''}})
                    call['id'] += fragment.get('id') or ''
                    for key in ('name', 'arguments'):
                        call['function'][key] += (fragment.get('function') or {}).get(key) or ''
                if choice.get('finish_reason') is not None:
                    if finish is not None and finish != choice['finish_reason']:
                        raise IncompleteModelResponse()
                    finish = choice['finish_reason']
                    if finish not in ('stop', 'tool_calls', 'function_call'):
                        raise IncompleteModelResponse(finish)
        check_stop(cancelled)
        return self._message({'content': ''.join(text), 'tool_calls': [calls[i] for i in sorted(calls)]},
                             finish, usage, mode='stream')
