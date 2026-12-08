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
                'executed_sql': ['SELECT COUNT(*) FROM orders'],
                'query_results': [{'sql': 'SELECT COUNT(*) FROM orders', 'status': 'success',
                    'columns': ['count'], 'rows': [[1]], 'truncated': False,
                    'duration_ms': 2.0, 'error': None}]}

    app = create_app(data, history, agent_runner=agent)
    with TestClient(app, base_url='http://localhost') as client:
        assert client.get('/api/dashboard').json()['orders'] > 0
        result = client.post('/api/query', json={'question': '有多少订单？'})
        assert result.status_code == 200
        assert result.json()['sql'] == ['SELECT COUNT(*) FROM orders']
        trace = result.json()['query_results'][0]
        assert trace['columns'] == ['count'] and trace['rows'] == [[1]]
        assert trace['status'] == 'success' and trace['duration_ms'] == 2.0
        assert client.post('/api/query', json={'question': '   '}).status_code == 400

    with TestClient(create_app(data, history, agent_runner=agent), base_url='http://localhost') as client:
        saved = client.get('/api/history').json()
        assert saved[0]['question'] == '有多少订单？'
        assert saved[0]['answer'] == '有 1 个订单'
        assert saved[0]['sql'] == ['SELECT COUNT(*) FROM orders']
        assert saved[0]['query_results'] == [trace]
    with sqlite3.connect(data) as db:
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='query_history'").fetchone()


def test_failed_model_request_does_not_leak_details_or_create_success_history(tmp_path):
    data, history = tmp_path / 'sales.db', tmp_path / 'history.db'
    build_demo_database(data)

    async def agent(question, **kwargs):
        raise ValueError('secret-token-from-provider')

    with TestClient(create_app(data, history, agent_runner=agent), base_url='http://localhost') as client:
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
    with TestClient(app, base_url='http://localhost') as client:
        client.post('/api/query', json={'question': '第一条'})
        client.post('/api/query', json={'question': '第二条'})
        entries = client.get('/api/history').json()
        removed_id = entries[0]['id']
        assert client.delete(f'/api/history/{removed_id}').status_code == 200
        assert client.delete(f'/api/history/{removed_id}').status_code == 404
        assert [row['question'] for row in client.get('/api/history').json()] == ['第一条']
        assert client.get('/api/dashboard').json()['orders'] > 0

    with TestClient(create_app(data, history, agent_runner=agent), base_url='http://localhost') as client:
        assert [row['question'] for row in client.get('/api/history').json()] == ['第一条']


def test_existing_history_is_migrated_without_losing_entries(tmp_path):
    data, history = tmp_path / 'sales.db', tmp_path / 'history.db'
    with sqlite3.connect(history) as db:
        db.execute("""CREATE TABLE query_history (
            id INTEGER PRIMARY KEY, created_at TEXT NOT NULL DEFAULT (datetime('now')),
            question TEXT NOT NULL, answer TEXT NOT NULL, sql_json TEXT NOT NULL)""")
        db.execute('INSERT INTO query_history(question,answer,sql_json) VALUES(?,?,?)',
                   ('旧问题', '旧答案', '["SELECT 1"]'))
    with TestClient(create_app(data, history), base_url='http://localhost') as client:
        legacy = client.get('/api/history').json()[0]
        assert legacy['question'] == '旧问题'
        assert legacy['sql'] == ['SELECT 1']
        assert legacy['query_results'] == []
    # Starting the app again must be idempotent.
    with TestClient(create_app(data, history), base_url='http://localhost') as client:
        assert client.get('/api/history').json()[0] == legacy


def test_query_history_keeps_failed_attempt_separate_from_success(tmp_path):
    data, history = tmp_path / 'sales.db', tmp_path / 'history.db'
    failure = {'sql': 'SELECT bad FROM orders', 'status': 'error',
               'columns': [], 'rows': [], 'truncated': False, 'duration_ms': 1.2,
               'error': 'no such column: bad'}
    success = {'sql': 'SELECT 1 AS value', 'status': 'success',
               'columns': ['value'], 'rows': [[1]], 'truncated': False,
               'duration_ms': 0.8, 'error': None}

    async def agent(question, **kwargs):
        return {'messages': [{'role': 'assistant', 'content': [SimpleNamespace(type='text', text='完成')]}],
                'executed_sql': [failure['sql'], success['sql']], 'query_results': [failure, success]}

    with TestClient(create_app(data, history, agent_runner=agent), base_url='http://localhost') as client:
        response = client.post('/api/query', json={'question': '测试'})
        assert response.status_code == 200
        assert response.json()['query_results'] == [failure, success]
        assert client.get('/api/history').json()[0]['query_results'] == [failure, success]


