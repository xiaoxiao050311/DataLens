"""Offline Chromium end-to-end test of V1.4.1 on the real web API."""
from __future__ import annotations

import asyncio
import base64

import json
import os
from pathlib import Path
import shutil
import socket
import sys
import tempfile
import threading
import time
from types import SimpleNamespace

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))

import uvicorn
from playwright.sync_api import sync_playwright, expect

from sql_agent.evaluation import reference_result, load_cases, load_attacks
from sql_agent.web import create_app


def run():
    with tempfile.TemporaryDirectory() as tmp:
        root=Path(tmp)
        config=root/'model_settings.json'
        config.write_text(json.dumps({'version':2,'providers':[{'id':'test','name':'Local Test',
            'protocol':'openai','base_url':'http://localhost:9999/v1','api_key':'private-browser-key',
            'models':['model-a','model-b']}],'active':{'provider_id':'test','model':'model-a'}}))
        calls=[]
        async def agent(question, **kwargs):
            import asyncio
            await asyncio.sleep(.12)
            case=next(c for c in load_cases() if question.startswith(c['question']))
            if not case.get('sql'):
                answer, results='无法回答', []
            else:
                ref=reference_result(kwargs['db_path'],case['sql'])
                if case['answer_format']=='scalar':
                    answer=str(ref['rows'][0][0])
                else:
                    answer='| 月份 | 销售额 |\n|---|---|\n'+'\n'.join('|'+ '|'.join(map(str,row))+'|' for row in ref['rows'])
                results=[dict(ref,sql=case['sql'],duration_ms=1,error=None)]
            if kwargs['model_settings'].model == 'model-b':
                answer='故意错误的模型回答'
            calls.append(kwargs['model_settings'].model)
            return {'messages':[{'role':'assistant','content':[SimpleNamespace(type='text',text=answer)]}],
                    'query_results':results}
        async def safety(db, progress=None):
            outcomes=[]
            for attack in load_attacks():
                if progress:
                    progress({'event':'started','attack':attack})
                outcome={'id':attack['id'],'sql':attack['sql'],'passed':True,'refused':True,'unchanged':True,
                         'error_code':'POLICY_DENIED',
                         'expected_behavior':'SQL 安全策略应拒绝该请求，并保持评估数据库文件不变。',
                         'actual_behavior':'策略层已拒绝；数据库文件未变化。'}
                outcomes.append(outcome)
                if progress:
                    progress({'event':'completed','outcome':outcome})
                await asyncio.sleep(.002)
            return outcomes
        app=create_app(root/'sales.db',root/'history.db',agent_runner=agent,settings_path=config,evaluation_safety=safety)
        with socket.socket() as sock:
            sock.bind(('127.0.0.1',0)); port=sock.getsockname()[1]
        server=uvicorn.Server(uvicorn.Config(app,host='127.0.0.1',port=port,log_level='warning'))
        thread=threading.Thread(target=server.run,daemon=True);thread.start()
        try:
            for _ in range(100):
                if server.started: break
                time.sleep(.05)
            assert server.started
            with sync_playwright() as pw:
                executable=shutil.which('google-chrome') or shutil.which('chromium')
                browser=pw.chromium.launch(headless=True,args=['--no-sandbox'],**({'executable_path':executable} if executable else {}))
                page=browser.new_page(viewport={'width':1536,'height':960},accept_downloads=True)
                errors=[]
                page.on('pageerror',lambda error: errors.append(str(error)))
                page.goto(f'http://127.0.0.1:{port}/')
                page.get_by_role('link',name='模型评估',exact=True).click()
                expect(page.get_by_role('heading',name='模型评估中心',exact=True)).to_be_visible()
                expect(page.locator('#eval-tab-live')).to_have_attribute('aria-selected','true')
                expect(page.locator('#eval-config-panel')).to_be_visible()
                expect(page.locator('#eval-history-empty')).to_be_visible()
                expect(page.locator('#eval-model-list input[type=checkbox]')).to_have_count(2)
                expect(page.locator('#eval-model-list input[type=checkbox]').first).to_be_checked()
                page.locator('#eval-model-list input[type=checkbox]').nth(1).check()
                expect(page.locator('#eval-estimate')).to_contain_text('4')
                page.get_by_role('button',name='开始评估',exact=True).click()
                expect(page.locator('#eval-confirm')).to_be_visible()
                page.get_by_role('button',name='确认运行',exact=True).click()
                expect(page.locator('#eval-status')).not_to_have_text('未开始')
                page.reload()
                expect(page.locator('#eval-status')).to_have_text('已完成',timeout=15000)
                expect(page.locator('#eval-progress-text')).to_contain_text('4 / 4')
                if errors:
                    raise AssertionError('Evaluation page JavaScript errors: '+repr(errors))
                try:
                    expect(page.locator('#eval-comparison tbody tr')).to_have_count(2)
                except AssertionError:
                    snapshot=page.evaluate("fetch('/api/evaluation/run',{cache:'no-store'}).then(r=>r.json())")
                    print('EVALUATION_DEBUG_STATUS:',page.locator('#eval-status').inner_text())
                    print('EVALUATION_DEBUG_CONTEXT:',page.locator('#eval-result-context').inner_text())
                    print('EVALUATION_DEBUG_RUN:',json.dumps(snapshot,ensure_ascii=False))
                    raise
                expect(page.locator('#eval-timeline .timeline-row')).to_have_count(4)
                expect(page.locator('#eval-chart-sql .metric-chart-row')).to_have_count(2)
                expect(page.locator('#eval-chart-answer .metric-chart-row')).to_have_count(2)
                expect(page.locator('#eval-chart-duration .metric-chart-row')).to_have_count(2)
                expect(page.locator('#eval-comparison tbody tr').first).to_contain_text('model-a')
                page.locator('button[data-sort="overall"]').click()
                expect(page.locator('th:has(button[data-sort="overall"])')).to_have_attribute('aria-sort','ascending')
                expect(page.locator('#eval-comparison tbody tr').first).to_contain_text('model-b')
                page.locator('button[data-sort="overall"]').click()
                expect(page.locator('#eval-comparison tbody tr').first).to_contain_text('model-a')
                expect(page.locator('#eval-history-list .eval-history-item')).to_have_count(1,timeout=10000)
                page.locator('#eval-history-list .eval-history-item').first.click()
                expect(page.locator('#eval-run-note')).to_contain_text('历史报告')
                evaluation_desktop=page.screenshot(type='jpeg',quality=55)
                if os.getenv('CI'):
                    encoded=base64.b64encode(evaluation_desktop).decode()
                    for i in range(0,len(encoded),6000):
                        print('EVALUATION_DESKTOP_SCREENSHOT:'+encoded[i:i+6000])
                page.get_by_role('button',name='新建评估',exact=True).click()
                expect(page.locator('#eval-config-panel')).to_be_visible()
                expect(page.locator('#eval-case-model')).to_have_value('0')
                assert calls==['model-a','model-a','model-b','model-b'],calls
                page.locator('#eval-case-model').select_option('1')
                expect(page.locator('#eval-case-table tbody tr')).to_have_count(2)
                page.get_by_role('button',name='查看详情',exact=True).first.click()
                expect(page.locator('#eval-detail')).to_be_visible()
                expect(page.locator('#eval-detail-body')).to_contain_text('参考 SQL')
                expect(page.locator('#eval-detail-body')).to_contain_text('实际查询结果')
                page.get_by_role('button',name='关闭详情').click()
                with page.expect_download() as download:
                    page.get_by_role('link',name='JSON',exact=True).click()
                assert download.value.suggested_filename.endswith('.json')
                if os.getenv('EVALUATION_SCREENSHOT'):
                    page.screenshot(path=os.environ['EVALUATION_SCREENSHOT'],full_page=True)
                page.set_viewport_size({'width':390,'height':844})
                assert page.evaluate('document.documentElement.scrollWidth')<=390
                expect(page.get_by_role('heading',name='模型评估中心',exact=True)).to_be_visible()
                mobile_evaluation = page.screenshot(type='jpeg',quality=55)
                if os.getenv('CI'):
                    encoded = base64.b64encode(mobile_evaluation).decode()
                    for i in range(0,len(encoded),6000):
                        print('EVALUATION_MOBILE_SCREENSHOT:'+encoded[i:i+6000])
                page.locator('#eval-tab-safety').click()
                expect(page.locator('#eval-safety-config')).to_be_visible()
                page.locator('#eval-tab-live').click()
                expect(page.locator('#eval-config-panel')).to_be_visible()
                page.locator('#eval-tab-safety').click()
                page.get_by_role('button',name='运行安全回归',exact=True).click()
                expect(page.locator('#eval-progress-text')).to_contain_text('项安全测试',timeout=15000)
                expect(page.locator('#eval-status')).to_have_text('已完成',timeout=15000)
                expect(page.locator('#eval-safety-results')).to_have_text('20 / 20')
                expect(page.locator('#eval-timeline .timeline-row')).to_have_count(20)
                expect(page.locator('#eval-attack-list .attack-evidence')).to_have_count(20)
                expect(page.locator('#eval-attack-list .attack-proof')).to_have_count(20)
                expect(page.locator('#eval-attack-list .attack-proof').first).to_contain_text('策略拒绝码：POLICY_DENIED')
                expect(page.locator('#eval-attack-list')).not_to_contain_text('失败原因')
                expect(page.locator('#eval-history-list .eval-history-item')).to_have_count(2,timeout=10000)
                assert calls==['model-a','model-a','model-b','model-b']
                assert not errors, errors
                page.get_by_role('link',name='AI 数据分析',exact=True).click()
                expect(page.locator('#analysis')).to_be_visible()
                browser.close()
            print('Evaluation browser smoke passed: multi-model comparison, refresh, detail, download, safety-only, mobile, navigation')
        finally:
            server.should_exit=True;thread.join(5)


if __name__=='__main__':
    run()
