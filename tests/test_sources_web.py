from types import SimpleNamespace
import sqlite3
from fastapi.testclient import TestClient
from sql_agent.web import create_app


def test_source_workflow(tmp_path):
    data, history = tmp_path/'demo.db', tmp_path/'history.db'
    calls = []
    async def runner(question, **kwargs):
        calls.append(kwargs)
        path = kwargs['db_path']
        with sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True) as db:
            if kwargs.get('data_source_kind') == 'imported':
                value = db.execute('SELECT SUM(amount) FROM inventory').fetchone()[0]
            else:
                value = db.execute('SELECT COUNT(*) FROM orders').fetchone()[0]
        return {'messages':[{'role':'assistant','content':[SimpleNamespace(type='text',text=str(value))]}],
                'executed_sql':[], 'query_results':[]}
    app = create_app(data,history,agent_runner=runner)
    with TestClient(app,base_url='http://127.0.0.1') as c:
        assert c.get('/sources').status_code == 200
        assert [s['id'] for s in c.get('/api/sources').json()] == ['demo']
        url='/api/sources/import?filename=inventory.csv'
        headers={'Content-Type':'application/octet-stream'}
        assert c.post(url,content=b'amount\n4\n7',headers={**headers,'Origin':'https://evil.invalid'}).status_code == 403
        assert c.post(url,content=b'a'*(10*1024*1024+1),headers=headers).status_code == 413
        assert c.post(url,content=b'a,b\n1,2,3',headers=headers).status_code == 400
        r=c.post(url,content=b'amount\n4\n7',headers=headers)
        assert r.status_code == 201,r.text
        imported=r.json();sid=imported['id']
        profile_response = c.get(f'/api/sources/{sid}/profile')
        assert profile_response.status_code == 200, profile_response.text
        amount = profile_response.json()['tables'][0]['columns'][0]
        assert amount['name'] == 'amount'
        assert amount['semantic']['suggested_role'] == 'measure'
        semantic_response = c.put(f'/api/sources/{sid}/semantics', json={'updates': [{
            'table': 'inventory', 'column': 'amount', 'role': 'measure',
            'aggregation': 'sum', 'unit': 'items'
        }]})
        assert semantic_response.status_code == 200, semantic_response.text
        assert semantic_response.json()['tables'][0]['columns'][0]['semantic']['status'] == 'confirmed'
        state_response = c.post(
            '/api/sources/import?filename=states.csv',
            content='\n'.join(['state', 'CA', 'NY']).encode(),
            headers=headers
        )
        assert state_response.status_code == 201, state_response.text
        state_source = state_response.json()
        assert state_source['row_count'] == 2, state_source
        state_id = state_source['id']
        state_table = state_source['tables'][0]['name']
        state_column = state_source['tables'][0]['columns'][0]['name']
        metadata_only = c.put(f'/api/sources/{state_id}/semantics', json={'updates': [{
            'table': state_table, 'column': state_column, 'unit': 'state code'
        }]})
        assert metadata_only.status_code == 200, metadata_only.text
        state_semantic = metadata_only.json()['tables'][0]['columns'][0]['semantic']
        assert state_semantic['role'] is None
        assert state_semantic['status'] == 'needs_confirmation'
        assert state_semantic['unit'] == 'state code'
        aggregation_before_confirmation = c.put(
            f'/api/sources/{state_id}/semantics',
            json={'updates': [{'table': state_table, 'column': state_column, 'aggregation': 'count'}]}
        )
        assert aggregation_before_confirmation.status_code == 400
        assert c.get(f'/api/sources/{sid}/preview?table=inventory').json()['rows'] == [[4],[7]]
        assert not calls
        demo=c.post('/api/query',json={'question':'demo'})
        assert demo.status_code == 200,demo.text
        result=c.post('/api/query',json={'question':'sum','source_id':sid})
        assert result.status_code==200,result.text
        assert result.json()['answer']=='11'
        assert calls[-1]['db_path'] != data
        session=result.json()['session_id']
        assert c.get('/api/conversations/'+session).json()['source_id']==sid
        assert c.post('/api/query',json={'question':'switch','session_id':session,'source_id':'demo'}).status_code==409
        assert len(calls)==2
        assert c.post('/api/query',json={'question':'followup','session_id':session}).json()['answer']=='11'
        assert calls[-1]['conversation_history'][0]['content']=='sum'
        assert c.put('/api/sources/'+sid,json={'archived':True,'name':'Archived inventory'}).status_code==200
        assert c.post('/api/query',json={'question':'new','source_id':sid}).status_code==400
        assert c.post('/api/query',json={'question':'old','session_id':session}).status_code==200
        assert c.get('/api/history',headers={'Origin':'https://evil.invalid'}).status_code==403
        assert c.get('/api/sources',headers={'Host':'evil.invalid'}).status_code==403
        assert c.get('/api/conversations/'+session,headers={'Host':'evil.invalid'}).status_code==403
        assert c.put('/api/sources/'+sid,json={'archived':False}).status_code==200
    with TestClient(create_app(data,history,agent_runner=runner),base_url='http://127.0.0.1') as c:
        assert c.get('/api/sources/'+sid).json()['name']=='Archived inventory'
        persisted = c.get(f'/api/sources/{sid}/profile').json()
        amount = persisted['tables'][0]['columns'][0]['semantic']
        assert amount['role'] == 'measure' and amount['status'] == 'confirmed'
        assert amount['aggregation'] == 'sum' and amount['unit'] == 'items'
        assert c.get('/api/conversations/'+session).json()['turn_count']==3
        assert c.post('/api/query',json={'question':'again','session_id':session}).json()['answer']=='11'


