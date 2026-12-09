import importlib.util
import sqlite3
import sys
from contextlib import closing
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from uvicorn.importer import import_from_string

from sql_agent import history as history_module
from sql_agent import web
from sql_agent.history import HistoryStore, LEGACY_SOURCE_ID, LEGACY_SOURCE_NAME, SessionChanged
from sql_agent.sources import SourceStore
from sql_agent.web import create_app


def create_source(tmp_path, filename='metrics.csv', data=b'city,value\nA,10\nB,20\n'):
    return SourceStore(tmp_path / 'sources').import_file(filename, data, '测试数据源')


def post_query(client, source_id, question, *, session_id=None, **extra):
    payload = {'question': question, 'source_id': source_id, **extra}
    if session_id is not None:
        payload['session_id'] = session_id
    return client.post('/api/query', json=payload)


def test_default_web_app_is_initialized_only_on_first_access(monkeypatch):
    def unexpected_history(*args, **kwargs):
        pytest.fail('Import must not construct the default history store')

    monkeypatch.setattr(history_module, 'HistoryStore', unexpected_history)
    spec = web.__spec__
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    assert module._default_app is None

    sentinel = object()
    calls = []

    def create():
        calls.append(True)
        return sentinel

    monkeypatch.setattr(module, 'create_app', create)
    assert module.app is sentinel
    assert getattr(module, 'app') is sentinel
    assert import_from_string('sql_agent.web:app') is sentinel
    from sql_agent.web import app
    assert app is sentinel
    assert len(calls) == 1


@pytest.mark.parametrize('endpoint', ['/api/query', '/api/query/stream'])
def test_locked_history_during_query_preparation_returns_503(tmp_path, monkeypatch, endpoint):
    history = HistoryStore(tmp_path / 'history.db')
    source = create_source(tmp_path)
    calls = []

    async def agent(question, **kwargs):
        calls.append(question)
        return {'messages': [{'role': 'assistant', 'content': [SimpleNamespace(type='text', text='已回答')]}]}

    monkeypatch.setattr(web, 'HistoryStore', lambda path: HistoryStore(path, timeout=0.05))
    with TestClient(create_app(history.path, agent_runner=agent), base_url='http://localhost') as client:
        initial = post_query(client, source['id'], '首轮')
        assert initial.status_code == 200, initial.text
        session_id = initial.json()['session_id']
        before = history.sessions(), history.recent(), history.context(session_id)

        with closing(sqlite3.connect(history.path)) as blocker:
            blocker.execute('BEGIN EXCLUSIVE')
            response = client.post(endpoint, json={'question': '追问', 'session_id': session_id})
        assert response.status_code == 503, response.text
        assert response.headers['Cache-Control'] == 'no-store'
        assert response.json() == {'detail': '历史记录数据库暂时繁忙，请稍后重试。'}
        assert calls == ['首轮']
        assert (history.sessions(), history.recent(), history.context(session_id)) == before


@pytest.mark.parametrize(('existing_session', 'lock'), [
    (False, 'BEGIN IMMEDIATE'), (True, 'BEGIN IMMEDIATE'), (True, 'BEGIN'),
])
def test_locked_history_during_query_save_rolls_back(tmp_path, monkeypatch, existing_session, lock):
    history = HistoryStore(tmp_path / 'history.db')
    source = create_source(tmp_path)
    calls = []

    async def agent(question, **kwargs):
        calls.append(question)
        return {'messages': [{'role': 'assistant', 'content': [SimpleNamespace(type='text', text='已回答')]}]}

    monkeypatch.setattr(web, 'HistoryStore', lambda path: HistoryStore(path, timeout=0.05))
    with TestClient(create_app(history.path, agent_runner=agent), base_url='http://localhost') as client:
        initial = post_query(client, source['id'], '首轮')
        assert initial.status_code == 200, initial.text
        session_id = initial.json()['session_id']
        before = history.sessions(), history.recent(), history.context(session_id)
        with closing(sqlite3.connect(history.path)) as blocker:
            blocker.execute(lock)
            blocker.execute('SELECT * FROM conversations').fetchall()
            response = post_query(client, source['id'], '等待写入',
                                  session_id=session_id if existing_session else None)
        assert response.status_code == 503, response.text
        assert response.json() == {'detail': '历史记录数据库暂时繁忙，本次回答未能保存，请稍后重试。'}
        assert calls == ['首轮', '等待写入']
        assert (history.sessions(), history.recent(), history.context(session_id)) == before


