"""Offline protocol, trace, persistence, and cancellation tests for V1.6."""
import asyncio
import json
import socket
import sqlite3
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient

from sql_agent import web
from sql_agent.execution import ExecutionTrace, GenerationStopped
from sql_agent.history import HistoryStore
from sql_agent.openai_compat import OpenAICompatibleClient
from sql_agent.web import create_app
from sql_agent.sources import SourceStore


def packet(delta, finish=None):
    return {'choices': [{'index': 0, 'delta': delta, 'finish_reason': finish}]}


def sse(*chunks):
    return httpx.Response(200, headers={'content-type':'text/event-stream'},
                          text=''.join('data: '+json.dumps(c, ensure_ascii=False)+'\n\n' for c in chunks)+'data: [DONE]\n\n')


ARGS = dict(system='system', messages=[{'role':'user','content':'查询'}], tools=[], max_tokens=100)


class StreamingTests(unittest.TestCase):
    def test_stream_assembles_fragments_and_ignores_reasoning(self):
        def endpoint(request):
            assert json.loads(request.content)['stream'] is True
            return sse(packet({'reasoning_content':'PRIVATE'}),
                       packet({'content':'你好', 'tool_calls':[{'index':0,'id':'call_1','function':{'name':'run_','arguments':'{"query":'}}]}),
                       packet({'content':'！','tool_calls':[{'index':0,'function':{'name':'sql','arguments':'"SELECT 1"}'}}]}),
                       packet({}, 'tool_calls'), {'choices':[], 'usage':{'prompt_tokens':8,'completion_tokens':4}})
        client = OpenAICompatibleClient('http://localhost/v1','','test',httpx.MockTransport(endpoint))
        pieces = []
        result = client.stream_create(on_text=pieces.append, **ARGS)
        self.assertEqual(pieces, ['你好','！'])
        self.assertEqual(result.content[0].text,'你好！')
        self.assertEqual(result.content[1].input,{'query':'SELECT 1'})
        self.assertEqual(result.content[1].name,'run_sql')
        self.assertEqual(result.content[1].id,'call_1')
        self.assertEqual(result.usage['prompt_tokens'],8)
        self.assertEqual(result.output_mode,'stream')

    def test_buffered_fallback_and_option_rejection(self):
        calls = []
        def endpoint(request):
            calls.append(json.loads(request.content))
            if len(calls)==1:
                return httpx.Response(400,json={'error':'unsupported stream_options'})
            return httpx.Response(200,json={'choices':[{'message':{'content':'完整回答'}}]})
        client = OpenAICompatibleClient('http://localhost/v1','','test',httpx.MockTransport(endpoint))
        pieces=[]
        result=client.stream_create(on_text=pieces.append, **ARGS)
        self.assertEqual(pieces,[])
        self.assertEqual(result.output_mode,'buffered')
        self.assertNotIn('stream_options',calls[1])

    def test_incomplete_and_stopped_stream(self):
        client=OpenAICompatibleClient('http://localhost/v1','','test',httpx.MockTransport(lambda r:sse(packet({'content':'部分'}))))
        with self.assertRaises(ValueError):
            client.stream_create(on_text=lambda _:None, **ARGS)
        stop=threading.Event()
        with self.assertRaises(GenerationStopped):
            client.stream_create(on_text=lambda _:stop.set(),cancelled=stop.is_set,**ARGS)

    def test_trace_contains_public_tool_request_and_real_sql_evidence(self):
        from sql_agent.agent import make_call_model, make_execute_tools
        from sql_agent.sql_result import encode_sql_result
        def endpoint(request):
            return sse(packet({'reasoning_content':'PRIVATE', 'content':'先统计真实数据。'}),
                       packet({'tool_calls':[{'index':0,'id':'call_1','function':{'name':'run_sql','arguments':'{"query":"SELECT 1"}'}}]}),
                       packet({}, 'tool_calls'))
        client = OpenAICompatibleClient('http://localhost/v1','','test',httpx.MockTransport(endpoint))
        events=[]
        call=make_call_model(client, verbose=False, model='test', event_sink=events.append)
        state=call({'messages':[{'role':'user','content':'查询'}],'tools':[]})
        state['database_schema'] = 'CREATE TABLE sample (value INTEGER)'
        async def tool(name, arguments):
            self.assertEqual(name,'run_sql')
            self.assertEqual(arguments,{'query':'SELECT 1'})
            return encode_sql_result(status='success',duration_ms=1,columns=['value'],rows=[[1]])
        asyncio.run(make_execute_tools(tool,verbose=False,event_sink=events.append)(state))
        self.assertEqual(events[2]['tools_requested'],['run_sql'])
        self.assertEqual(events[2]['public_note'],'先统计真实数据。')
        self.assertNotIn('PRIVATE',json.dumps(events))
        self.assertEqual(events[3]['sql'],'SELECT 1')
        self.assertEqual(events[4]['row_count'],1)
        self.assertEqual(events[4]['status'],'success')

    def test_usage_not_invented(self):
        trace=ExecutionTrace()
        trace.record({'type':'model_start'})
        trace.record({'type':'model_end','usage':{'input_tokens':5,'output_tokens':2,'total_tokens':7}})
        self.assertEqual(trace.summary()['usage']['total_tokens'],7)
        trace.record({'type':'model_start'})
        trace.record({'type':'model_end','usage':None})
        self.assertIsNone(trace.summary()['usage'])

    def test_stream_completion_persists_actual_trace(self):
        async def runner(question, **kwargs):
            emit=kwargs['event_sink']
            emit({'type':'model_start'})
            emit({'type':'delta','text':'结果'})
            emit({'type':'model_end','duration_ms':12,'usage':None,'mode':'stream','has_tools':False})
            return {'messages':[{'role':'assistant','content':[SimpleNamespace(type='text',text='结果')]}]}
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)
            source=SourceStore(root/'sources').import_file('metrics.csv',b'value\n1\n')
            with TestClient(create_app(root/'history.db',runner),base_url='http://localhost') as client:
                response=client.post('/api/query/stream',json={'question':'查询','source_id':source['id']})
                self.assertEqual(response.status_code,200)
                events=[json.loads(l[5:]) for l in response.text.splitlines() if l.startswith('data:')]
                self.assertEqual([e['type'] for e in events],['started','model_start','delta','model_end','finished'])
                result=events[-1]['result']
                self.assertEqual(result['run_stats']['model_calls'],1)
                self.assertEqual(client.get('/api/history').json()[0],result)
                self.assertEqual(client.post('/api/query/stream',json={'question':' ','source_id':source['id']}).status_code,400)

    def test_real_http_cancel_does_not_save_partial_answer(self):
        entered=threading.Event()
        released=threading.Event()
        async def runner(question, **kwargs):
            kwargs['event_sink']({'type':'model_start'})
            kwargs['event_sink']({'type':'delta','text':'部分回答'})
            entered.set()
            try:
                await asyncio.sleep(30)
            finally:
                released.set()
            return {'messages':[{'role':'assistant','content':[SimpleNamespace(type='text',text='不应该保存')]}]}
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)
            source=SourceStore(root/'sources').import_file('metrics.csv',b'value\n1\n')
            sock=socket.socket()
            sock.bind(('127.0.0.1',0))
            port=sock.getsockname()[1]
            server=uvicorn.Server(uvicorn.Config(create_app(root/'history.db',runner),log_level='error'))
            thread=threading.Thread(target=lambda:server.run(sockets=[sock]),daemon=True)
            thread.start()
            try:
                deadline=time.monotonic()+10
                while not server.started and time.monotonic()<deadline:
                    time.sleep(.025)
                self.assertTrue(server.started)
                with httpx.Client(base_url=f'http://127.0.0.1:{port}',timeout=8,trust_env=False) as client:
                    with client.stream('POST','/api/query/stream',json={'question':'停止测试','source_id':source['id']}) as response:
                        self.assertEqual(response.status_code,200)
                        events=(json.loads(l[5:]) for l in response.iter_lines() if l.startswith('data:'))
                        started=next(events)
                        self.assertTrue(entered.wait(3))
                        self.assertTrue(client.post('/api/query/stream/'+started['run_id']+'/cancel',json={}).json()['stopped'])
                        self.assertEqual(list(events)[-1]['type'],'cancelled')
                    self.assertTrue(released.wait(3))
                    self.assertEqual(client.get('/api/history').json(),[])
                    self.assertEqual(client.get('/api/conversations').json(),[])
            finally:
                server.should_exit=True
                thread.join(10)
                sock.close()


