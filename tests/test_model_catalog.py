"""Provider catalogue migration, isolation, discovery, and real query routing."""
from types import SimpleNamespace
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from datalens.model_catalog import ModelCatalogStore, discover_models
from datalens.model_settings import ModelSettings
from datalens.sources import SourceStore
from datalens.web import create_app


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv('LLM_PROVIDER', 'openai')
    monkeypatch.setenv('OPENAI_BASE_URL', 'http://127.0.0.1:3425/v1')
    monkeypatch.setenv('OPENAI_MODEL', 'env-model')
    monkeypatch.setenv('OPENAI_API_KEY', 'env-key-private')


def draft(**changes):
    return dict(provider_id=None, name='Remote', protocol='openai',
                base_url='https://example.test/v1', models=['model-a','model-b'],
                api_key='remote-private-key',keep_api_key=False,**{}) | changes


def test_migrates_old_settings_and_persists_multiple_groups(tmp_path, env):
    cfg=tmp_path/'model_settings.json'
    cfg.write_text(json.dumps({'provider':'openai','base_url':'http://127.0.0.1:3425/v1',
                               'model':'legacy-model','api_key':'legacy-private-key'}))
    history=tmp_path/'history.db'
    source=SourceStore(tmp_path/'sources').import_file('metrics.csv',b'value\n1\n')
    calls=[]
    async def runner(question,**kwargs):
        calls.append(kwargs['model_settings'])
        return {'messages':[{'role':'assistant','content':[SimpleNamespace(type='text',text='ok')]}]}
    def app():
        return create_app(history,runner)
    with TestClient(app(),base_url='http://localhost') as client:
        result=client.get('/api/model-catalog')
        first=result.json()['providers'][0]
        assert first['models']==['legacy-model']
        assert 'legacy-private-key' not in result.text
        assert json.loads(cfg.read_text())['model']=='legacy-model' # no rewrite until save
        update=client.put('/api/model-catalog/provider',json=draft(
            provider_id=first['id'],name='Local',base_url=first['base_url'],
            models=['legacy-model','local-b','local-b'],api_key=None,keep_api_key=True))
        assert update.status_code==200
        assert update.json()['providers'][0]['models']==['legacy-model','local-b']
        create=client.put('/api/model-catalog/provider',json=draft())
        assert create.status_code==200 and 'remote-private-key' not in create.text
        remote=create.json()['providers'][1]
        assert remote['models']==['model-a','model-b']
        selection=client.put('/api/model-catalog/active',json={'provider_id':remote['id'],'model':'model-b'})
        assert selection.json()['active']=={'provider_id':remote['id'],'model':'model-b'}
        reply=client.post('/api/query',json={'question':'one','source_id':source['id']}).json()
        assert calls[-1].base_url==remote['base_url'] and calls[-1].model=='model-b'
        assert calls[-1].api_key=='remote-private-key'
        # Exact per-message model also works if another tab changed the default.
        res=client.post('/api/query',json={'question':'two','session_id':reply['session_id'],'source_id':source['id'],
                         'model_provider_id':first['id'],'model_id':'local-b'})
        assert res.status_code==200 and calls[-1].api_key=='legacy-private-key' and calls[-1].model=='local-b'
        assert res.json()['session_id']==reply['session_id']
        assert client.post('/api/query',json={'question':'invalid','source_id':source['id'],'model_provider_id':remote['id'],'model_id':'unknown'}).status_code==400
        # Stale pre-catalog UI cannot erase the new collection.
        assert client.delete('/api/model-settings').status_code==409
    with TestClient(app(),base_url='http://localhost') as client:
        result=client.get('/api/model-catalog').json()
        assert len(result['providers'])==2 and result['active']['model']=='model-b'
        assert client.get('/api/model-settings').json()['model']=='model-b'
        assert client.delete('/api/model-catalog/provider/'+remote['id']).json()['active']['model']=='legacy-model'
        assert len(client.get('/api/history').json())==2
        assert client.delete('/api/model-catalog/provider/'+first['id']).json()['active'] is None
        assert client.post('/api/query',json={'question':'none'}).status_code==400


def test_env_migration_and_discovery_does_not_persist_or_transfer_secrets(tmp_path,env):
    seen=[]
    def discover(settings):
        seen.append(settings)
        return ['x','y','z']
    def probe(settings):
        seen.append(settings)
        return {'ok':True}
    app=create_app(tmp_path/'history.db',model_tester=probe,model_discoverer=discover)
    with TestClient(app,base_url='http://localhost') as client:
        get=client.get('/api/model-catalog')
        p=get.json()['providers'][0]
        assert get.json()['source']=='environment' and p['models']==['env-model']
        assert 'env-key-private' not in get.text
        request=draft(provider_id=p['id'],base_url=p['base_url'],name='Local',models=[],
                      api_key=None,keep_api_key=True)
        r=client.post('/api/model-catalog/discover',json=request)
        assert r.json()=={'models':['x','y','z']} and seen[-1].api_key=='env-key-private'
        assert not (tmp_path/'model_settings.json').exists()
        assert client.post('/api/model-catalog/discover',json={**request,'base_url':'https://another.test/v1'}).status_code==400
        assert len(seen)==1
        r=client.post('/api/model-catalog/test',json={**request,'models':['x','y']})
        assert r.json()=={'ok':True} and seen[-1].model=='x'
        assert client.get('/api/history').json()==[]
        assert client.get('/api/model-catalog').json()['active']['model']=='env-model'
        assert client.put('/api/model-catalog/provider',json=draft(api_key={'secret':'do-not-echo'})).status_code==422
        assert client.post('/api/model-catalog/discover',json=request,headers={'Origin':'https://evil.test'}).status_code==403