@pytest.mark.parametrize(('endpoint', 'method', 'code', 'status', 'detail'), [
    ('/api/query', 'context', None, 503, '历史记录数据库暂时繁忙，请稍后重试。'),
    ('/api/query', 'append', None, 503, '历史记录数据库暂时繁忙，本次回答未能保存，请稍后重试。'),
    ('/api/query', 'context', sqlite3.SQLITE_LOCKED, 500, '无法读取查询历史，请检查本地数据库后重试。'),
    ('/api/query', 'append', sqlite3.SQLITE_READONLY, 500, '无法保存查询历史，本次回答未能保存，请检查本地数据库后重试。'),
    ('/api/query/stream', 'context', sqlite3.SQLITE_LOCKED, 500, '无法读取查询历史，请检查本地数据库后重试。'),
])
def test_query_maps_sqlite_errors_without_exposing_database_details(
    tmp_path, monkeypatch, endpoint, method, code, status, detail,
):
    async def agent(question, **kwargs):
        return {'messages': [{'role': 'assistant', 'content': [SimpleNamespace(type='text', text='已回答')]}]}

    def fail(*args, **kwargs):
        error = sqlite3.OperationalError('database is locked: private details')
        if code is not None:
            error.sqlite_errorcode = code
        raise error

    source = create_source(tmp_path)
    monkeypatch.setattr(HistoryStore, method, fail)
    with TestClient(create_app(tmp_path / 'history.db', agent_runner=agent), base_url='http://localhost') as client:
        response = client.post(endpoint, json={'question': '查询', 'source_id': source['id']})
        assert response.status_code == status, response.text
        assert response.headers['Cache-Control'] == 'no-store'
        assert response.json() == {'detail': detail}
        assert client.get('/api/history').json() == []
        assert client.get('/api/conversations').json() == []


def test_query_requires_explicit_source_and_history_persists(tmp_path):
    history = tmp_path / 'history.db'
    calls = []

    async def agent(question, **kwargs):
        calls.append(kwargs)
        assert kwargs['db_path'].is_file()
        return {
            'messages': [{'role': 'assistant', 'content': [SimpleNamespace(type='text', text='有 2 条记录')]}],
            'executed_sql': ['SELECT COUNT(*) FROM metrics'],
            'query_results': [{'sql': 'SELECT COUNT(*) FROM metrics', 'status': 'success',
                'columns': ['count'], 'rows': [[2]], 'truncated': False,
                'duration_ms': 2.0, 'error': None}],
        }

    with TestClient(create_app(history, agent_runner=agent), base_url='http://localhost') as client:
        assert client.get('/api/dashboard').status_code == 404
        assert client.get('/api/dashboard/export').status_code == 404
        assert client.get('/api/sources').json() == []
        missing = client.post('/api/query', json={'question': '分析数据'})
        assert missing.status_code == 400
        assert '导入并选择' in missing.json()['detail']
        assert calls == []

        imported = client.post('/api/sources/import?filename=metrics.csv',
                               content=b'city,value\nA,10\nB,20\n',
                               headers={'Content-Type': 'application/octet-stream'})
        assert imported.status_code == 201, imported.text
        source_id = imported.json()['id']
        result = post_query(client, source_id, '统计记录数')
        assert result.status_code == 200, result.text
        assert result.json()['sql'] == ['SELECT COUNT(*) FROM metrics']
        trace = result.json()['query_results'][0]
        assert trace['columns'] == ['count'] and trace['rows'] == [[2]]
        assert trace['status'] == 'success' and trace['duration_ms'] == 2.0
        assert client.post('/api/query', json={'question': '   ', 'source_id': source_id}).status_code == 400
        assert calls[-1]['db_path'].name == 'data.db'

    assert not (tmp_path / 'data' / 'ecommerce.db').exists()
    with TestClient(create_app(history, agent_runner=agent), base_url='http://localhost') as client:
        saved = client.get('/api/history').json()
        assert saved[0]['question'] == '统计记录数'
        assert saved[0]['answer'] == '有 2 条记录'
        assert saved[0]['sql'] == ['SELECT COUNT(*) FROM metrics']
        assert saved[0]['query_results'] == [trace]
        assert client.get('/api/sources').json()[0]['id'] == source_id