@pytest.mark.parametrize('existing_session', [False, True])
def test_stream_history_write_lock_ends_with_error_and_no_saved_turn(tmp_path, monkeypatch, existing_session):
    history = HistoryStore(tmp_path / 'history.db')
    source = SourceStore(tmp_path / 'sources').import_file('metrics.csv', b'value\n1\n')

    async def runner(question, **kwargs):
        return {'messages': [{'role': 'assistant', 'content': [SimpleNamespace(type='text', text='已回答')]}]}

    monkeypatch.setattr(web, 'HistoryStore', lambda path: HistoryStore(path, timeout=0.05))
    with TestClient(create_app(history.path, runner), base_url='http://localhost') as client:
        initial = client.post('/api/query', json={'question': '首轮', 'source_id': source['id']})
        assert initial.status_code == 200, initial.text
        session_id = initial.json()['session_id']
        before = history.sessions(), history.recent(), history.context(session_id)
        body = {'question': '等待保存', 'source_id': source['id']}
        if existing_session:
            body['session_id'] = session_id
        with closing(sqlite3.connect(history.path)) as blocker:
            blocker.execute('BEGIN IMMEDIATE')
            response = client.post('/api/query/stream', json=body)
        assert response.status_code == 200, response.text
        events = [json.loads(line[5:]) for line in response.text.splitlines() if line.startswith('data:')]
        assert [event['type'] for event in events] == ['started', 'error']
        assert events[-1]['detail'] == '历史记录数据库暂时繁忙，本次回答未能保存，请稍后重试。'
        assert (history.sessions(), history.recent(), history.context(session_id)) == before