def test_conversation_followups_are_isolated_and_restore_after_restart(tmp_path):
    data, history = tmp_path / 'sales.db', tmp_path / 'history.db'
    calls = []
    trace = {'sql': 'SELECT city FROM customers', 'status': 'success',
             'columns': ['city'], 'rows': [['广州']], 'truncated': False,
             'duration_ms': 1.0, 'error': None}

    async def agent(question, **kwargs):
        calls.append((question, kwargs['conversation_history']))
        return {'messages': [{'role': 'assistant', 'content': [SimpleNamespace(type='text', text=f'回答：{question}')]}],
                'executed_sql': [trace['sql']], 'query_results': [trace]}

    with TestClient(create_app(data, history, agent_runner=agent), base_url='http://localhost') as client:
        first = client.post('/api/query', json={'question': '哪个城市销售额最高？'}).json()
        session = first['session_id']
        assert calls[-1][1] == []
        reply = client.post('/api/query', json={'session_id': session, 'question': '这个城市的订单量呢？'}).json()
        assert reply['session_id'] == session
        prior = calls[-1][1]
        assert prior[0] == {'role': 'user', 'content': first['question']}
        assert '广州' in prior[1]['content'] and first['answer'] in prior[1]['content']
        assert prior[1]['role'] == 'assistant'
        assert first['query_results'] == reply['query_results']
        unrelated = client.post('/api/query', json={'question': '商品排行'}).json()
        assert unrelated['session_id'] != session and calls[-1][1] == []
        assert client.get('/api/conversations').json()[0]['session_id'] == unrelated['session_id']
        assert client.get('/api/conversations/unknown').status_code == 404
        assert client.post('/api/query', json={'session_id': 'unknown', 'question': '测试'}).status_code == 404
        assert len(calls) == 3

    with TestClient(create_app(data, history, agent_runner=agent), base_url='http://localhost') as client:
        assert len(client.get('/api/conversations').json()) == 2
        detail = client.get(f'/api/conversations/{session}').json()
        assert detail['turn_count'] == 2
        assert detail['turns'] == [first, reply]
        client.post('/api/query', json={'session_id': session, 'question': '再按月份统计'})
        assert [m['content'] for m in calls[-1][1] if m['role'] == 'user'] == [first['question'], reply['question']]
        assert all(m['role'] in ('user', 'assistant') for m in calls[-1][1])


def test_conversation_context_is_bounded_and_failure_does_not_save_turn(tmp_path):
    data, history = tmp_path / 'sales.db', tmp_path / 'history.db'
    calls = []

    async def agent(question, **kwargs):
        calls.append(kwargs['conversation_history'])
        if question == '失败':
            raise ValueError('provider error')
        return {'messages': [{'role': 'assistant', 'content': [SimpleNamespace(type='text', text='答' * 5000)]}]}

    with TestClient(create_app(data, history, agent_runner=agent), base_url='http://localhost') as client:
        assert client.post('/api/query', json={'question': '失败'}).status_code == 502
        assert client.get('/api/conversations').json() == []
        session = client.post('/api/query', json={'question': '问题0'}).json()['session_id']
        for i in range(1, 6):
            assert client.post('/api/query', json={'session_id': session, 'question': f'问题{i}'}).status_code == 200
        assert [m['content'] for m in calls[-1] if m['role'] == 'user'] == ['问题1', '问题2', '问题3', '问题4']
        assert len(calls[-1]) == 8
        assert all(len(m['content']) <= 2000 for m in calls[-1])
        assert client.post('/api/query', json={'session_id': session, 'question': '失败'}).status_code == 502
        detail = client.get(f'/api/conversations/{session}').json()
        assert detail['turn_count'] == 6 and len(detail['turns']) == 6
        for turn in detail['turns']:
            assert client.delete(f"/api/history/{turn['id']}").status_code == 200
        assert client.get('/api/conversations').json() == []
        assert client.get(f'/api/conversations/{session}').status_code == 404


def test_legacy_rows_become_independent_sessions_on_upgrade(tmp_path):
    data, history = tmp_path / 'sales.db', tmp_path / 'history.db'
    with sqlite3.connect(history) as db:
        db.execute("""CREATE TABLE query_history (
            id INTEGER PRIMARY KEY, created_at TEXT NOT NULL DEFAULT (datetime('now')),
            question TEXT NOT NULL, answer TEXT NOT NULL, sql_json TEXT NOT NULL,
            query_results_json TEXT NOT NULL DEFAULT '[]')""")
        db.execute('INSERT INTO query_history(question,answer,sql_json) VALUES(?,?,?)',
                   ('旧问题', '旧答案', '["SELECT 1"]'))
    with TestClient(create_app(data, history), base_url='http://localhost') as client:
        sessions = client.get('/api/conversations').json()
        assert len(sessions) == 1 and sessions[0]['title'] == '旧问题'
        entry = client.get('/api/history').json()[0]
        assert entry['session_id'] == sessions[0]['session_id'] and entry['question'] == '旧问题'
        assert client.get('/api/conversations/' + entry['session_id']).json()['turns'] == [entry]
        assert entry['sql'] == ['SELECT 1']
    with TestClient(create_app(data, history), base_url='http://localhost') as client:
        assert client.get('/api/history').json()[0] == entry