def test_failed_model_request_does_not_leak_details_or_create_success_history(tmp_path):
    history = tmp_path / 'history.db'
    source = create_source(tmp_path)

    async def agent(question, **kwargs):
        raise ValueError('secret-token-from-provider')

    with TestClient(create_app(history, agent_runner=agent), base_url='http://localhost') as client:
        result = post_query(client, source['id'], '测试')
        assert result.status_code == 502
        assert 'secret-token-from-provider' not in result.text
        assert client.get('/api/history').json() == []


def test_delete_history_removes_only_selected_record_and_persists(tmp_path):
    history = tmp_path / 'history.db'
    source = create_source(tmp_path)

    async def agent(question, **kwargs):
        return {'messages': [{'role': 'assistant', 'content': [SimpleNamespace(type='text', text='完成')]}],
                'executed_sql': ['SELECT 1']}

    with TestClient(create_app(history, agent_runner=agent), base_url='http://localhost') as client:
        post_query(client, source['id'], '第一条')
        post_query(client, source['id'], '第二条')
        entries = client.get('/api/history').json()
        removed_id = entries[0]['id']
        assert client.delete(f'/api/history/{removed_id}').status_code == 200
        assert client.delete(f'/api/history/{removed_id}').status_code == 404
        assert [row['question'] for row in client.get('/api/history').json()] == ['第一条']
        assert client.get('/api/dashboard').status_code == 404
        assert client.get('/api/dashboard/export').status_code == 404

    with TestClient(create_app(history, agent_runner=agent), base_url='http://localhost') as client:
        assert [row['question'] for row in client.get('/api/history').json()] == ['第一条']


def test_existing_history_is_migrated_and_legacy_session_is_read_only(tmp_path):
    history = tmp_path / 'history.db'
    with sqlite3.connect(history) as db:
        db.execute("""CREATE TABLE query_history (
            id INTEGER PRIMARY KEY, created_at TEXT NOT NULL DEFAULT (datetime('now')),
            question TEXT NOT NULL, answer TEXT NOT NULL, sql_json TEXT NOT NULL)""")
        db.execute('INSERT INTO query_history(question,answer,sql_json) VALUES(?,?,?)',
                   ('旧问题', '旧答案', '["SELECT 1"]'))

    async def agent(question, **kwargs):
        raise AssertionError('Legacy demo sessions must not call the model')

    with TestClient(create_app(history, agent_runner=agent), base_url='http://localhost') as client:
        legacy = client.get('/api/history').json()[0]
        sessions = client.get('/api/conversations').json()
        assert legacy['question'] == '旧问题'
        assert legacy['sql'] == ['SELECT 1']
        assert legacy['query_results'] == []
        assert len(sessions) == 1
        assert sessions[0]['source_id'] == LEGACY_SOURCE_ID
        assert sessions[0]['source_name'] == LEGACY_SOURCE_NAME
        assert client.get('/api/conversations/' + legacy['session_id']).json()['turns'] == [legacy]
        response = client.post('/api/query', json={'question': '继续分析', 'session_id': legacy['session_id']})
        assert response.status_code == 410
        assert '历史内容仍可查看' in response.json()['detail']

    with TestClient(create_app(history, agent_runner=agent), base_url='http://localhost') as client:
        assert client.get('/api/history').json()[0] == legacy