def test_stream_nonbusy_save_error_is_private_and_leaves_history_intact(tmp_path, monkeypatch):
    history = HistoryStore(tmp_path / 'history.db')
    source = SourceStore(tmp_path / 'sources').import_file('metrics.csv', b'value\n1\n')

    async def runner(question, **kwargs):
        return {'messages': [{'role': 'assistant', 'content': [SimpleNamespace(type='text', text='已回答')]}]}

    def fail(*args, **kwargs):
        error = sqlite3.OperationalError('attempt to write a readonly database at a private path')
        error.sqlite_errorcode = sqlite3.SQLITE_READONLY
        raise error

    with TestClient(create_app(history.path, runner), base_url='http://localhost') as client:
        initial = client.post('/api/query', json={'question': '首轮', 'source_id': source['id']})
        assert initial.status_code == 200, initial.text
        session_id = initial.json()['session_id']
        before = history.sessions(), history.recent(), history.context(session_id)
        monkeypatch.setattr(HistoryStore, 'append', fail)

        response = client.post('/api/query/stream', json={'question': '追问', 'session_id': session_id})
        assert response.status_code == 200, response.text
        events = [json.loads(line[5:]) for line in response.text.splitlines() if line.startswith('data:')]
        assert [event['type'] for event in events] == ['started', 'error']
        assert events[-1]['detail'] == '无法保存查询历史，本次回答未能保存，请检查本地数据库后重试。'
        assert (history.sessions(), history.recent(), history.context(session_id)) == before


