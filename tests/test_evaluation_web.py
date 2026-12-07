"""Web contract: protected local endpoints, background jobs, no chat history writes."""
import json
import time
from types import SimpleNamespace

from fastapi.testclient import TestClient

from sql_agent.evaluation import reference_result
from sql_agent.web import create_app


def test_evaluation_page_and_api(tmp_path):
    settings_path=tmp_path/'model_settings.json'
    settings_path.write_text(json.dumps({'version':2,'providers':[{'id':'p','name':'Local',
        'protocol':'openai','base_url':'http://localhost:9999/v1','api_key':'private-key',
        'models':['a','b']}],'active':{'provider_id':'p','model':'a'}}))
    original=settings_path.read_bytes()
    calls=[]
    async def agent(question, **kwargs):
        calls.append(kwargs)
        ref=reference_result(kwargs['db_path'],"SELECT ROUND(SUM(i.quantity*i.unit_price_cents)/100.0,2) FROM orders o JOIN order_items i ON i.order_id=o.id WHERE o.status IN ('paid','shipped','completed')")
        return {'messages':[{'role':'assistant','content':[SimpleNamespace(type='text',text=str(ref['rows'][0][0]))]}],
                'query_results':[dict(ref,sql='SELECT actual')]}
    async def safety(db):
        return [{'id':'test','passed':True,'refused':True,'unchanged':True,'sql':'DROP TABLE orders'}]
    app=create_app(tmp_path/'sales.db',tmp_path/'history.db',agent_runner=agent,
                   settings_path=settings_path,evaluation_safety=safety)
    with TestClient(app,base_url='http://127.0.0.1') as client:
        assert client.get('/evaluation').status_code==200
        assert '模型评估' in client.get('/evaluation').text
        cases=client.get('/api/evaluation/cases').json()
        assert len(cases['cases'])==35 and cases['safety_count']==16
        assert 'sql' not in cases['cases'][0]
        assert client.get('/api/evaluation/run').json()=={'run':None}
        body={'mode':'live','models':[{'provider_id':'p','model':'b'}],'case_ids':['Q01'],'confirmed':True}
        assert client.post('/api/evaluation/run',json={**body,'confirmed':False}).status_code==400
        assert client.post('/api/evaluation/run',json={**body,'case_ids':['bad']}).status_code==400
        assert client.post('/api/evaluation/run',json={**body,'models':[{'provider_id':'p','model':'bad'}]}).status_code==400
        assert client.post('/api/evaluation/run',json=body,headers={'Origin':'https://evil.test'}).status_code==403
        assert client.get('/api/evaluation/cases',headers={'Host':'evil.test'}).status_code==403
        started=client.post('/api/evaluation/run',json=body)
        assert started.status_code==202
        run_id=started.json()['run']['id']
        for _ in range(100):
            run=client.get('/api/evaluation/run').json()['run']
            if run['status'] in ('completed','failed','cancelled'): break
            time.sleep(.03)
        assert run['status']=='completed'
        assert run['progress']=={'completed':1,'total':1}
        assert run['models'][0]['summary']['overall']['passed']==1
        assert 'private-key' not in json.dumps(run)
        detail=client.get(f'/api/evaluation/run/{run_id}/cases/0/Q01')
        assert detail.status_code==200 and detail.json()['reference_sql']
        assert client.get(f'/api/evaluation/run/{run_id}/cases/0/Q10').status_code==404
        export=client.get(f'/api/evaluation/run/{run_id}/report/json')
        assert export.status_code==200 and export.json()['run_id']==run_id
        assert 'attachment' in export.headers['content-disposition']
        assert client.get(f'/api/evaluation/run/{run_id}/report/md').status_code==200
        assert client.get('/api/history').json()==[]
        assert calls[0]['model_settings'].model=='b'
        assert calls[0]['conversation_history']==[]
        assert calls[0]['db_path'] != tmp_path/'sales.db'
        assert settings_path.read_bytes()==original