def test_openai_discover_http_models_uses_provider_key_and_deduplicates(monkeypatch):
    actual=httpx.Client
    options=[]
    def handler(request):
        assert request.method=='GET' and str(request.url)=='https://provider.test/v1/models'
        assert request.headers['authorization']=='Bearer private-key'
        return httpx.Response(200,json={'data':[{'id':'one'},{'id':'two'},{'id':'one'},{'id':None}]})
    def client_factory(**kwargs):
        options.append(kwargs)
        return actual(transport=httpx.MockTransport(handler),**kwargs)
    monkeypatch.setattr(httpx,'Client',client_factory)
    assert discover_models(ModelSettings('openai','https://provider.test/v1','probe','private-key'))==['one','two']
    assert options[-1]['trust_env'] is True


def test_openai_discovery_bypasses_system_proxy_for_loopback_gateway(monkeypatch):
    actual=httpx.Client
    options=[]
    def handler(request):
        assert str(request.url)=='http://127.0.0.1:3425/v1/models'
        return httpx.Response(200,json={'data':[{'id':'local-model'}]})
    def client_factory(**kwargs):
        options.append(kwargs)
        return actual(transport=httpx.MockTransport(handler),**kwargs)
    monkeypatch.setattr(httpx,'Client',client_factory)
    result=discover_models(ModelSettings('openai','http://127.0.0.1:3425/v1','probe','local-key'))
    assert result==['local-model']
    assert options[-1]['trust_env'] is False


def test_edit_removes_active_model_and_selects_valid_replacement(tmp_path,env):
    store=ModelCatalogStore(tmp_path/'model_settings.json')
    p=store.public_catalog()['providers'][0]
    updated=store.upsert(pid=p['id'],name='Local',protocol='openai',base_url=p['base_url'],
                  models=['replacement','another'],api_key=None,keep_api_key=True)
    assert updated['active']['model']=='replacement'
    assert store.current()[0].api_key=='env-key-private'


def test_empty_provider_can_save_reload_discover_and_add_first_model(tmp_path, monkeypatch):
    monkeypatch.setenv('LLM_PROVIDER', 'openai')
    monkeypatch.setenv('OPENAI_MODEL', '')
    cfg = tmp_path/'model_settings.json'
    seen = []

    def discover(settings):
        seen.append(settings.base_url)
        return []

    def make_app():
        return create_app(tmp_path/'history.db', settings_path=cfg, model_discoverer=discover)

    with TestClient(make_app(), base_url='http://localhost') as client:
        empty = client.put('/api/model-catalog/provider', json=draft(models=[]))
        assert empty.status_code == 200, empty.text
        empty_payload = empty.json()
        provider = empty_payload['providers'][0]
        pid = provider['id']
        assert provider['models'] == [] and empty_payload['active'] is None
        assert provider['has_api_key'] and 'remote-private-key' not in empty.text

    with TestClient(make_app(), base_url='http://localhost') as client:
        assert client.get('/api/model-catalog').json() == empty_payload
        valid = draft(provider_id=pid, name='Renamed', models=[], api_key=None, keep_api_key=True)
        renamed = client.put('/api/model-catalog/provider', json=valid).json()
        assert renamed['providers'][0]['name'] == 'Renamed'
        assert renamed['active'] is None
        assert client.post('/api/model-catalog/discover', json=valid).json() == {'models': []}
        assert seen == ['https://example.test/v1']
        assert client.post('/api/model-catalog/test', json=valid).status_code == 400
        for model in ('', 'catalog-probe', 'nonexistent'):
            assert client.put('/api/model-catalog/active', json={'provider_id':pid,'model':model}).status_code == 400
        assert client.post('/api/query', json={'question':'no active model'}).status_code == 400
        for invalid in ({'name':'   '}, {'protocol':'not-supported'}, {'base_url':'file:///fixture'},
                        {'base_url':'https://other.test/v1'}, {'api_key':None,'keep_api_key':False}):
            res = client.put('/api/model-catalog/provider',json={**valid,**invalid})
            assert res.status_code == 400, res.text
        active = client.put('/api/model-catalog/provider', json={**valid,'models':['added-later']})
        assert active.json()['active'] == {'provider_id':pid,'model':'added-later'}
        assert 'remote-private-key' not in active.text

    with TestClient(make_app(), base_url='http://localhost') as client:
        assert client.get('/api/model-catalog').json()['providers'][0]['models'] == ['added-later']


def test_clearing_last_model_falls_back_only_to_an_existing_model(tmp_path, monkeypatch):
    monkeypatch.setenv('LLM_PROVIDER', 'openai')
    monkeypatch.setenv('OPENAI_MODEL', '')
    store = ModelCatalogStore(tmp_path/'model_settings.json')
    params = dict(pid=None, protocol='openai', base_url='http://127.0.0.1/v1',
                  api_key=None, keep_api_key=False)
    first_empty = store.upsert(**params, name='Empty first', models=[])['providers'][0]['id']
    configured = store.upsert(**params, name='Configured', models=['existing'])
    active_id = configured['active']['provider_id']
    assert active_id != first_empty
    ready = store.upsert(**params, name='Second', models=['second'])
    spare_id = ready['providers'][-1]['id']
    assert ready['active'] == {'provider_id':active_id,'model':'existing'}
    already_running = store.current()[0]

    cleared = store.upsert(**{**params,'pid':active_id}, name='Configured', models=[])
    assert cleared['active'] == {'provider_id':spare_id,'model':'second'}
    assert already_running.model == 'existing'
    assert cleared['providers'][1]['models'] == []
    removed = store.delete_provider(spare_id)
    assert removed['active'] is None and len(removed['providers']) == 2
    assert all(provider['models'] == [] for provider in removed['providers'])
    assert ModelCatalogStore(store.path).public_catalog() == removed