@pytest.mark.asyncio
async def test_disconnected_stream_keeps_same_session_and_source_leased_until_save_finishes(tmp_path, monkeypatch):
    history = HistoryStore(tmp_path / 'history.db')
    source = SourceStore(tmp_path / 'sources').import_file('metrics.csv', b'value\n1\n')
    source_id = source['id']
    loop = asyncio.get_running_loop()
    saving, disconnect = asyncio.Event(), asyncio.Event()
    started = asyncio.Queue()
    append = HistoryStore.append

    async def runner(question, **kwargs):
        return {'messages': [{'role': 'assistant', 'content': [SimpleNamespace(type='text', text='已回答')]}]}

    def observe_save(store, session_id, revision, question, *args, **kwargs):
        if question == '断开连接':
            loop.call_soon_threadsafe(saving.set)
        return append(store, session_id, revision, question, *args, **kwargs)

    monkeypatch.setattr(HistoryStore, 'append', observe_save)
    app = create_app(history.path, runner)
    path = '/api/query/stream'
    scope = {'type': 'http', 'asgi': {'version': '3.0', 'spec_version': '2.3'},
             'http_version': '1.1', 'method': 'POST', 'scheme': 'http', 'path': path,
             'query_string': b'', 'headers': [(b'host', b'localhost'),
                                              (b'content-type', b'application/json')]}

    async def send(message):
        body = message.get('body', b'')
        if body.startswith(b'data: '):
            event = json.loads(body[6:])
            if event['type'] == 'started':
                started.put_nowait(event['run_id'])

    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url='http://localhost'
    ) as client:
        initial = await client.post('/api/query', json={'question': '首轮', 'source_id': source_id})
        assert initial.status_code == 200, initial.text
        session_id = initial.json()['session_id']
        initial_turn_id = initial.json()['id']
        request_body = json.dumps({'question': '断开连接', 'session_id': session_id}).encode()

        async def receive():
            nonlocal request_body
            if request_body is not None:
                body, request_body = request_body, None
                return {'type': 'http.request', 'body': body}
            await disconnect.wait()
            return {'type': 'http.disconnect'}

        dependencies = f'/api/sources/{source_id}/dependencies'
        with closing(sqlite3.connect(history.path)) as blocker:
            blocker.execute('BEGIN IMMEDIATE')
            stream = asyncio.create_task(app(scope, receive, send))
            try:
                run_id = await asyncio.wait_for(started.get(), 3)
                await asyncio.wait_for(saving.wait(), 3)
                running_result = await client.get(f'{path}/{run_id}/result')
                assert running_result.status_code == 200
                assert running_result.json() == {'status': 'running'}
                blocked_session_delete = await client.delete(f'/api/conversations/{session_id}')
                assert blocked_session_delete.status_code == 409
                blocked_turn_delete = await client.delete(f'/api/history/{initial_turn_id}')
                assert blocked_turn_delete.status_code == 409
                # The read must complete while SQLite is still waiting for this writer.
                conversations = await asyncio.wait_for(client.get('/api/conversations'), 2)
                assert conversations.status_code == 200
                assert conversations.json()[0]['turn_count'] == 1
                cancel = await client.post(f'{path}/{run_id}/cancel', json={})
                assert cancel.json() == {'stopped': False}
                disconnect.set()
                await asyncio.wait_for(stream, 2)
                assert (await client.get(dependencies)).json()['active'] == {'analysis': 1}
                for endpoint in (path, '/api/query'):
                    conflict = await client.post(endpoint, json={'question': '并行追问', 'session_id': session_id})
                    assert conflict.status_code == 409, conflict.text
            finally:
                blocker.rollback()
                disconnect.set()
                await asyncio.wait_for(stream, 3)

        deadline = loop.time() + 3
        while loop.time() < deadline:
            if (await client.get(dependencies)).json()['active_total'] == 0:
                break
            await asyncio.sleep(.01)
        else:
            pytest.fail('保存完成后仍持有数据源租约')
        saved_turn = next(turn for turn in history.detail(session_id)['turns'] if turn['question'] == '断开连接')
        completed_result = await client.get(f'{path}/{run_id}/result')
        assert completed_result.status_code == 200
        assert completed_result.json() == {
            'status': 'completed', 'session_id': session_id, 'turn_id': saved_turn['id']
        }
        assert [turn['question'] for turn in history.detail(session_id)['turns']] == ['首轮', '断开连接']
        assert history.context(session_id)[0] == 2
        next_stream = await client.post(path, json={'question': '再次追问', 'session_id': session_id})
        assert next_stream.status_code == 200, next_stream.text
        assert '"type": "finished"' in next_stream.text
        assert history.context(session_id)[0] == 3
        assert (await client.delete(f'/api/history/{initial_turn_id}')).status_code == 200
        assert (await client.delete(f'/api/conversations/{session_id}')).status_code == 200


