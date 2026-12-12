"""Exercise the local settings API without contacting a real provider."""
import json
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from sql_agent import agent
from sql_agent.model_settings import ModelSettings, ModelSettingsStore, SettingsError
from sql_agent.openai_compat import OpenAICompatibleClient
from sql_agent.web import create_app
from sql_agent.sources import SourceStore


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv('LLM_PROVIDER', 'openai')
    monkeypatch.setenv('OPENAI_BASE_URL', 'http://127.0.0.1:3425/v1')
    monkeypatch.setenv('OPENAI_MODEL', 'original-model')
    monkeypatch.setenv('OPENAI_API_KEY', 'original-private-key')


def config(**changes):
    return {'provider': 'openai', 'base_url': 'http://127.0.0.1:3425/v1',
            'model': 'another-model', 'api_key': None, 'keep_api_key': True, **changes}


def test_env_fallback_save_and_restart_without_exposing_key(tmp_path, env):
    history = tmp_path/'history.db'
    source = SourceStore(tmp_path/'sources').import_file('metrics.csv', b'value\n1\n')
    received = []

    async def runner(question, **kwargs):
        received.append(kwargs['model_settings'])
        return {'messages': [{'role': 'assistant', 'content': [SimpleNamespace(type='text', text='ok')]}]}

    def make_app():
        return create_app(history, agent_runner=runner)

    with TestClient(make_app(), base_url='http://localhost') as client:
        res = client.get('/api/model-settings')
        assert res.json() == {'provider':'openai','base_url':'http://127.0.0.1:3425/v1',
                              'model':'original-model','has_api_key':True,'configured':True,'source':'environment'}
        assert 'original-private-key' not in res.text
        assert res.headers['cache-control'] == 'no-store'
        client.post('/api/query', json={'question':'first','source_id':source['id']})
        assert received[-1].model == 'original-model'
        res = client.put('/api/model-settings', json=config())
        assert res.status_code == 200 and res.json()['source'] == 'local'
        assert res.json()['model'] == 'another-model'
        assert 'original-private-key' not in res.text
        assert client.post('/api/query',json={'question':'second','source_id':source['id']}).status_code == 200
        assert received[-1].model == 'another-model' and received[-1].api_key == 'original-private-key'
        # Switching model endpoints must not silently forward the original secret.
        res = client.put('/api/model-settings',json=config(base_url='https://example.com/v1'))
        assert res.status_code == 400
        assert client.get('/api/model-settings').json()['model'] == 'another-model'
        res = client.put('/api/model-settings',json=config(base_url='https://example.com/v1',
                         keep_api_key=False,api_key='second-private-key',model='custom-model'))
        assert res.status_code == 200 and 'second-private-key' not in res.text
    with TestClient(make_app(), base_url='http://localhost') as client:
        res = client.get('/api/model-settings')
        assert res.json()['model'] == 'custom-model' and 'second-private-key' not in res.text
        client.post('/api/query', json={'question':'third','source_id':source['id']})
        assert received[-1].base_url == 'https://example.com/v1'
        assert received[-1].api_key == 'second-private-key'
        assert client.delete('/api/model-settings').json()['model'] == 'original-model'
        assert not (tmp_path/'model_settings.json').exists()
        assert len(client.get('/api/history').json()) == 3


def test_test_connection_never_persists_sends_history_or_leaks_errors(tmp_path, env):
    seen = []

    def probe(settings):
        seen.append(settings)
        if settings.model == 'bad':
            response = httpx.Response(401, request=httpx.Request('POST',settings.base_url))
            raise httpx.HTTPStatusError('private-provider-error',request=response.request,response=response)
        return {'ok':True}

    with TestClient(create_app(tmp_path/'history.db',model_tester=probe),
                    base_url='http://localhost') as client:
        good = client.post('/api/model-settings/test',json=config(model='tool-model'))
        assert good.json() == {'ok':True}
        assert 'original-private-key' not in good.text and seen[-1].api_key == 'original-private-key'
        text_only = client.post('/api/model-settings/test',json=config(model='text-only'))
        assert text_only.json() == {'ok':True}
        error = client.post('/api/model-settings/test',json=config(model='bad'))
        assert error.status_code == 502 and '认证失败' in error.text
        assert 'private-provider-error' not in error.text
        assert client.get('/api/history').json() == []
        assert client.get('/api/model-settings').json()['model'] == 'original-model'
        assert not (tmp_path/'model_settings.json').exists()


