"""Translate the existing agent's tool protocol to OpenAI Chat Completions."""

from __future__ import annotations

import json
from types import SimpleNamespace

import httpx

from .execution import check_stop
from .model_settings import should_trust_env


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
        return self._message(payload['choices'][0]['message'], payload.get('usage'))

    @staticmethod
    def _message(result, usage=None, mode='buffered'):
        blocks = []
        if result.get('content'):
            blocks.append(SimpleNamespace(type='text', text=result['content']))
        for call in result.get('tool_calls') or []:
            arguments = json.loads(call['function']['arguments'])
            blocks.append(SimpleNamespace(type='tool_use', id=call['id'],
                name=call['function']['name'], input=arguments))
        return SimpleNamespace(content=blocks, stop_reason='tool_use' if result.get('tool_calls') else 'end_turn',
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
            return self._message(payload['choices'][0]['message'], payload.get('usage'))
        text, calls, usage = [], {}, None
        finished = False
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
                    if choice['finish_reason'] not in ('stop', 'tool_calls', 'function_call'):
                        raise ValueError('Model stream ended without a complete answer')
                    finished = True
        check_stop(cancelled)
        if not finished:
            raise ValueError('Incomplete model stream')
        return self._message({'content': ''.join(text), 'tool_calls': [calls[i] for i in sorted(calls)]},
                             usage, mode='stream')
