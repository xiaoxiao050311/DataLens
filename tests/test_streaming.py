"""Offline protocol, trace, persistence, and cancellation tests for V1.6."""
import asyncio
import json
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

import httpx
import uvicorn
from fastapi.testclient import TestClient

from sql_agent.execution import ExecutionTrace, GenerationStopped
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


if __name__ == '__main__':
    unittest.main()
