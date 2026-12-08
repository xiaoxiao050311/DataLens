"""Exercise the real browser + FastAPI/SQLite with a deterministic model stub."""
import base64
import io
import asyncio
import os
import shutil
import socket
import sqlite3
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import uvicorn
from openpyxl import load_workbook
from io import BytesIO
from playwright.sync_api import sync_playwright, expect
from sql_agent.history import HistoryStore
from sql_agent.ecommerce import build_demo_database
from sql_agent.web import create_app


def fixture_answer(question, path):
    base = """FROM orders o JOIN order_items i ON i.order_id=o.id
        JOIN customers c ON c.id=o.customer_id WHERE o.status IN ('paid','shipped','completed')"""
    if '月' in question:
        sql = "SELECT substr(o.ordered_at,1,7) AS month, SUM(i.quantity*i.unit_price_cents)/100.0 AS revenue_cny, COUNT(DISTINCT o.id) AS order_count " + base + " AND c.city='广州' GROUP BY month ORDER BY month"
        answer = '下面是广州的月度销售趋势。'
    else:
        sql = "SELECT c.city, SUM(i.quantity*i.unit_price_cents)/100.0 AS revenue_cny " + base + " GROUP BY c.city ORDER BY revenue_cny DESC LIMIT 3"
        answer = '广州销售额最高，为 ¥124,281.00。'
        if question == '哪个城市的销售额最高？':
            answer += '\n\n| 月份 | **客单价** | 环比变化 |\n|---|---|---|\n| 2025-02 | ¥500.61 | +20.8% |'
    with sqlite3.connect(f'{path.resolve().as_uri()}?mode=ro', uri=True) as db:
        cur = db.execute(sql)
        columns = [x[0] for x in cur.description]
        rows = [list(row) for row in cur.fetchall()]
    return answer, [sql], [{'sql':sql,'status':'success','columns':columns,'rows':rows,
                            'truncated':False,'duration_ms':1.4,'error':None}]


