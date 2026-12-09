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


async def test_streaming_graph_executes_tools_and_reports_actual_steps():
    from sql_agent.execution import ExecutionTrace
    requests, events = [], []
    def endpoint(request):
        body = json.loads(request.content)
        requests.append(body)
        if len(requests) == 1:
            delta = {'tool_calls':[{'index':0,'id':'call_1','function':{'name':'get_schema','arguments':'{}'}}]}
            finish = 'tool_calls'
        else:
            assert body['messages'][-1]['content'] == 'schema'
            delta, finish = {'content':'查询完成'}, 'stop'
        chunks = [{'choices':[{'index':0,'delta':delta,'finish_reason':None}]},
                  {'choices':[{'index':0,'delta':{},'finish_reason':finish}]},
                  {'choices':[],'usage':{'prompt_tokens':5,'completion_tokens':2}}]
        return httpx.Response(200,headers={'content-type':'text/event-stream'},
            text=''.join('data: '+json.dumps(c)+'\n\n' for c in chunks)+'data: [DONE]\n\n')
    client = OpenAICompatibleClient('https://model.example/v1','secret','test',transport=httpx.MockTransport(endpoint))
    async def tool(name, params):
        assert name == 'get_schema'
        return 'schema'
    graph = build_graph(client, tool, verbose=False, event_sink=events.append)
    state = await graph.ainvoke({'messages':[{'role':'user','content':'查询'}],
        'tools':[{'name':'get_schema','description':'schema','input_schema':{'type':'object'}}],
        'turn_count':0,'sql_retry_count':0,'database_schema':''})
    assert extract_final_text(state) == '查询完成'
    assert [e['type'] for e in events] == ['model_start','model_end','tool_start','tool_end','model_start','delta','model_end']
    trace = ExecutionTrace()
    for event in events:
        trace.record(event)
    assert trace.summary()['usage']['total_tokens'] == 14
    assert trace.summary()['model_calls'] == 2
    assert trace.summary()['tool_calls'] == 1


@pytest.mark.parametrize(('base_url','expected_trust_env'), [
    ('http://127.0.0.1:3425/v1', False),
    ('http://localhost:3425/v1', False),
    ('https://provider.example/v1', True),
])
def test_openai_client_uses_system_proxy_only_for_remote_endpoints(monkeypatch, base_url, expected_trust_env):
    actual=httpx.Client
    options=[]
    def endpoint(request):
        return httpx.Response(200,json={'choices':[{'message':{'role':'assistant','content':'ok'}}]})
    def client_factory(**kwargs):
        options.append(kwargs)
        return actual(**kwargs)
    monkeypatch.setattr(httpx,'Client',client_factory)
    client=OpenAICompatibleClient(base_url,'test-key','test-model',transport=httpx.MockTransport(endpoint))
    result=client.create(system='system',messages=[],tools=[],max_tokens=10)
    assert result.content[0].text=='ok'
    assert options[-1]['trust_env'] is expected_trust_env