def test_query_history_keeps_failed_attempt_separate_from_success(tmp_path):
    history = tmp_path / 'history.db'
    source = create_source(tmp_path)
    failure = {'sql': 'SELECT bad FROM metrics', 'status': 'error',
               'columns': [], 'rows': [], 'truncated': False, 'duration_ms': 1.2,
               'error': 'no such column: bad'}
    success = {'sql': 'SELECT 1 AS value', 'status': 'success',
               'columns': ['value'], 'rows': [[1]], 'truncated': False,
               'duration_ms': 0.8, 'error': None}

    async def agent(question, **kwargs):
        return {'messages': [{'role': 'assistant', 'content': [SimpleNamespace(type='text', text='完成')]}],
                'executed_sql': [failure['sql'], success['sql']], 'query_results': [failure, success]}

    with TestClient(create_app(history, agent_runner=agent), base_url='http://localhost') as client:
        response = post_query(client, source['id'], '测试')
        assert response.status_code == 200
        assert response.json()['query_results'] == [failure, success]
        assert client.get('/api/history').json()[0]['query_results'] == [failure, success]


def test_conversation_followups_are_isolated_and_restore_after_restart(tmp_path):
    history = tmp_path / 'history.db'
    source = create_source(tmp_path)
    calls = []
    trace = {'sql': 'SELECT city FROM metrics', 'status': 'success',
             'columns': ['city'], 'rows': [['A']], 'truncated': False,
             'duration_ms': 1.0, 'error': None}

    async def agent(question, **kwargs):
        calls.append((question, kwargs['conversation_history']))
        return {'messages': [{'role': 'assistant', 'content': [SimpleNamespace(type='text', text=f'回答：{question}')]}],
                'executed_sql': [trace['sql']], 'query_results': [trace]}

    with TestClient(create_app(history, agent_runner=agent), base_url='http://localhost') as client:
        first = post_query(client, source['id'], '哪个分组最高？').json()
        session = first['session_id']
        assert calls[-1][1] == []
        reply = post_query(client, source['id'], '这个分组的记录数呢？', session_id=session).json()
        assert reply['session_id'] == session
        prior = calls[-1][1]
        assert prior[0] == {'role': 'user', 'content': first['question']}
        assert first['answer'] in prior[1]['content']
        assert prior[1]['role'] == 'assistant'
        assert first['query_results'] == reply['query_results']
        unrelated = post_query(client, source['id'], '另一项统计').json()
        assert unrelated['session_id'] != session and calls[-1][1] == []
        assert client.get('/api/conversations').json()[0]['session_id'] == unrelated['session_id']
        assert client.get('/api/conversations/unknown').status_code == 404
        assert client.post('/api/query', json={'session_id': 'unknown', 'question': '测试'}).status_code == 404
        assert len(calls) == 3

    with TestClient(create_app(history, agent_runner=agent), base_url='http://localhost') as client:
        assert len(client.get('/api/conversations').json()) == 2
        detail = client.get(f'/api/conversations/{session}').json()
        assert detail['turn_count'] == 2
        assert detail['turns'] == [first, reply]
        post_query(client, source['id'], '再按月份统计', session_id=session)
        assert [m['content'] for m in calls[-1][1] if m['role'] == 'user'] == [first['question'], reply['question']]
        assert all(m['role'] in ('user', 'assistant') for m in calls[-1][1])