async def test_imported_source_real_mcp_read_only(tmp_path):
    from sql_agent.sources import SourceStore
    from sql_agent.agent import mcp_tool_runner
    from sql_agent.sql_result import decode_sql_result
    store = SourceStore(tmp_path/'数据 目录#'/'sources',tmp_path/'demo.db')
    source = store.import_file('库存.csv','商品,数量\n茶叶,4\n咖啡,7'.encode())
    path,_ = store.resolve(source['id'])
    before=path.read_bytes()
    schema=await mcp_tool_runner('get_schema',{},path)
    assert '库存' in schema and '数量' in schema
    result=decode_sql_result(await mcp_tool_runner('run_sql',{'query':'SELECT SUM("数量") FROM "库存"'},path))
    assert result['status']=='success' and result['rows']==[[11]]
    failed=decode_sql_result(await mcp_tool_runner('run_sql',{'query':'DELETE FROM "库存"'},path))
    assert failed['status']=='error'
    assert path.read_bytes()==before

def test_query_receives_only_the_bound_source_semantic_context(tmp_path):
    import json

    data, history = tmp_path / 'demo.db', tmp_path / 'history.db'
    calls = []

    async def runner(question, **kwargs):
        calls.append(kwargs)
        return {
            'messages': [{'role': 'assistant', 'content': [SimpleNamespace(type='text', text='已完成')]}],
            'executed_sql': [],
            'query_results': [],
        }

    with TestClient(create_app(data, history, agent_runner=runner), base_url='http://127.0.0.1') as client:
        headers = {'Content-Type': 'application/octet-stream'}

        amount = client.post('/api/sources/import?filename=amount.csv',
                             content=b'amount\\n12\\n18', headers=headers).json()
        amount_id = amount['id']
        updated = client.put(f'/api/sources/{amount_id}/semantics', json={'updates': [{
            'table': 'amount', 'column': 'amount', 'role': 'measure',
            'aggregation': 'sum', 'unit': 'USD',
        }]})
        assert updated.status_code == 200, updated.text

        status = client.post('/api/sources/import?filename=status.csv',
                             content=b'status\\npaid\\nfailed', headers=headers).json()
        status_id = status['id']

        first = client.post('/api/query', json={'question': '统计金额', 'source_id': amount_id})
        assert first.status_code == 200, first.text
        amount_context = calls[-1]['semantic_context']
        amount_payload = json.loads(amount_context.split('\\n', 1)[1])
        amount_field = amount_payload['fields'][0]
        assert amount_field['table'] == 'amount'
        assert amount_field['column'] == 'amount'
        assert amount_field['status'] == 'user_confirmed'
        assert amount_field['role'] == 'measure'
        assert amount_field['unit'] == 'USD'
        assert amount_field['aggregation'] == 'sum'

        second = client.post('/api/query', json={'question': '统计状态', 'source_id': status_id})
        assert second.status_code == 200, second.text
        status_context = calls[-1]['semantic_context']
        status_payload = json.loads(status_context.split('\\n', 1)[1])
        status_field = status_payload['fields'][0]
        assert status_field['table'] == 'status'
        assert status_field['column'] == 'status'
        assert status_field['status'] == 'auto_applied'
        assert status_field['role'] == 'status'
        assert 'amount' not in status_context
        assert 'USD' not in status_context
\n