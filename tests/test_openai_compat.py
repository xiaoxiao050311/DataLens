import json

import httpx
import pytest

from sql_agent.agent import build_graph, extract_final_text
from sql_agent.openai_compat import OpenAICompatibleClient


async def test_openai_compatible_tool_cycle_preserves_ids_arguments_and_results():
    requests = []

    def endpoint(request):
        body = json.loads(request.content)
        requests.append(body)
        if len(requests) == 1:
            message = {'role': 'assistant', 'content': None, 'tool_calls': [
                {'id': 'call_1', 'type': 'function', 'function': {'name': 'get_schema', 'arguments': '{}'}},
                {'id': 'call_2', 'type': 'function', 'function': {'name': 'run_sql', 'arguments': '{"query":"SELECT 1"}'}}]}
        else:
            message = {'role': 'assistant', 'content': '查询结果是 1。'}
        return httpx.Response(200, json={'choices': [{'message': message}]})

    client = OpenAICompatibleClient('https://model.example/v1', 'secret', 'test-model',
                                    transport=httpx.MockTransport(endpoint))

    async def tool(name, params):
        return 'schema' if name == 'get_schema' else '[(1,)]'

    graph = build_graph(client, tool, verbose=False)
    state = await graph.ainvoke({'messages': [{'role': 'user', 'content': '查询'}],
        'tools': [{'name': 'get_schema', 'description': 'schema', 'input_schema': {'type': 'object'}},
                  {'name': 'run_sql', 'description': 'sql', 'input_schema': {'type': 'object'}}],
        'turn_count': 0, 'sql_retry_count': 0, 'database_schema': ''})
    assert extract_final_text(state) == '查询结果是 1。'
    assert requests[0]['model'] == 'test-model'
    assert requests[0]['tools'][1]['function']['name'] == 'run_sql'
    assert requests[1]['messages'][-2:] == [
        {'role': 'tool', 'tool_call_id': 'call_1', 'content': 'schema'},
        {'role': 'tool', 'tool_call_id': 'call_2', 'content': '[(1,)]'}]
    assert requests[1]['messages'][-3]['tool_calls'][1]['function']['arguments'] == '{"query": "SELECT 1"}'


def test_openai_compatible_configuration_requires_key(monkeypatch):
    from sql_agent.agent import create_llm_client
    monkeypatch.setenv('LLM_PROVIDER', 'openai')
    monkeypatch.setenv('OPENAI_BASE_URL', 'https://api.example.com/v1')
    monkeypatch.delenv('OPENAI_API_KEY', raising=False)
    with pytest.raises(RuntimeError, match='OPENAI_API_KEY'):
        create_llm_client()
