import sqlite3
from types import SimpleNamespace

from fastapi.testclient import TestClient

from sql_agent.ecommerce import build_demo_database
from sql_agent.web import create_app


def test_dashboard_and_history_persist_in_separate_database(tmp_path):
    data, history = tmp_path / 'sales.db', tmp_path / 'history.db'
    build_demo_database(data)

    async def agent(question, **kwargs):
        assert kwargs['db_path'] == data
        return {'messages': [{'role': 'assistant', 'content': [SimpleNamespace(type='text', text='有 1 个订单')]}],
                'executed_sql': ['SELECT COUNT(*) FROM orders']}

    app = create_app(data, history, agent_runner=agent)
    with TestClient(app) as client:
        assert client.get('/api/dashboard').json()['orders'] > 0
        result = client.post('/api/query', json={'question': '有多少订单？'})
        assert result.status_code == 200
        assert result.json()['sql'] == ['SELECT COUNT(*) FROM orders']
        assert client.post('/api/query', json={'question': '   '}).status_code == 400

    with TestClient(create_app(data, history, agent_runner=agent)) as client:
        saved = client.get('/api/history').json()
        assert saved[0]['question'] == '有多少订单？'
        assert saved[0]['answer'] == '有 1 个订单'
        assert saved[0]['sql'] == ['SELECT COUNT(*) FROM orders']
    with sqlite3.connect(data) as db:
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='query_history'").fetchone()


def test_failed_model_request_does_not_leak_details_or_create_success_history(tmp_path):
    data, history = tmp_path / 'sales.db', tmp_path / 'history.db'
    build_demo_database(data)

    async def agent(question, **kwargs):
        raise ValueError('secret-token-from-provider')

    with TestClient(create_app(data, history, agent_runner=agent)) as client:
        result = client.post('/api/query', json={'question': '测试'})
        assert result.status_code == 502
        assert 'secret-token-from-provider' not in result.text
        assert client.get('/api/history').json() == []


def test_delete_history_removes_only_selected_record_and_persists(tmp_path):
    data, history = tmp_path / 'sales.db', tmp_path / 'history.db'
    build_demo_database(data)

    async def agent(question, **kwargs):
        return {'messages': [{'role': 'assistant', 'content': [SimpleNamespace(type='text', text='完成')]}],
                'executed_sql': ['SELECT 1']}

    app = create_app(data, history, agent_runner=agent)
    with TestClient(app) as client:
        client.post('/api/query', json={'question': '第一条'})
        client.post('/api/query', json={'question': '第二条'})
        entries = client.get('/api/history').json()
        removed_id = entries[0]['id']
        assert client.delete(f'/api/history/{removed_id}').status_code == 200
        assert client.delete(f'/api/history/{removed_id}').status_code == 404
        assert [row['question'] for row in client.get('/api/history').json()] == ['第一条']
        assert client.get('/api/dashboard').json()['orders'] > 0

    with TestClient(create_app(data, history, agent_runner=agent)) as client:
        assert [row['question'] for row in client.get('/api/history').json()] == ['第一条']