def test_conversation_context_is_bounded_and_failure_does_not_save_turn(tmp_path):
    history = tmp_path / 'history.db'
    source = create_source(tmp_path)
    calls = []

    async def agent(question, **kwargs):
        calls.append(kwargs['conversation_history'])
        if question == '失败':
            raise ValueError('provider error')
        return {'messages': [{'role': 'assistant', 'content': [SimpleNamespace(type='text', text='答' * 5000)]}]}

    with TestClient(create_app(history, agent_runner=agent), base_url='http://localhost') as client:
        assert post_query(client, source['id'], '失败').status_code == 502
        assert client.get('/api/conversations').json() == []
        session = post_query(client, source['id'], '问题0').json()['session_id']
        for i in range(1, 6):
            assert post_query(client, source['id'], f'问题{i}', session_id=session).status_code == 200
        assert [m['content'] for m in calls[-1] if m['role'] == 'user'] == ['问题1', '问题2', '问题3', '问题4']
        assert len(calls[-1]) == 8
        assert all(len(m['content']) <= 2000 for m in calls[-1])
        assert post_query(client, source['id'], '失败', session_id=session).status_code == 502
        detail = client.get(f'/api/conversations/{session}').json()
        assert detail['turn_count'] == 6 and len(detail['turns']) == 6
        for turn in detail['turns']:
            assert client.delete(f"/api/history/{turn['id']}").status_code == 200
        assert client.get('/api/conversations').json() == []
        assert client.get(f'/api/conversations/{session}').status_code == 404


def test_legacy_rows_become_independent_read_only_sessions_on_upgrade(tmp_path):
    history = tmp_path / 'history.db'
    with sqlite3.connect(history) as db:
        db.execute("""CREATE TABLE query_history (
            id INTEGER PRIMARY KEY, created_at TEXT NOT NULL DEFAULT (datetime('now')),
            question TEXT NOT NULL, answer TEXT NOT NULL, sql_json TEXT NOT NULL,
            query_results_json TEXT NOT NULL DEFAULT '[]')""")
        db.execute('INSERT INTO query_history(question,answer,sql_json) VALUES(?,?,?)',
                   ('旧问题', '旧答案', '["SELECT 1"]'))
    with TestClient(create_app(history), base_url='http://localhost') as client:
        sessions = client.get('/api/conversations').json()
        assert len(sessions) == 1 and sessions[0]['title'] == '旧问题'
        entry = client.get('/api/history').json()[0]
        assert entry['session_id'] == sessions[0]['session_id'] and entry['question'] == '旧问题'
        assert sessions[0]['source_id'] == LEGACY_SOURCE_ID
        assert sessions[0]['source_name'] == LEGACY_SOURCE_NAME
        assert client.get('/api/conversations/' + entry['session_id']).json()['turns'] == [entry]
        assert entry['sql'] == ['SELECT 1']
    with TestClient(create_app(history), base_url='http://localhost') as client:
        assert client.get('/api/history').json()[0] == entry


def test_concurrent_update_rejects_stale_context(tmp_path):
    store = HistoryStore(tmp_path / 'history.db')
    store.initialize()
    source_id = 'a' * 32
    session = store.append(None, None, 'first', 'answer', [], [],
                           source_id=source_id, source_name='测试数据源')['session_id']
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
    history = tmp_path / 'history.db'
    store = HistoryStore(history)
    store.initialize()
    source_id = 'b' * 32
    first = store.append(None, None, '第一条', '回答', [], [],
                         source_id=source_id, source_name='测试数据源')
    session = first['session_id']
    for i in range(2, 46):
        revision, _ = store.context(session)
        store.append(session, revision, f'问题{i}', '回答', [], [])
    other = store.append(None, None, '独立会话', '回答', [], [],
                         source_id=source_id, source_name='测试数据源')
    with TestClient(create_app(history), base_url='http://localhost') as client:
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


def test_private_api_error_responses_are_not_cacheable(tmp_path):
    with TestClient(create_app(tmp_path / 'history.db'), base_url='http://localhost') as client:
        cases = [
            client.get('/api/sources', headers={'Origin': 'https://foreign.example'}),
            client.get('/api/history', headers={'Host': 'foreign.example'}),
            client.get('/api/conversations/missing'),
            client.post('/api/query', json={}),
            client.put('/api/model-catalog/provider', json={}),
        ]
        assert [r.status_code for r in cases] == [403, 403, 404, 422, 422]
        assert all(r.headers.get('cache-control') == 'no-store' for r in cases)
