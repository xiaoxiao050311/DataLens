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


def test_conversation_group_crud(tmp_path):
    path = '/api/conversation-groups'
    with TestClient(create_app(tmp_path / 'history.db'), base_url='http://localhost') as client:
        assert client.get(path).json() == {'items': []}
        for name in ('', ' \t '):
            response = client.post(path, json={'name': name})
            assert response.status_code == 400, response.text
            assert response.headers['Cache-Control'] == 'no-store'

        created = client.post(path, json={'name': '  销售  '})
        assert created.status_code == 201, created.text
        sales = created.json()['group']
        assert sales['name'] == '销售' and sales['conversation_count'] == 0
        assert sales['created_at'] == sales['updated_at']
        assert client.get(path).json() == {'items': [sales]}
        assert client.post(path, json={'name': '销售'}).status_code == 409
        other = client.post(path, json={'name': '库存'}).json()['group']

        target = f"{path}/{sales['id']}"
        assert client.patch(target, json={'name': '销售'}).status_code == 200
        assert client.patch(target, json={'name': ' 库存 '}).status_code == 409
        renamed = client.patch(target, json={'name': ' 月度销售 '})
        assert renamed.status_code == 200, renamed.text
        assert renamed.json()['group']['name'] == '月度销售'
        assert renamed.json()['group']['id'] == sales['id']
        assert renamed.json()['group']['created_at'] == sales['created_at']
        assert client.get(path).json()['items'] == sorted(
            [renamed.json()['group'], other], key=lambda group: (group['created_at'], group['id'])
        )
        assert client.patch(f'{path}/missing', json={'name': '不存在'}).status_code == 404
        assert client.delete(target).json() == {'deleted': True, 'unassigned_count': 0}
        assert client.get(path).json() == {'items': [other]}
        assert client.delete(target).status_code == 404


def test_new_session_group_and_renamed_title_survive_history_updates(tmp_path):
    source = create_source(tmp_path)
    store = HistoryStore(tmp_path / 'history.db')
    calls = []

    async def agent(question, **kwargs):
        calls.append(question)
        return {'messages': [{'role': 'assistant', 'content': [SimpleNamespace(type='text', text='已回答')]}]}

    with TestClient(create_app(store.path, agent_runner=agent), base_url='http://localhost') as client:
        group = client.post('/api/conversation-groups', json={'name': '电商'}).json()['group']
        assert post_query(client, source['id'], '无效归类', group_id='missing').status_code == 404
        assert not calls
        first = post_query(client, source['id'], '首轮', group_id=group['id']).json()
        session = first['session_id']
        path = f'/api/conversations/{session}'
        assert client.get(path).json()['group_id'] == group['id']
        assert post_query(client, source['id'], '不能改归类', session_id=session, group_id=group['id']).status_code == 400
        assert post_query(client, source['id'], '续问', session_id=session).status_code == 200
        revision, _ = store.context(session)
        assert client.patch(path, json={'title': '  '}).status_code == 400
        renamed = client.patch(path, json={'title': ' 自定义标题 '}).json()
        assert renamed['title'] == '自定义标题'
        assert store.context(session)[0] == revision
        assert client.delete(f"/api/history/{first['id']}").status_code == 200
        detail = client.get(path).json()
        assert (detail['title'], detail['group_id'], detail['source_id']) == ('自定义标题', group['id'], source['id'])


