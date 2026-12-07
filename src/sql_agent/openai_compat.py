"""Translate the existing agent's tool protocol to OpenAI Chat Completions."""

from __future__ import annotations

import json
from types import SimpleNamespace

import httpx


class OpenAICompatibleClient:
    def __init__(self, base_url: str, api_key: str, model: str, transport=None, timeout: float = 120):
        self.base_url = base_url.rstrip('/')
        self.api_key = api_key
        self.model = model
        self.transport = transport
        self.timeout = timeout
        self.messages = self

    def create(self, *, system, messages, tools, max_tokens, **_):
        converted = [{'role': 'system', 'content': system}]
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
        definitions = [{'type': 'function', 'function': {
            'name': tool['name'], 'description': tool['description'],
            'parameters': tool['input_schema']}} for tool in tools]
        headers = {'Authorization': f'Bearer {self.api_key}'} if self.api_key else {}
        with httpx.Client(timeout=self.timeout, transport=self.transport) as client:
            response = client.post(f'{self.base_url}/chat/completions', headers=headers, json={
                'model': self.model, 'messages': converted, 'tools': definitions, 'max_tokens': max_tokens})
            response.raise_for_status()
            result = response.json()['choices'][0]['message']
        blocks = []
        if result.get('content'):
            blocks.append(SimpleNamespace(type='text', text=result['content']))
        for call in result.get('tool_calls') or []:
            arguments = json.loads(call['function']['arguments'])
            blocks.append(SimpleNamespace(type='tool_use', id=call['id'],
                name=call['function']['name'], input=arguments))
        return SimpleNamespace(content=blocks, stop_reason='tool_use' if result.get('tool_calls') else 'end_turn')