@pytest.mark.parametrize('changes', [
    {'base_url':'file:///secret'},
    {'base_url':'http://user:pass@localhost/v1'},
    {'base_url':'http://localhost/v1?api_key=secret'},
    {'base_url':'https://example.com/v1/chat/completions'},
    {'base_url':'https://example.com/v1','keep_api_key':False},
    {'provider':'unsupported'},
    {'model':'  '},
    {'api_key':'bad\nkey','keep_api_key':False},
])
def test_invalid_configuration(tmp_path, env, changes):
    with TestClient(create_app(tmp_path/'history.db'),
                    base_url='http://127.0.0.1') as client:
        result = client.put('/api/model-settings',json=config(**changes))
        assert result.status_code == 400
        assert 'original-private-key' not in result.text
        assert not (tmp_path/'model_settings.json').exists()


def test_local_only_validation_and_blank_key(tmp_path, env):
    with TestClient(create_app(tmp_path/'history.db'),
                    base_url='http://localhost') as client:
        # No key in a validation error either.
        response = client.put('/api/model-settings',json=config(api_key={'secret':'do-not-echo'}))
        assert response.status_code == 422 and 'do-not-echo' not in response.text
        assert client.put('/api/model-settings',json=config(),headers={'Origin':'https://evil.example'}).status_code == 403
        assert client.put('/api/model-settings',json=config(),headers={'Host':'evil.example'}).status_code == 403
        assert client.put('/api/model-settings',content=json.dumps(config()),headers={'Content-Type':'text/plain'}).status_code == 415
        response = client.put('/api/model-settings',json=config(keep_api_key=False,api_key=None))
        assert response.status_code == 200 and not response.json()['has_api_key']


def test_corrupted_settings_recovery(tmp_path, env):
    path = tmp_path/'model_settings.json'
    path.write_text('invalid', encoding='utf-8')
    with TestClient(create_app(tmp_path/'history.db'),base_url='http://localhost') as client:
        assert client.get('/api/model-settings').status_code == 500
        assert client.delete('/api/model-settings').json()['source'] == 'environment'


@pytest.mark.parametrize('reply', ['hello', None, '   '])
def test_real_compatibility_probe_sends_only_hi(monkeypatch, reply):
    settings = ModelSettings('openai','http://localhost:3425/v1','my-model','private-test-key')
    requests = []
    def handle(request):
        requests.append(request)
        assert str(request.url) == 'http://localhost:3425/v1/chat/completions'
        assert request.headers['authorization'] == 'Bearer private-test-key'
        payload = json.loads(request.content)
        assert payload['model'] == 'my-model'
        assert payload['messages'] == [{'role':'user','content':'hi'}]
        assert 'tools' not in payload and 'tool_choice' not in payload
        return httpx.Response(200,json={'choices':[{'message':{'content':reply}}]})
    client = OpenAICompatibleClient(settings.base_url,settings.api_key,settings.model,
                transport=httpx.MockTransport(handle))
    monkeypatch.setattr(agent,'create_llm_client',lambda settings,timeout:client)
    if reply and reply.strip():
        assert agent.test_model_connection(settings) == {'ok':True}
    else:
        with pytest.raises(ValueError, match='Empty text response'):
            agent.test_model_connection(settings)
    assert len(requests) == 1


def test_anthropic_probe_sends_only_hi_and_closes_client(monkeypatch):
    settings = ModelSettings('anthropic','https://api.anthropic.com','my-model','private-test-key')
    calls = []
    closed = []
    def create(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(content=[SimpleNamespace(type='text',text='hello')])
    client = SimpleNamespace(messages=SimpleNamespace(create=create),close=lambda:closed.append(True))
    monkeypatch.setattr(agent,'create_llm_client',lambda settings,timeout:client)
    assert agent.test_model_connection(settings) == {'ok':True}
    assert calls == [{'model':'my-model','messages':[{'role':'user','content':'hi'}],'max_tokens':800}]
    assert closed == [True]


@pytest.mark.asyncio
async def test_model_selection_reaches_actual_agent(monkeypatch):
    settings = ModelSettings('openai','http://localhost:3425/v1','custom-model','')
    calls = []
    class Fake:
        def __init__(self):
            self.messages = self
        def create(self, **kwargs):
            calls.append(kwargs)
            return SimpleNamespace(content=[SimpleNamespace(type='text',text='ok')],stop_reason='end_turn')
    async def tools(db):
        return []
    monkeypatch.setattr(agent,'load_mcp_tools',tools)
    monkeypatch.setattr(agent,'create_llm_client',lambda cfg: Fake() if cfg == settings else None)
    await agent.run_agent('question',model_settings=settings,verbose=False)
    assert calls[0]['model'] == 'custom-model'


def test_anthropic_factory_uses_saved_basics(monkeypatch):
    import anthropic
    calls = {}
    def factory(**kwargs):
        calls.update(kwargs)
        return object()
    monkeypatch.setattr(anthropic,'Anthropic',factory)
    settings = ModelSettings('anthropic','https://example.com/','custom-claude','test-key')
    agent.create_llm_client(settings)
    assert calls['base_url'] == 'https://example.com'
    assert calls['api_key'] == 'test-key'