def test_conversation_group_assignment_and_pinning_preserve_query_state(tmp_path):
    store = HistoryStore(tmp_path / 'history.db')
    source = create_source(tmp_path)
    groups = '/api/conversation-groups'
    original_updated_at = '2020-01-01 00:00:00'
    original_pinned_at = '2020-01-02 00:00:00'

    async def agent(question, **kwargs):
        assert kwargs['db_path'].parent.name == source['id']
        return {'messages': [{'role': 'assistant', 'content': [SimpleNamespace(type='text', text='已回答')]}]}

    with TestClient(create_app(store.path, agent_runner=agent), base_url='http://localhost') as client:
        first = post_query(client, source['id'], '首轮')
        second = post_query(client, source['id'], '独立会话')
        assert first.status_code == second.status_code == 200
        session = first.json()['session_id']
        another = second.json()['session_id']
        path = f'/api/conversations/{session}'
        with store.connect() as db:
            db.execute('UPDATE conversations SET updated_at=? WHERE id=?', (original_updated_at, session))
        revision, _ = store.context(session)

        sales = client.post(groups, json={'name': '销售'}).json()['group']
        stock = client.post(groups, json={'name': '库存'}).json()['group']
        assigned = client.patch(path, json={'group_id': sales['id'], 'pinned': True})
        assert assigned.status_code == 200, assigned.text
        assert assigned.json()['group_id'] == sales['id'] and assigned.json()['group_name'] == '销售'
        assert assigned.json()['pinned'] is True and assigned.json()['pinned_at']
        assert assigned.json()['source_deleted'] is False
        assert client.patch(f'/api/conversations/{another}', json={'group_id': sales['id']}).status_code == 200
        assert client.patch(f"{groups}/{sales['id']}", json={'name': '月度销售'}).json()['group']['conversation_count'] == 2

        with store.connect() as db:
            db.execute('UPDATE conversations SET pinned_at=? WHERE id=?', (original_pinned_at, session))
        repinned = client.patch(path, json={'pinned': True}).json()
        assert repinned['pinned_at'] == original_pinned_at and repinned['group_name'] == '月度销售'
        moved = client.patch(path, json={'group_id': stock['id']}).json()
        assert moved['group_id'] == stock['id'] and moved['group_name'] == '库存'
        assert moved['pinned'] is True and moved['pinned_at'] == original_pinned_at
        summaries = client.get('/api/conversations').json()
        assert [row['session_id'] for row in summaries] == [another, session]
        assert moved == summaries[1]
        assert client.patch(path, json={'group_id': 'missing', 'pinned': False}).status_code == 404
        assert client.get('/api/conversations').json() == summaries
        assert client.patch('/api/conversations/missing', json={'pinned': True}).status_code == 404

        unassigned = client.patch(path, json={'group_id': None}).json()
        assert unassigned['group_id'] is None and unassigned['group_name'] is None
        assert unassigned['pinned_at'] == original_pinned_at
        assert client.patch(path, json={'group_id': stock['id']}).status_code == 200
        unpinned = client.patch(path, json={'pinned': False}).json()
        assert unpinned['pinned'] is False and unpinned['pinned_at'] is None
        assert unpinned['group_id'] == stock['id'] and unpinned['updated_at'] == original_updated_at
        assert unpinned['source_id'] == source['id'] and unpinned['source_name'] == source['name']
        assert client.patch(path, json={'group_id': '  '}).json()['group_id'] is None
        assert store.context(session)[0] == revision

        followup = post_query(client, source['id'], '继续分析', session_id=session)
        assert followup.status_code == 200, followup.text
        detail = client.get(path).json()
        assert detail['turns'] == [first.json(), followup.json()]
        assert detail['source_id'] == source['id'] and detail['source_name'] == source['name']


def test_conversation_group_counts_and_deletions_persist_across_restarts(tmp_path):
    store = HistoryStore(tmp_path / 'history.db')
    groups = '/api/conversation-groups'
    sessions = '/api/conversations'
    store.initialize()
    saved = [store.append(None, None, name, '回答', [], [], source_id='a' * 32, source_name='数据源')
             for name in ('保留会话', '删除会话', '删除最后一轮')]
    retained, deleted, last_turn = [row['session_id'] for row in saved]

    with TestClient(create_app(store.path), base_url='http://localhost') as client:
        group_id = client.post(groups, json={'name': '同一分组'}).json()['group']['id']
        for session in (retained, deleted, last_turn):
            assert client.patch(f'{sessions}/{session}', json={'group_id': group_id, 'pinned': True}).status_code == 200
        with store.connect() as db:
            db.execute('INSERT INTO conversations(id,title,source_id,source_name,group_id) VALUES(?,?,?,?,?)',
                       ('empty-session', '无问答', 'a' * 32, '数据源', group_id))
        assert client.get(groups).json()['items'][0]['conversation_count'] == 3
        assert len(client.get(sessions).json()) == 3

    with TestClient(create_app(store.path), base_url='http://localhost') as client:
        detail = client.get(f'{sessions}/{retained}').json()
        assert detail['pinned'] is True and detail['pinned_at']
        assert detail['group_id'] == group_id and detail['group_name'] == '同一分组'
        assert client.get(groups).json()['items'][0]['conversation_count'] == 3
        assert client.delete(f'{sessions}/{deleted}').status_code == 200
        assert client.get(groups).json()['items'][0]['conversation_count'] == 2
        assert client.delete(f"/api/history/{saved[2]['id']}").status_code == 200
        assert client.get(f'{sessions}/{last_turn}').status_code == 404
        assert client.get(groups).json()['items'][0]['conversation_count'] == 1
        assert client.delete(f'{groups}/{group_id}').json() == {'deleted': True, 'unassigned_count': 2}

    with TestClient(create_app(store.path), base_url='http://localhost') as client:
        assert client.get(groups).json() == {'items': []}
        assert client.get(f'{sessions}/{deleted}').status_code == 404
        assert client.get(f'{sessions}/{retained}').json() == {**detail, 'group_id': None, 'group_name': None}
        assert client.get('/api/history').json() == [saved[0]]


