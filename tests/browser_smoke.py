"""Exercise the real browser + FastAPI/SQLite with a deterministic model stub."""
import base64
import io
import asyncio
import json
import os
import shutil
import socket
import sqlite3
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parent / 'fixtures'))
from types import SimpleNamespace
from uuid import uuid4

import uvicorn
from openpyxl import load_workbook
from io import BytesIO
from playwright.sync_api import sync_playwright, expect
from sql_agent.history import HistoryStore
from ecommerce import build_demo_database
from sql_agent.profiling import profile_database
from sql_agent.sources import SourceStore
from sql_agent.web import create_app



def register_sqlite_fixture(source_root, database_path):
    source_root = Path(source_root)
    source_id = uuid4().hex
    directory = source_root / source_id
    directory.mkdir(parents=True)
    database = directory / 'data.db'
    import shutil
    shutil.copy2(database_path, database)
    tables = []
    with sqlite3.connect(database) as db:
        names = [row[0] for row in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        )]
        for name in names:
            columns = [{'name': row[1], 'original_name': row[1], 'type': row[2]}
                       for row in db.execute('PRAGMA table_info("' + name.replace('"', '""') + '")')]
            count = db.execute('SELECT COUNT(*) FROM "' + name.replace('"', '""') + '"').fetchone()[0]
            tables.append({'name': name, 'original_name': name, 'columns': columns, 'row_count': count})
        profile = profile_database(db, tables)
    meta = {'id': source_id, 'name': '浏览器回归数据', 'kind': 'sqlite',
            'filename': Path(database_path).name,
            'created_at': datetime.now(timezone.utc).isoformat(), 'archived': False,
            'tables': tables, 'table_count': len(tables),
            'row_count': sum(table['row_count'] for table in tables)}
    (directory / 'meta.json').write_text(json.dumps(meta, ensure_ascii=False), encoding='utf-8')
    profile['signature'] = SourceStore._signature(database)
    SourceStore._write_profile(directory / 'profile.json', profile)
    return meta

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
        source = register_sqlite_fixture(Path(temp)/'sources', data)
        store = HistoryStore(history)
        store.initialize()

        def add(session, question):
            revision, _ = store.context(session)
            return store.append(session, revision, question, *fixture_answer(question, data),
                                source_id=source['id'], source_name=source['name'])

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
        app = create_app(history, runner, model_tester=probe, model_discoverer=discover)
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
                page.set_viewport_size({'width':1920,'height':1080})
                for route in ('/settings','/sources','/evaluation'):
                    page.goto(base_url+route)
                    page.wait_for_timeout(40)
                    geom = page.evaluate("""() => {
                        const context = document.querySelector('.context-sidebar').getBoundingClientRect();
                        const main = document.querySelector('.eval-main').getBoundingClientRect();
                        const inner = document.querySelector('.eval-main-inner').getBoundingClientRect();
                        const leftMargin = inner.left - main.left;
                        const rightMargin = main.right - inner.right;
                        return {
                            gapLeft: Math.abs(main.left - context.right),
                            gapRight: Math.abs(window.innerWidth - main.right),
                            innerMax: inner.width <= 1480.5,
                            centered: Math.abs(leftMargin - rightMargin) <= 18,
                            docOX: document.documentElement.scrollWidth - window.innerWidth,
                        };
                    }""")
                    assert geom['gapLeft'] <= 1 and geom['gapRight'] <= 1, (route, geom)
                    assert geom['innerMax'] and geom['centered'] and geom['docOX'] <= 0, (route, geom)
                    if route == '/settings':
                        page.locator('.settings-main').evaluate('(el) => { el.scrollTop = el.scrollHeight; el.dispatchEvent(new Event("scroll")); }')
                        page.wait_for_timeout(40)
                        expect(page.locator('.settings-context .context-nav a[href="#runtime-section"]')).to_have_attribute('aria-current', 'location')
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
                page.get_by_role('link',name='AI 数据分析',exact=True).click()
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
                # One chart is centered and capped at 800px; two charts share a desktop row.
                first_turn = page.locator('.chat-turn').first
                single = first_turn.locator('.query-chart-card').bounding_box()
                single_body = first_turn.locator('.assistant-body').bounding_box()
                single_grid = first_turn.locator('.query-chart-grid')
                expect(single_grid).to_have_class('query-chart-grid charts-count-1')
                paired_turn = page.locator('.chat-turn').nth(1)
                paired = paired_turn.locator('.query-chart-card')
                expect(paired_turn.locator('.query-chart-grid')).to_have_class('query-chart-grid charts-count-2')
                first, second = paired.nth(0).bounding_box(), paired.nth(1).bounding_box()
                assert 390 < single['width'] <= 800, single
                assert 140 <= single['height'] < 240, single
                assert abs((single['x'] + single['width']/2) - (single_body['x'] + single_body['width']/2)) < 2, (single, single_body)
                assert abs(first['y'] - second['y']) < 2 and second['x'] > first['x'] + first['width'], (first, second)
                assert abs(first['height'] - second['height']) < 2, (first, second)
                assert max(first['width'], second['width']) <= 560
                assert paired.locator('.chart-scroll').evaluate_all('(els) => els.every(el => el.scrollWidth <= el.clientWidth + 2)')
                assert abs((single['x'] + single['width'] / 2) - (page.locator('.assistant-body').first.bounding_box()['x'] + page.locator('.assistant-body').first.bounding_box()['width'] / 2)) < 4, single
                layout_qa = page.evaluate("""() => {
                    const parent = document.querySelector('.assistant-body');
                    const host = document.createElement('div');
                    host.className = 'query-charts';
                    host.style.cssText = 'position:fixed;left:-1200px;top:0;width:1100px;visibility:hidden;pointer-events:none';
                    parent.append(host);
                    const measure = count => {
                        let remaining = count, metric = 0;
                        const queries = [];
                        while (remaining > 0) {
                            const batch = Math.min(3, remaining);
                            const columns = ['dteday', ...Array.from({length:batch}, () => 'metric_' + metric++)];
                            const rows = [
                                ['2025-01-01', ...Array.from({length:batch}, (_,i) => i + 10)],
                                ['2025-01-02', ...Array.from({length:batch}, (_,i) => i + 20)]
                            ];
                            queries.push({status:'success',truncated:false,columns,rows});
                            remaining -= batch;
                        }
                        window.SalesCharts.renderCharts(host,queries,true,null,{});
                        const cards = [...host.querySelectorAll('.query-chart-card')].map(card => {
                            const r = card.getBoundingClientRect();
                            return {x:r.x,y:r.y,width:r.width,height:r.height};
                        });
                        const r = host.getBoundingClientRect();
                        return {host:{x:r.x,width:r.width},cards};
                    };
                    const result = {};
                    for (const count of [1,2,3,4,5]) result[count] = measure(count);
                    host.style.width = '350px';
                    result.mobile = measure(3);
                    const categoryHost = document.createElement('div');
                    categoryHost.className = 'query-charts';
                    categoryHost.style.cssText = 'position:fixed;left:-1200px;top:0;width:600px;visibility:hidden;pointer-events:none';
                    parent.append(categoryHost);
                    const categoryRows = Array.from({length:20}, (_,i) => ['category-' + (i+1), 20-i]);
                    window.SalesCharts.renderCharts(categoryHost,[{
                        status:'success',truncated:false,columns:['category','metric'],rows:categoryRows
                    }],true,null,{});
                    const categoryList = categoryHost.querySelector('.result-bars');
                    result.categories = {
                        rows: categoryList.querySelectorAll('.result-bar-row').length,
                        scrollHeight: categoryList.scrollHeight,
                        clientHeight: categoryList.clientHeight,
                        cardHeight: categoryHost.querySelector('.query-chart-card').getBoundingClientRect().height
                    };
                    categoryHost.remove();
                    host.remove();
                    return result;
                }""")
                one = layout_qa['1']['cards'][0]
                assert abs((one['x'] + one['width']/2) - (layout_qa['1']['host']['x'] + layout_qa['1']['host']['width']/2)) < 2
                for count in [1,2,3,4,5]:
                    cards = layout_qa[str(count)]['cards']
                    assert len(cards) == count, (count,cards)
                    assert all(260 <= card['height'] <= 320 for card in cards), (count,cards)
                assert abs(layout_qa['2']['cards'][0]['y'] - layout_qa['2']['cards'][1]['y']) < 2
                assert layout_qa['3']['cards'][2]['y'] > layout_qa['3']['cards'][0]['y']
                assert abs(layout_qa['4']['cards'][0]['y'] - layout_qa['4']['cards'][1]['y']) < 2
                assert layout_qa['4']['cards'][2]['y'] > layout_qa['4']['cards'][0]['y']
                assert abs(layout_qa['4']['cards'][2]['y'] - layout_qa['4']['cards'][3]['y']) < 2
                assert layout_qa['5']['cards'][4]['y'] > layout_qa['5']['cards'][2]['y']
                mobile_cards = layout_qa['mobile']['cards']
                assert len(mobile_cards) == 3
                assert abs(mobile_cards[0]['x'] - mobile_cards[1]['x']) < 2
                assert mobile_cards[1]['y'] > mobile_cards[0]['y'] and mobile_cards[2]['y'] > mobile_cards[1]['y']
                categories = layout_qa['categories']
                assert categories['rows'] == 20, categories
                assert categories['scrollHeight'] > categories['clientHeight'], categories
                assert categories['cardHeight'] <= 320, categories
                bar_color = first_turn.locator('.result-bar-fill').first.evaluate('(el) => getComputedStyle(el).backgroundColor')
                line_color = paired_turn.locator('.chart-line').first.evaluate('(el) => getComputedStyle(el).stroke')
                assert bar_color == 'rgb(0, 117, 222)', bar_color
                assert line_color == 'rgb(0, 117, 222)', line_color
                print(f"Chart layout QA: centered single {single['width']:.1f}px, paired {first['width']:.1f}px and {second['width']:.1f}px, Notion blue theme verified")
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
                    assert download.suggested_filename.startswith('sql-analyst-agent-analysis-'), download.suggested_filename
                    assert download.suggested_filename.endswith(extension), download.suggested_filename
                    return Path(download.path()).read_bytes()
                chart = first_turn.locator('.query-chart-card').first
                assert download_file(chart.get_by_role('button', name='下载 revenue_cny PNG'),'.png').startswith(b'\x89PNG\r\n\x1a\n')
                chart_svg = download_file(chart.get_by_role('button', name='下载 revenue_cny SVG'),'.svg')
                assert b'<svg ' in chart_svg and b'SQL Analyst Agent' in chart_svg
                assert b'Sales Studio' not in chart_svg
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
                print('Export QA: all six real downloads succeeded without model calls')
                # Narrow view stacks both metrics, and restores two columns on desktop.
                page.set_viewport_size({'width':390,'height':844})
                page.locator('#chat-scroll').evaluate('(el) => el.scrollTop=0')
                first, second = paired.nth(0).bounding_box(), paired.nth(1).bounding_box()
                assert abs(first['x'] - second['x']) < 2 and second['y'] > first['y']
                assert page.evaluate('document.documentElement.scrollWidth') <= 390
                mobile_screenshot = page.screenshot(type='jpeg',quality=48)
                if os.getenv('CI'):
                    encoded = base64.b64encode(mobile_screenshot).decode()
                    for i in range(0, len(encoded), 6000):
                        print('MOBILE_CHART_SCREENSHOT:' + encoded[i:i+6000])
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
                # The application must not expose an unused overview or dashboard route.
                assert page.locator('#overview').count() == 0
                assert page.locator('#overview-link').count() == 0
                assert page.locator('#overview-context').count() == 0
                expect(page.locator('#analysis')).to_be_visible()
                expect(page.locator('#chat-context')).to_contain_text('数据分析')
                expect(page.locator('#chat-source')).to_be_disabled()
                assert page.request.get(base_url + '/api/dashboard').status == 404
                workspace_box = page.locator('.workspace').bounding_box()
                chat_box = page.locator('.chat-inner').bounding_box()
                assert abs((chat_box['x'] + chat_box['width'] / 2) -
                           (workspace_box['x'] + workspace_box['width'] / 2)) < 12, (chat_box, workspace_box)
                workbench_screenshot = page.screenshot(type='jpeg',quality=55)
                if os.getenv('CI'):
                    encoded = base64.b64encode(workbench_screenshot).decode()
                    for i in range(0, len(encoded), 6000):
                        print('AGENT_WORKBENCH_UI_DESKTOP_SCREENSHOT:' + encoded[i:i+6000])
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
                assert page.locator('.app-rail-nav').evaluate('(el) => el.scrollHeight <= el.clientHeight + 1 && el.scrollWidth <= el.clientWidth + 1')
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
                page.get_by_role('link',name='系统设置',exact=True).click()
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
                page.get_by_role('link',name='AI 数据分析',exact=True).click()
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
                    assert page.locator('.app-rail-nav').evaluate('(el) => el.scrollHeight <= el.clientHeight + 1')
                    main_scrolled = page.locator('.eval-main').evaluate("""(el) => {
                        if (el.scrollHeight <= el.clientHeight + 2) return true;
                        el.scrollTop = 120;
                        return el.scrollTop > 0 && document.documentElement.scrollTop === 0;
                    }""")
                    assert main_scrolled, route
                    page.wait_for_timeout(40)
                    pinned = mobile_rail.bounding_box()
                    assert abs(pinned['y']) < 1, (route,pinned)
                page.set_viewport_size({'width':320,'height':568})
                for route in ('/','/settings','/sources','/evaluation'):
                    page.goto(base_url+route)
                    narrow_rail = page.locator('.app-rail')
                    expect(narrow_rail).to_be_visible()
                    assert abs(narrow_rail.bounding_box()['height'] - 60) < 1, route
                    assert narrow_rail.evaluate('(el) => el.scrollWidth <= el.clientWidth + 1 && el.scrollHeight <= el.clientHeight + 1'), route
                    assert page.locator('.app-rail-nav').evaluate('(el) => el.scrollHeight <= el.clientHeight + 1 && el.scrollWidth <= el.clientWidth + 1'), route
                    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth'), route
                assert not errors, errors
                browser.close()
            print('Browser smoke passed: desktop 1536×1024 and 1705×901, mobile 390×844, history, search, new chat, follow-up and reload')
        finally:
            server.should_exit=True
            thread.join(5)


if __name__ == '__main__':
    run()