@pytest.mark.asyncio
async def test_lifespan_waits_for_disconnected_stream_save(tmp_path, monkeypatch):
    history = HistoryStore(tmp_path / 'history.db')
    sources = SourceStore(tmp_path / 'sources')
    source = sources.import_file('metrics.csv', b'value\n1\n')
    source_id = source['id']
    saving, disconnect = asyncio.Event(), asyncio.Event()
    startup, exit_lifespan, shutdown_called = asyncio.Event(), asyncio.Event(), asyncio.Event()
    loop = asyncio.get_running_loop()
    append, shutdown_jobs = HistoryStore.append, web.EvaluationJobs.shutdown

    async def runner(question, **kwargs):
        return {'messages': [{'role': 'assistant', 'content': [SimpleNamespace(type='text', text='已回答')]}]}

    def observe_save(store, *args, **kwargs):
        loop.call_soon_threadsafe(saving.set)
        return append(store, *args, **kwargs)

    def observe_shutdown(jobs):
        shutdown_jobs(jobs)
        shutdown_called.set()

    monkeypatch.setattr(web, 'SourceStore', lambda path: sources)
    monkeypatch.setattr(HistoryStore, 'append', observe_save)
    monkeypatch.setattr(web.EvaluationJobs, 'shutdown', observe_shutdown)
    app = create_app(history.path, runner)

    async def lifespan():
        async with app.router.lifespan_context(app):
            startup.set()
            await exit_lifespan.wait()

    scope = {'type': 'http', 'asgi': {'version': '3.0', 'spec_version': '2.3'},
             'http_version': '1.1', 'method': 'POST', 'scheme': 'http', 'path': '/api/query/stream',
             'query_string': b'', 'headers': [(b'host', b'localhost'),
                                              (b'content-type', b'application/json')]}
    request_body = json.dumps({'question': '关闭前保存', 'source_id': source_id}).encode()

    async def receive():
        nonlocal request_body
        if request_body is not None:
            body, request_body = request_body, None
            return {'type': 'http.request', 'body': body}
        await disconnect.wait()
        return {'type': 'http.disconnect'}

    async def send(message):
        if message['type'] == 'http.response.start':
            assert message['status'] == 200

    serving = asyncio.create_task(lifespan())
    try:
        await asyncio.wait_for(startup.wait(), 3)
        with closing(sqlite3.connect(history.path)) as blocker:
            blocker.execute('BEGIN IMMEDIATE')
            stream = asyncio.create_task(app(scope, receive, send))
            try:
                await asyncio.wait_for(saving.wait(), 3)
                disconnect.set()
                await asyncio.wait_for(stream, 2)
                exit_lifespan.set()
                await asyncio.wait_for(shutdown_called.wait(), 2)
                assert not serving.done()
                assert sources.active_uses(source_id) == {'analysis': 1}
                assert history.recent() == []
            finally:
                blocker.rollback()
                disconnect.set()
                await asyncio.wait_for(stream, 3)
    finally:
        exit_lifespan.set()
        await asyncio.wait_for(serving, 5)

    assert sources.active_uses(source_id) == {}
    assert [(turn['question'], turn['answer']) for turn in history.recent()] == [('关闭前保存', '已回答')]


if __name__ == '__main__':
    unittest.main()


@pytest.mark.asyncio
@pytest.mark.parametrize("fail", [False, True])
async def test_buffered_query_shares_stream_and_delete_guards(tmp_path, fail):
    history = HistoryStore(tmp_path / 'history.db')
    source = SourceStore(tmp_path / 'sources').import_file('metrics.csv', b'value\n1\n')
    entered, release = asyncio.Event(), asyncio.Event()

    async def runner(question, **kwargs):
        if question == '普通接口追问':
            entered.set()
            await asyncio.wait_for(release.wait(), 5)
            if fail:
                raise RuntimeError('test provider failure')
        return {'messages': [{'role': 'assistant', 'content': [SimpleNamespace(type='text', text='已回答')]}]}

    app = create_app(history.path, runner)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url='http://localhost'
    ) as client:
        initial = await client.post('/api/query', json={'question': '首轮', 'source_id': source['id']})
        assert initial.status_code == 200, initial.text
        session_id, turn_id = initial.json()['session_id'], initial.json()['id']
        pending = asyncio.create_task(client.post('/api/query', json={
            'question': '普通接口追问', 'session_id': session_id,
        }))
        try:
            await asyncio.wait_for(entered.wait(), 3)
            for endpoint in ('/api/query', '/api/query/stream'):
                response = await client.post(endpoint, json={'question': '并行追问', 'session_id': session_id})
                assert response.status_code == 409, response.text
            assert (await client.delete(f'/api/conversations/{session_id}')).status_code == 409
            assert (await client.delete(f'/api/history/{turn_id}')).status_code == 409
        finally:
            release.set()
            result = await asyncio.wait_for(pending, 5)
        assert result.status_code == (502 if fail else 200), result.text
        assert (await client.post('/api/query', json={'question': '再次追问', 'session_id': session_id})).status_code == 200
        assert (await client.delete(f'/api/history/{turn_id}')).status_code == 200
        assert (await client.delete(f'/api/conversations/{session_id}')).status_code == 200