def test_legacy_conversations_migrate_and_accept_group_metadata(tmp_path):
    history = tmp_path / 'history.db'
    source_id = 'c' * 32
    with closing(sqlite3.connect(history)) as db, db:
        db.execute("""CREATE TABLE conversations (
            id TEXT PRIMARY KEY, title TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT (datetime('now')),
            updated_at TEXT NOT NULL DEFAULT (datetime('now')),
            revision INTEGER NOT NULL DEFAULT 0,
            source_id TEXT NOT NULL, source_name TEXT NOT NULL)""")
        db.execute('INSERT INTO conversations(id,title,revision,source_id,source_name) VALUES(?,?,1,?,?)',
                   ('legacy-session', '旧会话', source_id, '原始数据源'))
        db.execute("""CREATE TABLE query_history (
            id INTEGER PRIMARY KEY, created_at TEXT NOT NULL DEFAULT (datetime('now')),
            question TEXT NOT NULL, answer TEXT NOT NULL, sql_json TEXT NOT NULL,
            query_results_json TEXT NOT NULL DEFAULT '[]', run_stats_json TEXT NOT NULL DEFAULT '{}',
            conversation_id TEXT)""")
        db.execute('INSERT INTO query_history(question,answer,sql_json,conversation_id) VALUES(?,?,?,?)',
                   ('旧问题', '旧答案', '[]', 'legacy-session'))

    path = '/api/conversations/legacy-session'
    with TestClient(create_app(history), base_url='http://localhost') as client:
        summary, = client.get('/api/conversations').json()
        detail = client.get(path).json()
        for item in (summary, detail):
            assert item['source_id'] == source_id and item['source_name'] == '原始数据源'
            assert item['pinned'] is False and item['pinned_at'] is None
            assert item['group_id'] is None and item['group_name'] is None
        assert detail['turns'][0]['question'] == '旧问题'
        group_id = client.post('/api/conversation-groups', json={'name': '历史分组'}).json()['group']['id']
        updated = client.patch(path, json={'pinned': True, 'group_id': group_id})
        assert updated.status_code == 200, updated.text
        assert updated.json()['source_id'] == source_id
        assert updated.json()['pinned'] is True and updated.json()['group_name'] == '历史分组'


def test_conversation_metadata_routes_reject_cross_origin_and_unsafe_request_formats(tmp_path):
    with TestClient(create_app(tmp_path / 'history.db'), base_url='http://localhost') as client:
        groups = '/api/conversation-groups'
        session = '/api/conversations/missing'
        invalid_name = 'private input ' * 10
        cases = [
            (client.get(groups, headers={'Origin': 'https://foreign.example'}), 403),
            (client.delete(f'{groups}/missing', headers={'Origin': 'https://foreign.example'}), 403),
            (client.patch(session, content='{"pinned":true}', headers={'Content-Type': 'text/plain'}), 415),
            (client.patch(f'{groups}/missing', content='{"name":"test"}'), 415),
            (client.post(groups, json={'name': invalid_name}), 422),
            (client.patch(f'{groups}/missing', json={'name': invalid_name}), 422),
            (client.patch(session, json={'group_id': invalid_name}), 422),
            (client.patch(session, json={}), 400),
            (client.patch(session, json={'pinned': None}), 400),
        ]
        for response, status in cases:
            assert response.status_code == status, response.text
            assert response.headers['Cache-Control'] == 'no-store'
            assert set(response.json()) == {'detail'}
            assert 'private' not in response.text
            if status == 422:
                assert response.json()['detail'] == '会话请求格式不正确，请检查输入。'


@pytest.mark.parametrize(('method', 'path', 'kwargs', 'location'), [
    ('GET', '/api/conversations/abc?before_id=0', {}, ['query', 'before_id']),
    ('POST', '/api/conversations/abc/turns/1/ai-tables/1/xlsx',
     {'json': {'rows': []}}, ['body', 'rows']),
])
def test_existing_conversation_routes_keep_structured_validation_errors(tmp_path, method, path, kwargs, location):
    with TestClient(create_app(tmp_path / 'history.db'), base_url='http://localhost') as client:
        response = client.request(method, path, **kwargs)

    assert response.status_code == 422, response.text
    assert response.headers['Cache-Control'] == 'no-store'
    detail = response.json()['detail']
    assert isinstance(detail, list)
    assert [error['loc'] for error in detail] == [location]


@pytest.mark.parametrize(('error', 'status'), [
    (sqlite3.OperationalError('database is locked: private details'), 503),
    (sqlite3.OperationalError('private database details'), 500),
    (OSError('private file details'), 500),
])
def test_conversation_group_errors_hide_storage_details(tmp_path, monkeypatch, error, status):
    def fail(*args):
        raise error

    monkeypatch.setattr(HistoryStore, 'list_groups', fail, raising=False)
    with TestClient(create_app(tmp_path / 'history.db'), base_url='http://localhost') as client:
        response = client.get('/api/conversation-groups')
        assert response.status_code == status, response.text
        assert response.headers['Cache-Control'] == 'no-store'
        assert 'private' not in response.text
