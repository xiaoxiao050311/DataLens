"""Local AI SQL confirmation UI. All generation requests are intercepted."""
import asyncio
import os
import shutil
import socket
import tempfile
import threading
import time
from pathlib import Path

from playwright.sync_api import expect, sync_playwright
import uvicorn

os.environ.update({
    'LLM_PROVIDER': 'openai', 'OPENAI_MODEL': 'unused-fixture', 'OPENAI_API_KEY': '',
    'OPENAI_BASE_URL': 'http://127.0.0.1:1/v1', 'PYTHON_DOTENV_DISABLED': '1',
})
from datalens.evaluation.datasets import EvaluationDatasetStore
from datalens.sources import SourceStore
from datalens.web import create_app

QUERY = ("SELECT label, amount, product, region, period FROM metrics ORDER BY amount")
QUESTION = '按金额列出指标明细'


async def never_called(*args, **kwargs):
    raise AssertionError('This test must not call any model')


def exercise(page, base, width, height):
    # Open the actual editor before shrinking into the existing collection's narrow breakpoint.
    page.set_viewport_size({'width':max(width,390),'height':max(height,650)})
    page.goto(base + '/evaluation')
    expect(page.locator('#eval-dataset-rows')).to_contain_text('预览测试集')
    page.locator('#eval-view-datasets').click()
    page.locator('#eval-dataset-rows').get_by_role('button',name='管理题目',exact=True).click()
    page.locator('#eval-manage-dialog .case-option').get_by_role('button',name='编辑',exact=True).click()
    editor=page.locator('#eval-case-dialog')
    expect(editor).to_be_visible()
    page.set_viewport_size({'width':width,'height':height})
    page.wait_for_function(
        """([w, h]) => {
            const el = document.getElementById('eval-case-dialog');
            if (!el) return false;
            const r = el.getBoundingClientRect();
            return window.innerWidth === w
                && window.innerHeight === h
                && r.width <= w
                && r.height <= h
                && r.left >= 0
                && r.top >= 0
                && r.right <= w
                && r.bottom <= h;
        }""",
        arg=[width, height],
    )
    editor_before=editor.bounding_box()
    start=page.locator('#eval-case-suggest')
    popup=page.get_by_role('dialog',name='确认生成参考答案',exact=True)
    cancel=popup.get_by_role('button',name='取消',exact=True)
    confirm=popup.get_by_role('button',name='确认生成',exact=True)
    assert editor.locator('#eval-case-question').input_value()==QUESTION
    calls=[]

    def mock_request(route):
        assert route.request.method=='POST'
        body=route.request.post_data_json
        assert body['question']==QUESTION and body['case_id'] and body['draft_id']
        calls.append(route.request.method)
        checks=[{'label':'金额','sql':'SELECT amount FROM metrics','status':'success',
                 'expected_result':{'columns':['amount'],'rows':[[1]]}}]
        route.fulfill(json={'checks':checks,'preview':{'checks':checks,'ready':True,
                       'preview_id':'a'*32,'expected_result':checks[0]['expected_result']},'model':'fixture-model'})

    page.route('**/api/evaluation/datasets/*/cases/suggest-sql',mock_request)

    def open_confirm():
        start.click()
        expect(popup).to_be_visible()
        expect(cancel).to_be_focused()
        expect(confirm).to_be_in_viewport(ratio=1)
        expect(popup).to_contain_text('Token')
        rect=popup.bounding_box()
        assert abs(rect['x']+rect['width']/2-width/2)<=1,(width,rect)
        assert abs(rect['y']+rect['height']/2-height/2)<=1,(height,rect)
        assert min(rect['x'],rect['y'],width-rect['x']-rect['width'],height-rect['y']-rect['height'])>=12
        assert all(abs(editor.bounding_box()[k]-editor_before[k])<=1 for k in editor_before)
        assert not calls,calls

    for how in ('button','escape','background'):
        open_confirm()
        if how=='button':
            if width==1440:
                page.wait_for_timeout(2100)
                expect(popup).to_be_visible()
            cancel.click()
        elif how=='escape':
            page.keyboard.press('Escape')
        else:
            page.mouse.click(4,4)
        expect(popup).to_have_count(0)
        expect(editor).to_be_visible()
        expect(start).to_be_focused()
        expect(editor.locator('#eval-case-question')).to_have_value(QUESTION)
        expect(editor.locator('#eval-case-sql')).to_have_value(QUERY)
        assert not calls,calls

    open_confirm()
    confirm.dblclick()
    expect(popup).to_have_count(0)
    expect(editor).to_be_visible()
    expect(editor.locator('#eval-case-sql')).to_have_value('SELECT amount FROM metrics')
    assert calls==['POST'],calls
    assert editor.locator('#eval-case-question').input_value()==QUESTION

    # A real second click can focus the control beneath the dismissed dialog.
    # Check the automatic return separately with exactly one confirmation click.
    calls.clear()
    open_confirm()
    confirm.click()
    expect(popup).to_have_count(0)
    expect(start).to_be_focused()
    expect(start).to_have_text('AI 生成参考答案')
    assert calls==['POST'],calls
    print(width,height,'all dismissals were free of requests; double confirmation returned one simulated SQL',flush=True)


def main():
    old=Path.cwd()
    with tempfile.TemporaryDirectory(prefix='datalens-case-layout-') as tmp:
        root=Path(tmp)
        os.chdir(root)
        source_store=SourceStore(root/'sources')
        records='label,amount,product,region,period\n'+''.join(f'M-{i},{i},product-{i},North,2026-01\n' for i in range(1,17))
        source=source_store.import_file('metrics.csv',records.encode('utf-8'),name='临时指标')
        dataset_store=EvaluationDatasetStore(root/'evaluation_sets',source_store)
        dataset=dataset_store.create(source['id'],'预览测试集')
        prepared=dataset_store.preview(dataset['id'],QUESTION,QUERY)
        dataset_store.confirm_case(dataset['id'],prepared['preview_id'],confirmed=True,business_reviewed=True)
        app=create_app(root/'history.db',agent_runner=never_called)

        @app.middleware('http')
        async def slow_reference_preview(request, call_next):
            if request.url.path.endswith('/cases/preview'):
                await asyncio.sleep(.42)
            return await call_next(request)

        with socket.socket() as sock:
            sock.bind(('127.0.0.1',0))
            port=sock.getsockname()[1]
        server=uvicorn.Server(uvicorn.Config(app,host='127.0.0.1',port=port,log_level='warning'))
        thread=threading.Thread(target=server.run,daemon=True)
        thread.start()
        try:
            for _ in range(100):
                if server.started:
                    break
                time.sleep(.05)
            assert server.started
            with sync_playwright() as pw:
                chrome=os.getenv('DATALENS_CHROMIUM') or shutil.which('google-chrome')
                args={'executable_path':chrome} if chrome else {}
                browser=pw.chromium.launch(headless=True,**args)
                for width,height in [(1440,900),(390,650),(320,360)]:
                    page=browser.new_page(reduced_motion='reduce')
                    page.set_default_timeout(7500)
                    exercise(page,f'http://127.0.0.1:{port}',width,height)
                    page.close()
                browser.close()
            print('AI SQL confirmation passed across desktop and two narrow Chrome viewports.')
        finally:
            server.should_exit=True
            thread.join(timeout=5)
            os.chdir(old)


if __name__=='__main__':
    main()