def test_concurrent_update_rejects_stale_context(tmp_path):
    from sql_agent.history import HistoryStore, SessionChanged
    store = HistoryStore(tmp_path / 'history.db')
    store.initialize()
    session = store.append(None, None, 'first', 'answer', [], [])['session_id']
    version, _ = store.context(session)
    store.append(session, version, 'second', 'answer', [], [])
    try:
        store.append(session, version, 'stale', 'answer', [], [])
    except SessionChanged:
        pass
    else:
        raise AssertionError('Stale revision accepted')
    assert store.detail(session)['turn_count'] == 2


def test_history_pagination_and_delete_session_isolated(tmp_path):
    from sql_agent.history import HistoryStore
    data, history = tmp_path / 'sales.db', tmp_path / 'history.db'
    store = HistoryStore(history)
    store.initialize()
    first = store.append(None, None, '第一条', '回答', [], [])
    session = first['session_id']
    for i in range(2, 46):
        revision, _ = store.context(session)
        store.append(session, revision, f'问题{i}', '回答', [], [])
    other = store.append(None, None, '独立会话', '回答', [], [])
    with TestClient(create_app(data, history), base_url='http://localhost') as client:
        seen = []
        cursor = None
        for expected_length in [20, 20, 5]:
            path = '/api/conversations/' + session
            if cursor is not None:
                path += '?before_id=' + str(cursor)
            detail = client.get(path).json()
            assert len(detail['turns']) == expected_length
            assert detail['turn_count'] == 45
            seen = detail['turns'] + seen
            cursor = detail['next_before_id']
        assert cursor is None and len(seen) == 45
        assert [x['id'] for x in seen] == sorted({x['id'] for x in seen})
        assert seen[0]['question'] == '第一条'
        assert client.delete('/api/conversations/' + session).status_code == 200
        assert client.delete('/api/conversations/' + session).status_code == 404
        assert client.get('/api/conversations/' + session).status_code == 404
        assert client.get('/api/history').json() == [other]


def test_dashboard_api_applies_global_filters_and_validates_dates(tmp_path):
    data, history = tmp_path / 'sales.db', tmp_path / 'history.db'
    build_demo_database(data)
    with TestClient(create_app(data, history), base_url='http://localhost') as client:
        full = client.get('/api/dashboard').json()
        filtered = client.get('/api/dashboard', params={
            'start_date': '2025-01-01', 'end_date': '2025-06-30',
            'city': '上海', 'category': '数码电器'})
        assert filtered.status_code == 200
        result = filtered.json()
        assert result['revenue_cents'] <= full['revenue_cents']
        assert result['orders'] <= full['orders']
        assert result['filters']['city'] == '上海'
        assert result['filters']['category'] == '数码电器'
        assert result['filters']['start_date'] == '2025-01-01'
        assert result['filters']['end_date'] == '2025-06-30'
        assert client.get('/api/dashboard', params={
            'start_date': '2025-06-30', 'end_date': '2025-01-01'}).status_code == 400


def test_dashboard_export_returns_filtered_xlsx(tmp_path):
    from io import BytesIO
    from openpyxl import load_workbook
    data, history = tmp_path / 'sales.db', tmp_path / 'history.db'
    build_demo_database(data)
    with TestClient(create_app(data, history), base_url='http://127.0.0.1') as client:
        response=client.get('/api/dashboard/export',params={
            'dimension':'product','start_date':'2025-01-01','end_date':'2025-12-31'})
        assert response.status_code==200
        assert response.headers['content-type'].startswith(
            'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        workbook=load_workbook(BytesIO(response.content),data_only=True)
        rows=list(workbook.active.values)
        assert rows[0]==('商品','商品类目','有效订单','售出件数','销售收入（元）')
        assert len(rows)>1
        workbook.close()


def test_dashboard_api_rejects_non_local_host(tmp_path):
    data, history = tmp_path / 'sales.db', tmp_path / 'history.db'
    with TestClient(create_app(data, history), base_url='http://attacker.example') as client:
        response = client.get('/api/dashboard')
        assert response.status_code == 403