def run():
    os.environ['LLM_PROVIDER']='openai'
    os.environ['OPENAI_MODEL']=''
    os.environ['OPENAI_API_KEY']=''
    with tempfile.TemporaryDirectory() as temp:
        data, history = Path(temp)/'sales.db', Path(temp)/'history.db'
        build_demo_database(data)
        store = HistoryStore(history)
        store.initialize()

        def add(session, question):
            revision, _ = store.context(session)
            return store.append(session, revision, question, *fixture_answer(question, data))

        city = add(None,'哪个城市的销售额最高？')['session_id']
        add(city, '这个城市每个月的销售额是多少？')
        for q in ['年度销售趋势','商品分类排行','客单价分析']:
            add(None,q)
        calls = []
        chosen_models = []
        async def runner(question, **kwargs):
            calls.append(kwargs['conversation_history'])
            chosen_models.append(kwargs['model_settings'].model)
            a, sql, results = fixture_answer(question, data)
            a = '## 分析结论\n' + a + '\n### 依据\n数据库实际结果。'
            emit = kwargs['event_sink']
            emit({'type':'model_start'})
            emit({'type':'tool_start','tool':'run_sql','sql':sql[0]})
            emit({'type':'tool_end','tool':'run_sql','status':'success','duration_ms':1.4,'row_count':len(results[0]['rows'])})
            emit({'type':'delta','text':a[:5]})
            await asyncio.sleep(10 if question == '停止生成测试' else 0.6)
            emit({'type':'delta','text':a[5:]})
            emit({'type':'model_end','mode':'stream','duration_ms':600,'usage':None,'has_tools':False})
            return {'messages':[{'role':'assistant','content':[SimpleNamespace(type='text',text=a)]}],
                    'executed_sql':sql,'query_results':results}

        # Model configuration exercises the actual storage API and UI; the provider
        # probe is deterministic to keep CI offline and free of real credentials.
        def probe(settings):
            assert settings.model == 'demo-custom-model'
            assert settings.api_key == 'fake-browser-test-key'
            return {'ok': True, 'tool_call_supported': True}
        def discover(settings):
            assert settings.base_url == 'http://127.0.0.1:3425/v1'
            assert settings.api_key == 'fake-browser-test-key'
            return ['demo-custom-model','demo-second-model','demo-third-model']
        app = create_app(data, history, runner, model_tester=probe, model_discoverer=discover)
        with socket.socket() as sock:
            sock.bind(('127.0.0.1',0))
            port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port, log_level='warning'))
        thread = threading.Thread(target=server.run,daemon=True)
        thread.start()
        try:
            for _ in range(100):
                if server.started: break
                time.sleep(.05)
            assert server.started
            with sync_playwright() as pw:
                args = {'headless':True, 'args':['--no-sandbox']}
                if shutil.which('google-chrome'):
                    args['executable_path'] = shutil.which('google-chrome')
                browser = pw.chromium.launch(**args)
                page = browser.new_page(viewport={'width':1536,'height':1024})
                errors = []
                page.on('pageerror',lambda error: errors.append(str(error)))
                page.goto(f'http://127.0.0.1:{port}/#analysis')
                rail = page.locator('.app-rail').bounding_box()
                assert abs(rail['width'] - 68) < 1, rail
                assert page.evaluate("getComputedStyle(document.documentElement).getPropertyValue('--conversation-width').trim()") == '1100px'

                # Each page owns its main scroll; both navigation columns stay pinned.
                base_url = f'http://127.0.0.1:{port}'
                page.set_viewport_size({'width':1536,'height':600})
                for route in ('/settings','/sources','/evaluation'):
                    page.goto(base_url+route)
                    rail_locator = page.locator('.app-rail')
                    main_locator = page.locator('.eval-main')
                    context_locator = page.locator('.context-sidebar')
                    expect(rail_locator).to_be_visible()
                    main_locator.evaluate('(el) => el.scrollTop=el.scrollHeight')
                    page.wait_for_timeout(40)
                    pinned = rail_locator.bounding_box()
                    context_box = context_locator.bounding_box()
                    assert abs(pinned['y']) < 1, (route,pinned)
                    assert abs(context_box['y']) < 1, (route,context_box)
                    assert main_locator.evaluate('(el) => el.scrollTop > 0'), route
                page.set_viewport_size({'width':1536,'height':1024})
                page.goto(base_url+'/#analysis')
                expect(page.locator('.session-link')).to_have_count(4)
                # The primary rail and conversation sidebar stay pinned while chat content scrolls.
                desktop_rail = page.locator('.app-rail')
                desktop_sidebar = page.locator('#sidebar')
                chat_scroll = page.locator('#chat-scroll')
                chat_scroll.evaluate("""el => {
                    const filler = document.createElement('div');
                    filler.dataset.testScrollFiller = 'true';
                    filler.style.cssText = 'height:1200px;min-height:1200px;flex:none;pointer-events:none';
                    el.append(filler);
                    el.scrollTop = el.scrollHeight;
                }""")
                page.wait_for_timeout(40)
                assert chat_scroll.evaluate('(el) => el.scrollHeight > el.clientHeight')
                assert chat_scroll.evaluate('(el) => el.scrollTop > 0')
                assert abs(desktop_rail.bounding_box()['y']) < 1
                assert abs(desktop_sidebar.bounding_box()['y']) < 1
                chat_scroll.evaluate("""el => {
                    el.querySelector('[data-test-scroll-filler]')?.remove();
                    el.scrollTop = 0;
                }""")
                page.get_by_role('button',name='选择模型',exact=True).click()
                expect(page.locator('#model-menu')).to_be_visible()
                page.get_by_role('link',name='配置自定义模型',exact=True).click()
                expect(page.get_by_role('heading',name='系统设置',exact=True)).to_be_visible()
                expect(page.get_by_role('heading',name='模型与供应商',exact=True)).to_be_visible()
                expect(page.locator('#model-provider')).to_be_enabled()
                page.get_by_role('button',name='添加供应商',exact=True).click()
                page.locator('#provider-name').fill('Local Lab')
                page.locator('#model-provider').select_option('openai')
                page.locator('#model-base-url').fill('http://127.0.0.1:3425/v1')
                page.locator('#model-api-key').fill('fake-browser-test-key')
                expect(page.locator('#model-api-key')).to_have_attribute('type','password')
                page.get_by_role('button',name='显示 API Key').click()
                expect(page.locator('#model-api-key')).to_have_attribute('type','text')
                page.get_by_role('button',name='隐藏 API Key').click()
                page.get_by_role('button',name='获取模型列表',exact=True).click()
                expect(page.get_by_role('checkbox',name='导入 demo-custom-model',exact=True)).to_be_visible()
                page.get_by_role('checkbox',name='导入 demo-custom-model',exact=True).check()
                page.get_by_role('checkbox',name='导入 demo-second-model',exact=True).check()
                page.get_by_role('button',name='导入所选模型（2）',exact=True).click()
                expect(page.locator('#model-id')).to_have_value('demo-custom-model\ndemo-second-model')
                page.get_by_role('button',name='测试首个模型',exact=True).click()
                expect(page.locator('#model-settings-feedback')).to_contain_text('连接成功')
                page.get_by_role('button',name='保存供应商',exact=True).click()
                expect(page.locator('#model-settings-feedback')).to_contain_text('供应商已保存')
                expect(page.locator('#model-api-key')).to_have_value('')
                expect(page.locator('#keep-model-key')).to_be_checked()
                page.get_by_role('button',name='添加供应商',exact=True).click()
                page.locator('#provider-name').fill('Cloud Lab')
                page.locator('#model-base-url').fill('https://example.test/v1')
                page.locator('#model-api-key').fill('fake-cloud-key')
                page.locator('#model-id').fill('cloud-a, cloud-b')
                page.get_by_role('button',name='保存供应商',exact=True).click()
                expect(page.locator('#model-settings-feedback')).to_contain_text('供应商已保存')
                expect(page.locator('.provider-item')).to_have_count(2)
                page.locator('#default-provider-select').select_option(label='Cloud Lab')
                page.locator('#default-model-select').select_option('cloud-b')
                page.locator('#activate-default-model').click()
                expect(page.locator('#default-model-current')).to_have_text('Cloud Lab · cloud-b')
                expect(page.locator('#configured-model-list .configured-model-row')).to_have_count(2)
                expect(page.locator('#batch-model-editor')).to_be_hidden()
                expect(page.locator('#provider-count')).to_have_text('2')
                assert page.locator('#model-settings-form').evaluate("(el) => getComputedStyle(el).borderTopWidth") == '0px'
                page.get_by_role('button',name='移除模型 cloud-b',exact=True).click()
                expect(page.locator('#configured-model-list .configured-model-row')).to_have_count(1)
                expect(page.locator('#settings-save-status')).to_have_text('有未保存的修改')
                page.get_by_role('button',name='批量编辑',exact=True).click()
                expect(page.locator('#model-id')).to_be_visible()
                page.locator('#model-id').fill('cloud-a, cloud-b')
                expect(page.locator('#configured-model-list .configured-model-row')).to_have_count(2)
                page.get_by_role('button',name='收起批量编辑',exact=True).click()
                page.get_by_role('button',name='保存供应商',exact=True).click()
                expect(page.locator('#model-settings-feedback')).to_contain_text('供应商已保存')
                expect(page.locator('#batch-model-editor')).to_be_hidden()
                expect(page.locator('#settings-save-status')).to_have_text('保存后即生效，无需重启')
                # At a desktop viewport, both configuration sections fit side by
                # side and the first two models are in view without body scrolling.
                connection = page.locator('.connection-section').bounding_box()
                models_section = page.locator('.models-section').bounding_box()
                content_box = page.locator('.settings-content').bounding_box()
                model_list = page.locator('#configured-model-list').bounding_box()
                assert abs(connection['y'] - models_section['y']) < 2, (connection, models_section)
                assert models_section['x'] > connection['x'] + connection['width']
                assert model_list['y'] + model_list['height'] < content_box['y'] + content_box['height'], (model_list, content_box)
                print('Wide settings QA: API connection and model list displayed side by side')

                print('Settings UI QA: grouped sections, model rows, removal and batch editing, dirty status')
                screenshot = page.screenshot(type='jpeg',quality=55)
                if os.getenv('CI'):
                    encoded = base64.b64encode(screenshot).decode()
                    for i in range(0, len(encoded), 6000):
                        print('SETTINGS_UI_DESKTOP_SCREENSHOT:' + encoded[i:i+6000])
                page.get_by_role('link',name='AI 对话分析',exact=True).click()
                expect(page.locator('#analysis')).to_be_visible()
                page.get_by_role('button',name='选择模型',exact=True).click()
                expect(page.locator('.model-menu-group')).to_have_count(2)
                expect(page.get_by_role('button',name='Local Lab：demo-custom-model',exact=True)).to_be_visible()
                expect(page.get_by_role('button',name='Cloud Lab：cloud-b',exact=True)).to_be_visible()
                screenshot=page.screenshot(type='jpeg',quality=55)
                if os.getenv('CI'):
                    encoded=base64.b64encode(screenshot).decode()
                    for i in range(0,len(encoded),6000):
                        print('CATALOG_PICKER_SCREENSHOT:'+encoded[i:i+6000])
                page.get_by_role('button',name='Local Lab：demo-custom-model',exact=True).click()
                expect(page.locator('#current-model-name')).to_have_text('demo-custom-model')
                page.reload()
                expect(page.locator('#current-model-name')).to_have_text('demo-custom-model')
                expect(page.locator('.session-link')).to_have_count(4)
                print('Model catalogue QA: bulk import, two provider groups, masked keys, saved selection persists')
                page.get_by_role('button', name='哪个城市的销售额最高？', exact=True).click()
                expect(page.locator('.chat-turn')).to_have_count(2)
                expect(page.locator('.query-chart-card')).to_have_count(3)
                expect(page.locator('.raw-result-details')).to_have_count(2)
                expect(page.locator('.sql-details')).to_have_count(2)
                assert not calls, 'Restoring history must not call the model'
                # Match the design's native desktop viewport. Input stays visible.
                page.locator('#chat-scroll').evaluate('(el) => el.scrollTop=0')
                expect(page.locator('#query-form')).to_be_visible()
                assert page.locator('#query-form').bounding_box()['y'] > 800
                # Wide monitor matching the reported screenshot: no oversized rail,
                # and no extra centering void before the assistant's avatar.
                page.set_viewport_size({'width':1705,'height':901})
                page.locator('#chat-scroll').evaluate('(el) => el.scrollTop=0')
                sidebar = page.locator('#sidebar').bounding_box()
                assistant = page.locator('.assistant-message').first.bounding_box()
                body = page.locator('.assistant-body').first.bounding_box()
                composer = page.locator('#query-form').bounding_box()
                assert sidebar['width'] <= 232.5, sidebar
                chat_view = page.locator('.chat-view').bounding_box()
                chat_inner = page.locator('.chat-inner').bounding_box()
                chat_header = page.locator('.chat-header').bounding_box()
                composer_box = page.locator('.composer-form').bounding_box()
                assert chat_inner['width'] <= 1100.5, chat_inner
                assert abs((chat_inner['x'] + chat_inner['width']/2) - (chat_view['x'] + chat_view['width']/2)) < 2, (chat_inner, chat_view)
                assert abs((chat_header['x'] + chat_header['width']/2) - (chat_view['x'] + chat_view['width']/2)) < 2, (chat_header, chat_view)
                assert abs(assistant['x'] - chat_inner['x']) < 2, (assistant, chat_inner)
                assert abs(composer_box['x'] - assistant['x']) < 2, (composer_box, assistant)
                assert abs(composer_box['width'] - chat_inner['width']) < 2, (composer_box, chat_inner)
                assert abs(assistant['x'] - composer['x']) < 2, (assistant, composer)
                assert abs(assistant['x'] + assistant['width'] - composer['x'] - composer['width']) < 2
                assert page.evaluate('document.documentElement.scrollWidth') <= 1705
                print(f"Layout QA: sidebar {sidebar['width']:.1f}px, AI reply start {body['x']:.1f}px, composer aligned")
                page.set_viewport_size({'width':768,'height':900})
                tablet_rail = page.locator('.app-rail').bounding_box()
                assert abs(tablet_rail['height'] - 60) < 1, tablet_rail
                expect(page.get_by_role('button',name='打开会话侧栏')).to_be_visible()
                assert page.evaluate('document.documentElement.scrollWidth') <= 768
                page.get_by_role('button',name='打开会话侧栏').click()
                expect(page.locator('#sidebar')).to_have_class('sidebar drawer-open')
                page.locator('#close-sidebar').click()
                page.set_viewport_size({'width':1705,'height':901})
                # The first turn has one bar chart and the next has two line charts.
                single = page.locator('.chat-turn').first.locator('.query-chart-card').bounding_box()
                paired = page.locator('.chat-turn').nth(1).locator('.query-chart-card')
                first, second = paired.nth(0).bounding_box(), paired.nth(1).bounding_box()
                assert 390 < single['width'] <= 740, single
                assert abs(first['y'] - second['y']) < 2 and second['x'] > first['x'] + first['width'], (first, second)
                assert max(first['width'], second['width']) <= 560
                assert paired.locator('.chart-scroll').evaluate_all('(els) => els.every(el => el.scrollWidth <= el.clientWidth + 2)')
                print(f"Chart layout QA: single {single['width']:.1f}px, paired {first['width']:.1f}px and {second['width']:.1f}px, same row")
                screenshot = page.screenshot(type='jpeg',quality=48)
                if os.getenv('CI'):
                    encoded = base64.b64encode(screenshot).decode()
                    for i in range(0, len(encoded), 6000):
                        print('VISUAL_QA_SCREENSHOT:' + encoded[i:i+6000])
                # Exercise real browser downloads from a restored, saved turn.
                first_turn = page.locator('.chat-turn').first
                def download_file(locator, extension):
                    with page.expect_download() as event:
                        locator.click()
                    download = event.value
                    assert download.suggested_filename.endswith(extension), download.suggested_filename
                    return Path(download.path()).read_bytes()
                chart = first_turn.locator('.query-chart-card').first
                assert download_file(chart.get_by_role('button', name='下载 销售额（元） PNG'),'.png').startswith(b'\x89PNG\r\n\x1a\n')
                assert b'<svg ' in download_file(chart.get_by_role('button', name='下载 销售额（元） SVG'),'.svg')
                first_turn.locator('.raw-result-details summary').click()
                assert '广州' in download_file(first_turn.get_by_role('button', name='下载 CSV'),'.csv').decode('utf-8-sig')
                first_turn.locator('.raw-result-details summary').click()
                ai_table=first_turn.locator('.ai-table-details')
                ai_table.locator('summary').click()
                export_button=first_turn.get_by_role('button',name='下载 AI 整理的表格 1 Excel')
                button_box,table_box=export_button.bounding_box(),ai_table.bounding_box()
                assert button_box['x'] > table_box['x']+table_box['width']/2
                assert button_box['y'] < table_box['y']+40
                payload=download_file(export_button,'.xlsx')
                workbook=load_workbook(io.BytesIO(payload))
                assert [list(row) for row in workbook.active.values] == [
                    ['月份','客单价','环比变化'],['2025-02','¥500.61','+20.8%']]
                workbook.close()
                expect(ai_table).to_have_attribute('open','')
                ai_table.locator('summary').click()
                for label,extension in [('HTML 报告（可另存 PDF）','.html'),('Markdown 报告','.md')]:
                    first_turn.locator('.turn-export-trigger').click()
                    expect(first_turn.get_by_role('button',name='Excel 查询数据')).to_have_count(0)
                    payload = download_file(first_turn.get_by_role('button',name=label),extension)
                    assert '广州' in payload.decode('utf-8')
                    if extension == '.html':
                        assert b'<svg ' in payload and b'report-charts' in payload
                assert not calls, 'Exporting persisted data must not call the model'
                print('V1.8 export QA: all six real downloads succeeded without model calls')
                # Narrow view stacks both metrics, and restores two columns on desktop.
                page.set_viewport_size({'width':390,'height':844})
                first, second = paired.nth(0).bounding_box(), paired.nth(1).bounding_box()
                assert abs(first['x'] - second['x']) < 2 and second['y'] > first['y']
                assert page.evaluate('document.documentElement.scrollWidth') <= 390
                page.set_viewport_size({'width':1705,'height':901})
                page.locator('.raw-result-details summary').first.click()
                expect(page.locator('.raw-result-details').first).to_have_attribute('open','')
                page.locator('.raw-result-details summary').first.click()
                page.get_by_role('searchbox',name='搜索会话').fill('商品')
                expect(page.locator('.session-link')).to_have_count(1)
                page.get_by_role('searchbox',name='搜索会话').fill('')
                page.get_by_role('button',name='新建分析').click()
                expect(page.locator('#chat-empty')).to_be_visible()
                page.locator('#question').fill('哪个城市的销售额最高？')
                page.locator('#question').press('Enter')
                expect(page.locator('.stream-preview')).to_be_visible()
                expect(page.locator('#stop-answer')).to_be_visible()
                expect(page.locator('.chat-turn:not(.pending-turn)')).to_have_count(1)
                expect(page.locator('#send')).to_be_enabled()
                expect(page.locator('.answer-content h2')).to_have_text('分析结论')
                expect(page.locator('.answer-content h3')).to_have_text('依据')
                expect(page.locator('.execution-trace')).not_to_have_attribute('open','')
                assert page.locator('.execution-trace').evaluate('(el) => el.compareDocumentPosition(el.parentElement.querySelector(".answer-content")) & Node.DOCUMENT_POSITION_FOLLOWING')
                page.get_by_role('button',name='选择模型',exact=True).click()
                page.get_by_role('button',name='Cloud Lab：cloud-b',exact=True).click()
                expect(page.locator('#current-model-name')).to_have_text('cloud-b')
                page.locator('#question').fill('这个城市每个月的销售额是多少？')
                page.get_by_role('button',name='发送',exact=True).click()
                expect(page.locator('.chat-turn:not(.pending-turn)')).to_have_count(2)
                expect(page.locator('#send')).to_be_enabled()
                assert calls[0] == [] and '广州' in calls[1][1]['content']
                assert chosen_models == ['demo-custom-model','cloud-b'], chosen_models
                page.reload()
                expect(page.locator('.chat-turn')).to_have_count(2)
                expect(page.locator('.execution-trace')).to_have_count(2)
                expect(page.locator('.execution-trace summary').last).to_contain_text('分析用时')
                page.locator('.execution-trace summary').last.click()
                expect(page.locator('.execution-trace').last.locator('.execution-sql')).to_contain_text('SELECT')
                expect(page.locator('.execution-trace').last.locator('.execution-panel')).to_contain_text('返回 12 行')
                expect(page.locator('.execution-usage').last).to_contain_text('未完整返回统计')
                page.locator('#question').fill('停止生成测试')
                page.locator('#send').click()
                expect(page.locator('.stream-preview')).to_be_visible()
                expect(page.locator('.live-trace')).not_to_have_attribute('open','')
                page.locator('.live-trace summary').click()
                expect(page.locator('.live-trace .execution-sql')).to_be_visible()
                page.locator('#stop-answer').click()
                expect(page.locator('#question')).to_have_value('停止生成测试')
                expect(page.locator('.chat-turn:not(.pending-turn)')).to_have_count(2)
                expect(page.locator('#send')).to_be_enabled()
                page.reload()
                expect(page.locator('.chat-turn')).to_have_count(2)
                page.locator('#overview-link').click()
                expect(page.locator('#overview')).to_be_visible()
                overview_scroll = page.locator('#overview')
                overview_scroll.evaluate('(el) => {el.scrollTop=el.scrollHeight;}')
                page.wait_for_timeout(40)
                assert overview_scroll.evaluate('(el) => el.scrollTop > 0')
                assert abs(desktop_rail.bounding_box()['y']) < 1
                assert abs(desktop_sidebar.bounding_box()['y']) < 1
                overview_scroll.evaluate('(el) => {el.scrollTop=0;}')
                expect(page.locator('.metrics .metric')).to_have_count(4)
                expect(page.locator('.dimension-tab')).to_have_count(4)
                expect(page.locator('#overview-city option')).to_have_count(9)
                page.locator('#overview-city').select_option(label='上海')
                expect(page.locator('#overview-filter-status')).to_contain_text('上海')
                page.locator('#overview-category').select_option(label='数码电器')
                expect(page.locator('#overview-filter-status')).to_contain_text('数码电器')
                page.locator('.dimension-tab[data-dimension="city"]').click()
                expect(page.locator('#overview-chart-title')).to_have_text('城市销售收入排行')
                page.locator('.dimension-tab[data-dimension="product"]').click()
                expect(page.locator('#overview-chart-title')).to_have_text('商品销售收入排行')
                page.locator('.dimension-tab[data-dimension="customer"]').click()
                expect(page.locator('#overview-chart-title')).to_have_text('客户销售贡献排行')
                page.locator('.dimension-tab[data-dimension="time"]').click()
                page.locator('#overview-time-grain').select_option('day')
                expect(page.locator('#overview-chart-title')).to_have_text('每日销售收入')
                assert page.locator('#chart .bar-wrap').count() <= 31
                page.locator('#overview-reset').click()
                expect(page.locator('#overview-city')).to_have_value('')
                page.locator('#overview-time-grain').select_option('month')
                expect(page.locator('#overview-filter-status')).to_contain_text('全部城市')
                expect(page.locator('#overview-period')).to_contain_text('2025-12-28')
                page.locator('#overview-time-grain').select_option('day')
                assert page.locator('#chart .bar-wrap').count() <= 31
                page.locator('#overview-time-grain').select_option('month')
                overview_screenshot=page.screenshot(type='jpeg',quality=55)
                if os.getenv('CI'):
                    encoded=base64.b64encode(overview_screenshot).decode()
                    for i in range(0,len(encoded),6000):
                        print('OVERVIEW_UI_DESKTOP_SCREENSHOT:'+encoded[i:i+6000])
                page.locator('#overview-details').scroll_into_view_if_needed()
                overview_table_screenshot=page.screenshot(type='jpeg',quality=55)
                if os.getenv('CI'):
                    encoded=base64.b64encode(overview_table_screenshot).decode()
                    for i in range(0,len(encoded),6000):
                        print('OVERVIEW_TABLE_DESKTOP_SCREENSHOT:'+encoded[i:i+6000])
                page.locator('#overview').evaluate('(el)=>el.scrollTop=0')
                page.set_viewport_size({'width':390,'height':844})
                assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                overview_mobile=page.screenshot(type='jpeg',quality=55)
                if os.getenv('CI'):
                    encoded=base64.b64encode(overview_mobile).decode()
                    for i in range(0,len(encoded),6000):
                        print('OVERVIEW_UI_MOBILE_SCREENSHOT:'+encoded[i:i+6000])
                page.set_viewport_size({'width':1536,'height':1024})
                expect(page.locator('#overview-category')).to_have_value('')
                page.locator('.dimension-tab[data-dimension="city"]').click()
                page.locator('#overview-table-search').fill('上海')
                expect(page.locator('#overview-table tbody tr')).to_have_count(1)
                page.locator('#overview-table-search').fill('')
                page.locator('#overview-city').select_option(label='上海')
                page.locator('#overview-category').select_option(label='数码电器')
                page.locator('#overview-compare').select_option('previous')
                expect(page.locator('#revenue-note')).to_contain_text('上一周期')
                assert 'city=%E4%B8%8A%E6%B5%B7' in page.url, page.url
                page.reload()
                expect(page.locator('#overview-city')).to_have_value('上海')
                expect(page.locator('#overview-category')).to_have_value('数码电器')
                expect(page.locator('#overview-compare')).to_have_value('previous')
                expect(page.locator('.dimension-tab[data-dimension="city"]')).to_have_attribute('aria-selected','true')
                expect(page.locator('#overview-chart-title')).to_have_text('城市销售收入排行')
                page.evaluate("() => { window.__originalRenderRankingList = renderRankingList; renderRankingList = function () { throw new Error('simulated chart failure'); }; }")
                page.locator('.dimension-tab[data-dimension="city"]').click()
                expect(page.locator('#chart .bar-wrap')).to_have_count(1)
                expect(page.locator('#category-list .dashboard-error')).to_contain_text('辅助排行暂时无法展示')
                expect(page.locator('#overview-table tbody tr')).to_have_count(1)
                page.evaluate("() => { renderRankingList = window.__originalRenderRankingList; delete window.__originalRenderRankingList; }")
                page.locator('#overview-reset').click()
                page.locator('.dimension-tab[data-dimension="city"]').click()
                page.locator('#overview-compare').select_option('none')
                with page.expect_download() as dashboard_download:
                    page.locator('#overview-export').click()
                dashboard_payload=dashboard_download.value.path()
                with open(dashboard_payload,'rb') as handle:
                    dashboard_book=load_workbook(BytesIO(handle.read()),data_only=True)
                assert dashboard_book.active.max_row>1
                dashboard_book.close()
                with page.expect_navigation(wait_until='domcontentloaded'):
                    page.locator('#overview-ai').click()
                expect(page.locator('#analysis')).to_be_visible()
                page.wait_for_function("() => document.querySelector('#question').value.startsWith('请基于电商演示数据库')")
                assert page.locator('#question').input_value().startswith('请基于电商演示数据库')
                expect(page.locator('#chat-source')).to_have_value('demo')
                page.locator('#overview-link').click()
                expect(page.locator('#overview')).to_be_visible()
                overview_chart_link = page.locator('#overview-context a[href="#chart"]')
                overview_chart_link.click()
                expect(overview_chart_link).to_have_attribute('aria-current','location')
                expect(page.locator('#overview')).to_be_visible()
                page.locator('#analysis-link').click()
                expect(page.locator('#analysis')).to_be_visible()
                page.set_viewport_size({'width':390,'height':844})
                mobile_rail = page.locator('.app-rail')
                mobile_chat_scroll = page.locator('#chat-scroll')
                mobile_chat_scroll.evaluate("""el => {
                    const filler = document.createElement('div');
                    filler.dataset.testScrollFiller = 'true';
                    filler.style.cssText = 'height:1200px;min-height:1200px;flex:none;pointer-events:none';
                    el.append(filler);
                    el.scrollTop = el.scrollHeight;
                }""")
                page.wait_for_timeout(40)
                assert mobile_chat_scroll.evaluate('(el) => el.scrollHeight > el.clientHeight')
                assert mobile_chat_scroll.evaluate('(el) => el.scrollTop > 0')
                assert abs(mobile_rail.bounding_box()['y']) < 1
                mobile_chat_scroll.evaluate("""el => {
                    el.querySelector('[data-test-scroll-filler]')?.remove();
                    el.scrollTop = 0;
                }""")
                mobile_chat = page.screenshot(type='jpeg',quality=55)
                if os.getenv('CI'):
                    encoded = base64.b64encode(mobile_chat).decode()
                    for i in range(0,len(encoded),6000):
                        print('MOBILE_CHAT_SCREENSHOT:'+encoded[i:i+6000])
                page.get_by_role('button',name='打开会话侧栏').click()
                expect(page.locator('#sidebar')).to_have_class('sidebar drawer-open')
                page.wait_for_timeout(250)
                drawer_box = page.locator('#sidebar').bounding_box()
                assert -1 <= drawer_box['x'] <= 1 and drawer_box['width'] >= 280, drawer_box
                mobile_sidebar = page.screenshot(type='jpeg',quality=55)
                if os.getenv('CI'):
                    encoded = base64.b64encode(mobile_sidebar).decode()
                    for i in range(0,len(encoded),6000):
                        print('MOBILE_SIDEBAR_SCREENSHOT:'+encoded[i:i+6000])
                page.get_by_role('link',name='模型设置',exact=True).click()
                expect(page.get_by_role('heading',name='系统设置',exact=True)).to_be_visible()
                expect(page.locator('#model-id')).to_have_value('cloud-a\ncloud-b')
                expect(page.locator('#model-api-key')).to_have_value('')
                expect(page.locator('#keep-model-key')).to_be_checked()
                expect(page.locator('#configured-model-list .configured-model-row')).to_have_count(2)
                expect(page.locator('#provider-active-badge')).to_be_visible()
                content = page.locator('.settings-content')
                assert content.evaluate('(el) => el.scrollWidth <= el.clientWidth + 1')
                expect(page.locator('#configured-model-list')).to_be_visible()
                expect(page.get_by_role('button',name='保存供应商',exact=True)).to_be_visible()
                main_box = page.locator('.settings-main').bounding_box()
                assert main_box['x'] >= 0 and main_box['width'] <= 390
                assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                expect(page.locator('#runtime-section')).to_be_visible()
                expect(page.locator('#default-model-current')).to_have_text('Cloud Lab · cloud-b')
                screenshot = page.screenshot(type='jpeg',quality=60)
                if os.getenv('CI'):
                    encoded = base64.b64encode(screenshot).decode()
                    for i in range(0, len(encoded), 6000):
                        print('SETTINGS_UI_MOBILE_SCREENSHOT:' + encoded[i:i+6000])
                page.get_by_role('link',name='AI 对话分析',exact=True).click()
                expect(page.locator('#analysis')).to_be_visible()
                page.get_by_role('button',name='打开会话侧栏').click()
                expect(page.locator('#sidebar')).to_have_class('sidebar drawer-open')
                page.locator('.session-link').filter(has_text='商品分类排行').click()
                expect(page.locator('.chat-turn')).to_have_count(1)
                expect(page.locator('#sidebar')).to_have_class('sidebar')
                expect(page.locator('#question')).to_be_visible()
                assert page.evaluate('document.documentElement.scrollWidth') <= 390

                # The compact top navigation remains pinned on mobile pages too.
                for route in ('/settings','/sources','/evaluation'):
                    page.goto(base_url+route)
                    mobile_rail = page.locator('.app-rail')
                    expect(mobile_rail).to_be_visible()
                    page.evaluate('window.scrollTo(0, document.documentElement.scrollHeight)')
                    page.wait_for_timeout(40)
                    pinned = mobile_rail.bounding_box()
                    assert abs(pinned['y']) < 1, (route,pinned)
                assert not errors, errors
                browser.close()
            print('Browser smoke passed: desktop 1536×1024 and 1705×901, mobile 390×844, history, search, new chat, follow-up and reload')
        finally:
            server.should_exit=True
            thread.join(5)


if __name__ == '__main__':
    run()
