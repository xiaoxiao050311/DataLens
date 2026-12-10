import re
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
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parent / 'fixtures'))
from types import SimpleNamespace
from uuid import uuid4

import uvicorn
from openpyxl import load_workbook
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
    shutil.copy2(database_path, database)
    tables = []
    with closing(sqlite3.connect(database)) as db:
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
    with closing(sqlite3.connect(f'{path.resolve().as_uri()}?mode=ro', uri=True)) as db:
        cur = db.execute(sql)
        columns = [x[0] for x in cur.description]
        rows = [list(row) for row in cur.fetchall()]
    return answer, [sql], [{'sql': sql, 'status': 'success', 'columns': columns, 'rows': rows,
                            'truncated': False, 'duration_ms': 1.4, 'error': None}]


def run():
    os.environ['LLM_PROVIDER'] = 'openai'
    os.environ['OPENAI_MODEL'] = ''
    os.environ['OPENAI_API_KEY'] = ''
    with tempfile.TemporaryDirectory() as temp:
        data, history = Path(temp) / 'sales.db', Path(temp) / 'history.db'
        build_demo_database(data)
        source = register_sqlite_fixture(Path(temp) / 'sources', data)
        store = HistoryStore(history)
        store.initialize()

        def add(session, question):
            revision, _ = store.context(session)
            return store.append(session, revision, question, *fixture_answer(question, data),
                                source_id=source['id'], source_name=source['name'])

        city = add(None, '哪个城市的销售额最高？')['session_id']
        add(city, '这个城市每个月的销售额是多少？')
        for q in ['年度销售趋势', '商品分类排行', '客单价分析']:
            add(None, q)
        calls = []
        chosen_models = []

        async def runner(question, **kwargs):
            calls.append(kwargs['conversation_history'])
            chosen_models.append(kwargs['model_settings'].model)
            a, sql, results = fixture_answer(question, data)
            a = '## 分析结论\n' + a + '\n### 依据\n数据库实际结果。'
            if question == '这个城市每个月的销售额是多少？':
                a += '\n\n' + '\n\n'.join('第 %d 项：这是用于验证长回答滚动的测试内容。' % n for n in range(1, 18))
            emit = kwargs['event_sink']
            emit({'type': 'model_start'})
            emit({'type': 'tool_start', 'tool': 'run_sql', 'sql': sql[0]})
            emit({'type': 'tool_end', 'tool': 'run_sql', 'status': 'success', 'duration_ms': 1.4, 'row_count': len(results[0]['rows'])})
            emit({'type': 'delta', 'text': a[:5]})
            await asyncio.sleep(10 if question == '停止生成测试' else 0.6)
            emit({'type': 'delta', 'text': a[5:]})
            emit({'type': 'model_end', 'mode': 'stream', 'duration_ms': 600, 'usage': None, 'has_tools': False})
            return {'messages': [{'role': 'assistant', 'content': [SimpleNamespace(type='text', text=a)]}],
                    'executed_sql': sql, 'query_results': results}

        def probe(settings):
            assert settings.model == 'demo-custom-model'
            assert settings.api_key == 'fake-browser-test-key'
            return {'ok': True, 'tool_call_supported': True}

        def discover(settings):
            assert settings.base_url == 'http://127.0.0.1:3425/v1'
            assert settings.api_key == 'fake-browser-test-key'
            return ['demo-custom-model', 'demo-second-model', 'demo-third-model']

        app = create_app(history, runner, model_tester=probe, model_discoverer=discover)
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port, log_level='warning'))
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        try:
            for _ in range(100):
                if server.started:
                    break
                time.sleep(.05)
            assert server.started
            with sync_playwright() as pw:
                args = {'headless': True, 'args': ['--no-sandbox']}
                if shutil.which('google-chrome'):
                    args['executable_path'] = shutil.which('google-chrome')
                browser = pw.chromium.launch(**args)
                page = browser.new_page(viewport={'width': 1440, 'height': 900})
                errors = []
                page.on('pageerror', lambda error: errors.append(str(error)))
                base_url = f'http://127.0.0.1:{port}'
                page.goto(base_url + '/#analysis')

                def assert_sidebar_nav():
                    nav = page.locator('#sidebar .sidebar-nav')
                    expect(nav.locator(':scope > .sidebar-nav-link')).to_have_count(3)
                    expect(nav.locator('#new-session use')).to_have_attribute('href', '/static/icons/sprite.svg?v=2.0.1#icon-compose')
                    page.mouse.move(500, 40)
                    page.wait_for_function("""() => {
                        const rows = [...document.querySelectorAll('#sidebar .sidebar-nav > .sidebar-nav-link')];
                        if (rows.length !== 3) return false;
                        const props = ['height','width','paddingLeft','paddingRight','borderRadius','fontSize','gap'];
                        const styles=rows.map(el=>getComputedStyle(el));
                        return props.every(p=>styles.every(s=>s[p]===styles[0][p])) &&
                            (styles[0].backgroundColor !== 'rgba(0, 0, 0, 0)') === (rows[0].getAttribute('aria-current') === 'page') &&
                            rows.every(el=>Math.abs(el.getBoundingClientRect().left-rows[0].getBoundingClientRect().left)<1) &&
                            rows[0].querySelector('svg').getBBox().width > 0;
                    }""")

                # 1. DataLens 2.0 unified sidebar & CSS @layer tokens on homepage
                assert_sidebar_nav()
                # Sidebar entries share press feedback in expanded and collapsed layouts.
                page.emulate_media(reduced_motion='no-preference')
                for selector in ['#new-session','#sidebar a[href="/sources"]','#evaluation-link','#open-model-settings']:
                    entry=page.locator(selector)
                    entry.hover()
                    page.mouse.down()
                    page.wait_for_function("""selector=>Math.abs(parseFloat(getComputedStyle(document.querySelector(selector)).scale)-.98)<.001""", arg=selector)
                    # Release outside the entry to avoid navigation during this visual check.
                    page.mouse.move(500,40)
                    page.mouse.up()
                page.emulate_media(reduced_motion='reduce')
                entry=page.locator('#new-session')
                entry.hover()
                page.mouse.down()
                assert entry.evaluate("el=>['none','1'].includes(getComputedStyle(el).scale)")
                page.mouse.move(500,40)
                page.mouse.up()
                page.emulate_media(reduced_motion='no-preference')
                sidebar_box = page.locator('#sidebar').bounding_box()
                assert abs(sidebar_box['width'] - 252) < 1.5, sidebar_box
                assert page.evaluate("getComputedStyle(document.documentElement).getPropertyValue('--chat-max-width').trim()") == '800px'
                expect(page.locator('#sidebar')).to_contain_text('DataLens')
                expect(page.locator('.session-link')).to_have_count(4)

                # Collapse & expand sidebar
                expect(page.locator('#sidebar-collapse-btn')).to_have_attribute('aria-expanded','true')
                page.locator('#sidebar-collapse-btn').click()
                expect(page.locator('#sidebar-collapse-btn')).to_have_attribute('aria-expanded','false')
                page.wait_for_timeout(220)
                assert abs(page.locator('#sidebar').bounding_box()['width'] - 52) < 1.5
                assert_sidebar_nav()
                page.locator('#sidebar-collapse-btn').click()
                page.wait_for_timeout(220)
                assert abs(page.locator('#sidebar').bounding_box()['width'] - 252) < 1.5
                expect(page.locator('#sidebar-collapse-btn')).to_have_attribute('aria-expanded','true')
                group = page.locator('.sidebar-group[data-group-key="datasets"]')
                toggle = group.locator('.sidebar-group-toggle')
                for _ in range(2):
                    before = toggle.get_attribute('aria-expanded')
                    toggle.click()
                    expect(toggle).to_have_attribute('aria-expanded', 'false' if before == 'true' else 'true')


                # Cross-document navigation: real links, history and initial sidebar preference.
                page.locator('#sidebar-collapse-btn').click()
                expect(page.locator('#app-shell')).to_have_attribute('data-sidebar-effective', 'collapsed')
                page.wait_for_timeout(220)
                for target, route in [('#sidebar a[href="/sources"]', '/sources'),
                                      ('#evaluation-link', '/evaluation'),
                                      ('#open-model-settings', '/settings')]:
                    page.locator(target).click()
                    page.wait_for_url(base_url + route)
                    expect(page.locator('#app-shell')).to_have_attribute('data-sidebar-effective', 'collapsed')
                    assert page.locator('#sidebar').evaluate("el=>getComputedStyle(el).viewTransitionName") == 'dl-page-sidebar'
                    assert page.locator('main').evaluate("el=>getComputedStyle(el).viewTransitionName") == 'dl-page-content'
                    page.wait_for_timeout(180)
                    assert abs(page.locator('#sidebar').bounding_box()['width'] - 52) < 1.5
                page.go_back()
                page.wait_for_url(base_url + '/evaluation')
                expect(page.locator('#app-shell')).to_have_attribute('data-sidebar-effective', 'collapsed')
                page.go_forward()
                page.wait_for_url(base_url + '/settings')
                page.emulate_media(reduced_motion='reduce')
                page.locator('#new-session').click()
                page.wait_for_url(re.compile(re.escape(base_url) + r'/(?:\?new=1)?(?:#analysis)?
                page.set_viewport_size({'width': 1536, 'height': 600})
                for route in ('/settings', '/sources', '/evaluation'):
                    page.goto(base_url + route)
                    sidebar_locator = page.locator('#sidebar')
                    scroll_locator = page.locator('.page-scroll')
                    expect(sidebar_locator).to_be_visible()
                    assert_sidebar_nav()
                    expect(page.locator('#new-session')).not_to_have_attribute('aria-current', 'page')
                    brand = sidebar_locator.locator('.sidebar-brand img.brand-mark-svg')
                    expect(brand).to_be_visible()
                    expect(brand).to_have_attribute('src','/static/icons/datalens-logo.png?v=1')
                    assert brand.evaluate("el=>el.complete && el.naturalWidth === 96")
                    scroll_locator.evaluate('(el) => el.scrollTop = el.scrollHeight')
                    page.wait_for_timeout(40)
                    assert abs(sidebar_locator.bounding_box()['y']) < 1
                    assert abs(sidebar_locator.bounding_box()['width'] - 252) < 1.5
                    # Empty library states need not overflow; long states must scroll without moving the sidebar.
                    assert scroll_locator.evaluate('(el) => el.scrollHeight <= el.clientHeight + 1 || el.scrollTop > 0'), route
                    assert page.evaluate('document.documentElement.scrollWidth <= window.innerWidth')
                    assert page.locator('.page-inner').evaluate("el=>getComputedStyle(el).maxWidth") == '1180px'
                    assert page.locator('.page-header h1').evaluate("el=>getComputedStyle(el).fontSize") == '22px'
                    assert scroll_locator.evaluate("el=>getComputedStyle(el).scrollbarWidth") == 'thin'
                    assert page.evaluate("getComputedStyle(document.documentElement).getPropertyValue('--control-height').trim()") == '36px'
                    assert page.evaluate("getComputedStyle(document.documentElement).getPropertyValue('--menu-row-height').trim()") == '32px'

                # F4.6: secondary pages at narrow and short viewport sizes.
                for width, height in [(320, 568), (390, 844), (844, 390), (768, 600)]:
                    page.set_viewport_size({'width': width, 'height': height})
                    for route in ('/settings', '/sources', '/evaluation'):
                        page.goto(base_url + route)
                        inner = page.locator('.page-inner')
                        expect(inner).to_be_visible()
                        assert inner.evaluate('(el)=>el.scrollWidth <= el.clientWidth + 1'), (route, width, height)
                        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth + 1'), (route, width, height)
                # 3. Settings configuration & persistence roundtrip back to DataLens homepage
                page.set_viewport_size({'width': 1440, 'height': 900})
                page.goto(base_url + '/#analysis')
                page.get_by_role('button', name='选择模型', exact=True).click()
                expect(page.locator('#model-menu')).to_be_visible()
                menu_style = page.locator('#model-menu').evaluate("el=>{const s=getComputedStyle(el);return [s.padding,s.borderRadius,s.boxShadow]}")
                assert menu_style[0:2] == ['5px','12px']
                assert page.locator('#model-menu .composer-picker-item').first.evaluate("el=>getComputedStyle(el).minHeight") == '32px'
                page.get_by_role('link', name='配置自定义模型', exact=True).click()
                expect(page.get_by_role('heading', name='系统设置', exact=True)).to_be_visible()

                page.get_by_role('button', name='添加供应商', exact=True).click()
                expect(page.locator('#provider-create-dialog')).to_be_visible()
                page.locator('#provider-name').fill('Local Lab')
                provider_picker = page.locator('.dl-select').filter(has=page.locator('#model-provider')).locator('.dl-select-trigger')
                assert provider_picker.evaluate("el=>getComputedStyle(el).borderRadius") == page.locator('#provider-name').evaluate("el=>getComputedStyle(el).borderRadius") == '8px'
                provider_picker.click()
                expect(page.get_by_role('option', name='OpenAI 兼容')).to_have_attribute('aria-selected','true')
                provider_picker.press('Escape')
                expect(provider_picker).to_have_attribute('aria-expanded','false')
                # F4.1: motion never owns selection or modal state.
                page.emulate_media(reduced_motion='no-preference')
                for _ in range(3):
                    provider_picker.click()
                    menu = page.locator('.dl-select-menu')
                    expect(menu).to_be_visible()
                    assert menu.evaluate("(el)=>getComputedStyle(el).animationName") == 'dl-menu-enter'
                    placement = menu.get_attribute('data-placement')
                    assert placement in ('above','below','overlay')
                    expect(provider_picker).to_have_attribute('data-menu-placement', placement)
                    page.wait_for_function("""() => {
                        const menu=document.querySelector('.dl-select-menu');
                        const trigger=document.querySelector('.dl-select-trigger[aria-expanded=true]');
                        const rotate=getComputedStyle(trigger.querySelector('.dl-select-chevron')).rotate;
                        return menu.dataset.placement==='above' ? rotate==='180deg' : ['none','0deg'].includes(rotate);
                    }""")
                    provider_picker.press('Escape')
                    expect(menu).to_have_count(0)
                    expect(provider_picker).to_be_focused()
                page.emulate_media(reduced_motion='reduce')
                provider_picker.click()
                menu = page.locator('.dl-select-menu')
                expect(menu).to_be_visible()
                assert menu.evaluate("(el)=>getComputedStyle(el).animationName") == 'none'
                assert page.locator('#provider-create-dialog').evaluate("(el)=>getComputedStyle(el).animationName") == 'none'
                provider_picker.press('Escape')
                expect(menu).to_have_count(0)
                expect(page.locator('#provider-create-dialog')).to_be_visible()
                page.emulate_media(reduced_motion='no-preference')
                page.locator('#model-provider').select_option('openai')
                page.locator('#model-base-url').fill('http://127.0.0.1:3425/v1')
                page.locator('#model-api-key').fill('fake-browser-test-key')
                page.get_by_role('button', name='获取模型列表', exact=True).click()
                expect(page.locator('#discovery-panel')).to_be_visible()
                page.get_by_role('checkbox', name='导入 demo-custom-model', exact=True).check()
                page.get_by_role('checkbox', name='导入 demo-second-model', exact=True).check()
                page.get_by_role('button', name='导入所选模型（2）', exact=True).click()
                expect(page.locator('#discovery-panel')).not_to_be_visible()
                expect(page.locator('#provider-create-dialog')).to_be_visible()
                page.get_by_role('button', name='获取模型列表', exact=True).click()
                expect(page.locator('#discovery-list input').first).to_have_attribute('aria-label','导入 demo-custom-model')
                expect(page.get_by_role('checkbox', name='导入 demo-custom-model', exact=True)).to_be_disabled()
                expect(page.get_by_role('checkbox', name='导入 demo-custom-model', exact=True)).to_be_checked()
                page.locator('#discovery-search').fill('third')
                expect(page.locator('#discovery-list input')).to_have_count(1)
                third_checkbox = page.get_by_role('checkbox', name='导入 demo-third-model', exact=True)
                third_checkbox.evaluate("el=>el.dataset.f44Identity='original'")
                page.locator('#select-discovered').click()
                expect(third_checkbox).to_be_checked()
                expect(third_checkbox).to_have_attribute('data-f44-identity','original')
                page.locator('#select-discovered').click()
                expect(third_checkbox).not_to_be_checked()
                expect(third_checkbox).to_have_attribute('data-f44-identity','original')
                expect(page.locator('#select-discovered')).to_be_focused()
                page.locator('#cancel-discovery').click()
                expect(page.locator('#configured-model-list .configured-model-row')).to_have_count(2)
                page.get_by_role('button', name='保存供应商', exact=True).click()
                expect(page.locator('#provider-create-dialog')).not_to_be_visible()
                expect(page.locator('#save-model-settings')).to_have_attribute('aria-busy','false')
                expect(page.locator('#model-settings-feedback')).to_contain_text('供应商已保存')
                expect(page.locator('#model-settings-feedback .dl-feedback-close')).to_be_visible()
                page.locator('#model-settings-feedback .dl-feedback-close').click()
                expect(page.locator('#model-settings-feedback')).to_be_hidden()

                page.get_by_role('button', name='添加供应商', exact=True).click()
                page.locator('#provider-name').fill('Cloud Lab')
                page.locator('#model-base-url').fill('https://example.test/v1')
                page.locator('#model-api-key').fill('fake-cloud-key')
                page.locator('#toggle-batch-models').click()
                expect(page.locator('#batch-model-editor')).to_be_visible()
                page.locator('#batch-model-input').fill('cloud-a, cloud-b, cloud-a')
                expect(page.locator('#batch-model-count')).to_have_text('2 个模型')
                page.locator('#apply-batch').click()
                expect(page.locator('#configured-model-list .configured-model-row')).to_have_count(2)
                page.get_by_role('button', name='保存供应商', exact=True).click()
                expect(page.locator('#model-settings-feedback')).to_contain_text('供应商已保存')
                page.locator('#toggle-batch-models').click()
                page.locator('#batch-model-input').fill('discard-this')
                page.locator('#cancel-batch').click()
                expect(page.locator('#configured-model-list .configured-model-row')).to_have_count(2)
                expect(page.locator('#configured-model-list')).not_to_contain_text('discard-this')
                page.locator('#add-provider').click()
                page.locator('#provider-name').fill('Discard me')
                page.locator('#cancel-provider-create-footer').click()
                confirm = page.get_by_role('dialog').filter(has_text='放弃未保存的修改？')
                confirm.get_by_role('button', name='取消', exact=True).click()
                expect(page.locator('#provider-create-dialog')).to_be_visible()
                page.locator('#cancel-provider-create-footer').click()
                confirm.get_by_role('button', name='放弃修改', exact=True).click()
                expect(page.locator('#provider-create-dialog')).not_to_be_visible()
                expect(page.locator('#provider-name')).to_have_value('Cloud Lab')
                page.locator('#settings-tab-defaults').click()
                expect(page.locator('#settings-runtime-status')).to_have_text('已连接')
                expect(page.locator('#settings-model-total')).to_have_text('4')
                assert page.locator('.page-inner').evaluate('(el)=>getComputedStyle(el).maxWidth') == '1180px'

                page.get_by_role('link', name='DataLens 首页', exact=True).click()
                expect(page.locator('#analysis')).to_be_visible()
                page.get_by_role('button', name='选择模型', exact=True).click()
                page.get_by_role('button', name='Local Lab：demo-custom-model', exact=True).click()
                expect(page.locator('#current-model-name')).to_have_text('demo-custom-model')
                page.reload()
                expect(page.locator('#current-model-name')).to_have_text('demo-custom-model')

                # 4. Route P1 SQLite persistence: custom dataset group + pin + section collapse
                page.locator('#create-group-btn').click()
                page.locator('.datalens-dialog-input').fill('年度经营分析')
                page.locator('.datalens-dialog button[type="submit"]').click()
                expect(page.locator('.sidebar-folder-name', has_text='年度经营分析')).to_be_visible()

                # Assign & pin session via sidebar menu
                recent_group = page.locator('.sidebar-group[data-group-key="recent"]')
                pinned_group = page.locator('.sidebar-group[data-group-key="pinned"]')
                pinned_title = recent_group.locator('.session-title').first.inner_text()
                recent_group.locator('.session-row-more').first.click()
                page.get_by_role('menuitem', name='置顶会话').click()
                expect(pinned_group.get_by_role('button', name=pinned_title, exact=True)).to_be_visible()
                expect(recent_group.get_by_role('button', name=pinned_title, exact=True)).to_have_count(0)
                recent_toggle = recent_group.get_by_role('button', name='会话列表', exact=True)
                recent_toggle.click()
                expect(recent_toggle).to_have_attribute('aria-expanded', 'false')
                recent_toggle.click()
                expect(recent_toggle).to_have_attribute('aria-expanded', 'true')

                pinned_group.locator('.session-row-more').click()
                page.get_by_role('menuitem', name='归类到数据集…').click()
                page.locator('.datalens-dialog button[type="submit"]').click()
                expect(page.locator('.sidebar-group[data-group-key="datasets"] .sidebar-folder .session-link')).to_have_count(1)

                page.reload()
                expect(page.locator('.sidebar-group[data-group-key="pinned"] .session-link')).to_have_count(1)
                expect(page.locator('.sidebar-group[data-group-key="datasets"] .sidebar-folder .session-link')).to_have_count(1)
                expect(recent_group.get_by_role('button', name=pinned_title, exact=True)).to_have_count(0)

                # Delete group must NOT delete the conversation
                page.locator('.folder-row-more').first.click()
                page.get_by_role('menuitem', name='删除数据集分组').click()
                page.locator('.datalens-dialog button[type="submit"]').click()
                expect(page.locator('.sidebar-folder')).to_have_count(0)
                expect(recent_group.locator('.session-link')).to_have_count(3)
                pinned_group.locator('.session-row-more').click()
                page.get_by_role('menuitem', name='取消置顶').click()
                expect(pinned_group.locator('.session-link')).to_have_count(0)
                expect(recent_group.get_by_role('button', name=pinned_title, exact=True)).to_be_visible()
                expect(recent_group.locator('.session-link')).to_have_count(4)

                # 5. Single Authoritative Evidence Container + Right 3-Tab Inspector + 6 Exports
                recent_group.get_by_role('button', name='哪个城市的销售额最高？', exact=True).click()
                expect(page.locator('.chat-turn')).to_have_count(2)
                expect(page.locator('#messages .raw-result-details')).to_have_count(0)
                expect(page.locator('#messages .sql-details')).to_have_count(0)
                expect(page.locator('#messages .query-chart-card')).to_have_count(0)
                expect(page.locator('.evidence-bar')).to_have_count(2)
                assert not calls, 'Restoring history must not call the model'

                first_turn = page.locator('.chat-turn').first
                first_turn.locator('.evidence-bar').get_by_role('button', name='图表').click()
                expect(page.locator('#inspector-panel')).to_be_visible()
                expect(page.locator('#inspector-panel .query-chart-card')).to_have_count(1)
                expect(page.locator('#inspector-turn-label')).to_have_text('第 1 / 2 轮')
                expect(page.locator('.inspector-readonly-badge')).to_have_count(0)
                assert page.locator('#inspector-turn-label').evaluate("el=>getComputedStyle(el).whiteSpace") == 'nowrap'

                def download_file(locator, extension):
                    with page.expect_download() as event:
                        locator.click()
                    download = event.value
                    assert download.suggested_filename.startswith('sql-analyst-agent-analysis-'), download.suggested_filename
                    assert download.suggested_filename.endswith(extension), download.suggested_filename
                    return Path(download.path()).read_bytes()

                chart = page.locator('#inspector-panel .query-chart-card').first
                assert download_file(chart.get_by_role('button', name='下载 revenue_cny PNG'), '.png').startswith(b'\x89PNG\r\n\x1a\n')
                chart_svg = download_file(chart.get_by_role('button', name='下载 revenue_cny SVG'), '.svg')
                assert b'<svg ' in chart_svg and b'DataLens' in chart_svg

                # Switch to Results tab for CSV and AI Table XLSX
                page.locator('#inspector-panel [data-tab="results"]').click()
                assert '广州' in download_file(page.locator('#inspector-panel').get_by_role('button', name='下载 CSV'), '.csv').decode('utf-8-sig')
                xlsx_bytes = download_file(page.locator('#inspector-panel').get_by_role('button', name='下载 AI 整理的表格 1 Excel'), '.xlsx')
                wb = load_workbook(io.BytesIO(xlsx_bytes))
                assert [list(row) for row in wb.active.values] == [['月份', '客单价', '环比变化'], ['2025-02', '¥500.61', '+20.8%']]
                wb.close()

                # Report exports (HTML & MD)
                for label, extension in [('HTML 报告（可另存 PDF）', '.html'), ('Markdown 报告', '.md')]:
                    page.locator('#inspector-export-btn').click()
                    payload = download_file(page.get_by_role('button', name=label), extension)
                    assert '广州' in payload.decode('utf-8')
                    if extension == '.html':
                        assert b'<svg ' in payload and b'report-charts' in payload

                # Switch to SQL & Execution tab
                page.locator('#inspector-panel [data-tab="sql"]').click()
                expect(page.locator('#inspector-panel .sql-card')).to_have_count(1)
                assert not calls

                # 6. Responsive Breakpoints Matrix (1920 / 1440 / 1280 / 1216 / 1215 / 1024 / 1016 / 1015 / 768 / 390)
                for w, h, expected_sidebar, expected_mode in [
                    (1920, 1080, 'expanded', 'docked'),
                    (1440, 900, 'expanded', 'docked'),
                    (1280, 800, 'expanded', 'docked'),
                    (1216, 800, 'expanded', 'docked'),
                    (1215, 800, 'collapsed', 'docked'),
                    (1024, 768, 'collapsed', 'docked'),
                    (1016, 768, 'collapsed', 'docked'),
                    (1015, 768, 'expanded', 'sheet'),
                    (768, 900, 'drawer', 'sheet'),
                    (390, 844, 'drawer', 'sheet'),
                ]:
                    page.set_viewport_size({'width': w, 'height': h})
                    page.wait_for_timeout(40)
                    attrs = page.evaluate("""() => {
                        const s = document.getElementById('app-shell');
                        return {
                            sidebar: s.dataset.sidebarEffective,
                            mode: s.dataset.inspectorMode,
                            ox: document.documentElement.scrollWidth - window.innerWidth
                        };
                    }""")
                    assert attrs['sidebar'] == expected_sidebar, (w, attrs)
                    assert attrs['mode'] == expected_mode, (w, attrs)
                    assert attrs['ox'] <= 0, (w, attrs)

                # F4.2: docked splitter supports keyboard and captured pointer; only final width persists.
                page.set_viewport_size({'width': 1440, 'height': 900})
                splitter = page.locator('#inspector-resizer')
                expect(splitter).to_be_visible()
                expect(page.locator('#toggle-inspector-btn')).to_have_attribute('aria-expanded','true')
                original_width = int(splitter.get_attribute('aria-valuenow'))
                original_pref = page.evaluate("localStorage.getItem('datalens:v2:inspector-width')")
                splitter.focus()
                splitter.press('Home')
                expect(splitter).to_have_attribute('aria-valuenow','420')
                splitter.press('ArrowLeft')
                expect(splitter).to_have_attribute('aria-valuenow','436')
                assert page.evaluate("localStorage.getItem('datalens:v2:inspector-width')") == '436'
                page.wait_for_timeout(250)
                rect = splitter.bounding_box()
                x, y = rect['x']+rect['width']/2, rect['y']+rect['height']/2
                page.mouse.move(x,y)
                page.mouse.down()
                page.mouse.move(x-48,y,steps=5)
                expect(splitter).to_have_class(re.compile('is-dragging'))
                assert page.evaluate("localStorage.getItem('datalens:v2:inspector-width')") == '436'
                page.mouse.up()
                expect(splitter).not_to_have_class(re.compile('is-dragging'))
                assert int(page.evaluate("localStorage.getItem('datalens:v2:inspector-width')")) > 436
                page.evaluate("([w,p])=>{if(p===null)localStorage.removeItem('datalens:v2:inspector-width');else localStorage.setItem('datalens:v2:inspector-width',p)}", [original_width,original_pref])
                # Return to the mobile sheet for the existing mutual-exclusion checks.
                page.set_viewport_size({'width':390,'height':844})
                expect(splitter).to_be_hidden()

                # Mutual exclusion on 390x844 mobile
                expect(page.locator('#inspector-panel')).to_be_visible()
                page.locator('#inspector-close').click()
                expect(page.locator('#inspector-panel')).to_be_hidden()
                page.locator('#open-sidebar').click()
                expect(page.locator('#app-shell')).to_have_attribute('data-drawer-open', 'true')
                expect(page.locator('#inspector-panel')).to_be_hidden()
                page.locator('#sidebar-overlay').click(position={'x': page.viewport_size['width'] - 16, 'y': 40})
                expect(page.locator('#sidebar-overlay')).to_be_hidden()

                # Long model labels must not push the composer outside the viewport.
                for width, height in [(320,568),(390,844),(844,390)]:
                    page.set_viewport_size({'width':width,'height':height})
                    page.locator('#current-model-name').evaluate("el=>el.textContent='provider/'+'long-model-id-'.repeat(20)")
                    assert page.locator('.composer-toolbar').evaluate('(el)=>el.scrollWidth<=el.clientWidth+1')
                    page.locator('#current-model').click()
                    menu=page.locator('#model-menu')
                    expect(menu).to_be_visible()
                    page.wait_for_timeout(220)
                    rect=menu.bounding_box()
                    assert rect and rect['x']>=0 and rect['y']>=0 and rect['x']+rect['width']<=width+1 and rect['y']+rect['height']<=height+1, (width,height,rect)
                    page.keyboard.press('Escape')
                    expect(menu).to_be_hidden()
                    expect(page.locator('#current-model')).to_be_focused()
                # Restore desktop and confirm the manual sidebar preference survived the sheet.
                page.set_viewport_size({'width': 1440, 'height': 900})
                expect(page.locator('#app-shell')).to_have_attribute('data-sidebar-effective', 'expanded')

                # 7. Streaming, multi-turn, stop generation & anti-focus-stealing check
                page.locator('#new-session').click()
                expect(page.locator('#chat-empty')).to_be_visible()
                expect(page.locator('#new-session')).to_have_attribute('aria-current', 'page')
                expect(page.locator('.session-link[aria-current="true"]')).to_have_count(0)
                expect(page.locator('#chat-empty-description')).to_be_hidden()
                expect(page.locator('#analysis-suggestions')).to_have_count(0)
                expect(page.locator('#chat-empty h2')).to_have_text('今天想分析什么？')
                assert page.locator('#chat-empty img').evaluate('el=>el.getBoundingClientRect().width') == 56
                for width, height in [(1440,900),(1280,800),(390,844)]:
                    page.set_viewport_size({'width':width,'height':height})
                    bounds=page.evaluate("""() => {
                        const scroll=document.querySelector('#chat-scroll').getBoundingClientRect();
                        const empty=document.querySelector('#chat-empty').getBoundingClientRect();
                        return {offset:Math.abs((empty.top+empty.bottom-scroll.top-scroll.bottom)/2),
                            available:scroll.height, inside:empty.top>=scroll.top && empty.bottom<=scroll.bottom,
                            overflow:document.documentElement.scrollWidth>innerWidth+1};
                    }""")
                    assert bounds['inside'] and not bounds['overflow'], bounds
                    assert bounds['offset'] <= max(40,bounds['available']*0.12), bounds
                page.set_viewport_size({'width':1440,'height':900})
                # Composer controls are embedded; the privacy disclosure lives in the model menu.
                expect(page.locator('.composer-hint')).to_have_count(0)
                expect(page.locator('#current-model .model-dot')).to_have_count(0)
                assert page.locator('#send').evaluate("el=>{const r=el.getBoundingClientRect();return Math.abs(r.width-r.height)<1 && parseFloat(getComputedStyle(el).borderTopLeftRadius)>=r.width/2}")
                expect(page.locator('#chat-source > svg')).to_have_count(0)
                expect(page.locator('#send')).to_be_disabled()
                assert page.locator('#send').evaluate("el=>getComputedStyle(el).cursor") == 'default'
                assert page.locator('.composer-right').evaluate("el=>parseFloat(getComputedStyle(el).gap)") == 14
                expect(page.locator('#source-disclosure')).to_be_hidden()
                assert page.locator('#question').evaluate("el=>el.getBoundingClientRect().height") >= 46
                page.mouse.move(500,40)
                page.locator('#question').focus()
                page.wait_for_function("""() => ['chat-source','current-model'].every(id=>{
                    const s=getComputedStyle(document.getElementById(id));
                    return s.backgroundColor==='rgba(0, 0, 0, 0)' && s.borderTopColor==='rgba(0, 0, 0, 0)';
                })""")
                for trigger_id, menu_id in [('chat-source','source-menu'),('current-model','model-menu')]:
                    trigger=page.locator('#'+trigger_id)
                    trigger.hover()
                    page.wait_for_function("""id=>{
                        const el=document.getElementById(id);
                        const expected=getComputedStyle(document.documentElement).getPropertyValue('--bg-selected').trim();
                        const probe=document.createElement('span');
                        probe.style.backgroundColor=expected;
                        document.body.append(probe);
                        const color=getComputedStyle(probe).backgroundColor;
                        probe.remove();
                        return getComputedStyle(el).backgroundColor===color;
                    }""", arg=trigger_id)
                    page.emulate_media(reduced_motion='no-preference')
                    trigger.hover()
                    page.mouse.down()
                    page.wait_for_function("""id=>Math.abs(parseFloat(getComputedStyle(document.getElementById(id)).scale)-.98)<.001""", arg=trigger_id)
                    page.mouse.up()
                    expect(trigger).to_have_attribute('aria-expanded','true')
                    page.wait_for_function("""id=>['none','1'].includes(getComputedStyle(document.getElementById(id)).scale)""", arg=trigger_id)
                    expect(page.locator('#'+menu_id)).to_be_visible()
                    placement = page.locator('#'+menu_id).get_attribute('data-placement')
                    expect(trigger).to_have_attribute('data-menu-placement', placement)
                    page.wait_for_function("""id=>{
                        const trigger=document.getElementById(id);
                        const rotate=getComputedStyle(trigger.querySelector('.picker-chevron')).rotate;
                        return trigger.dataset.menuPlacement==='above' ? rotate==='180deg' : ['none','0deg'].includes(rotate);
                    }""", arg=trigger_id)
                    if menu_id=='model-menu':
                        expect(page.locator('#source-disclosure')).to_be_visible()
                    page.keyboard.press('Escape')
                    expect(trigger).to_have_attribute('aria-expanded','false')
                    expect(trigger).to_be_focused()
                page.emulate_media(reduced_motion='reduce')
                trigger=page.locator('#current-model')
                trigger.hover()
                page.mouse.down()
                assert trigger.evaluate("el=>['none','1'].includes(getComputedStyle(el).scale)")
                page.mouse.up()
                expect(trigger).to_have_attribute('aria-expanded','true')
                page.keyboard.press('Escape')
                page.emulate_media(reduced_motion='no-preference')
                expect(page.locator('#send')).to_be_disabled()
                page.locator('#question').fill('   ')
                expect(page.locator('#send')).to_be_disabled()
                page.locator('#question').fill('哪个城市的销售额最高？')
                expect(page.locator('#send')).to_be_enabled()
                page.locator('#question').press('Enter')
                expect(page.locator('.live-pill')).to_be_visible()
                expect(page.locator('.chat-turn:not(.pending-turn)')).to_have_count(1)
                expect(page.locator('#chat-empty')).to_be_hidden()
                expect(page.locator('#new-session')).not_to_have_attribute('aria-current', 'page')
                expect(page.locator('.session-link[aria-current="true"]')).to_have_count(1)
                assert page.locator('.chat-inner').evaluate("el=>getComputedStyle(el).justifyContent") != 'center'
                expect(page.locator('.answer-content h2')).to_have_text('分析结论')

                # Brand icon, answer and composer share the same reading edge.
                for width, height in [(1440,900),(1280,800),(390,844),(320,568)]:
                    page.set_viewport_size({'width':width,'height':height})
                    page.wait_for_function("""() => {
                        const turn=document.querySelector('.chat-turn:not(.pending-turn)');
                        const composer=document.querySelector('.composer-box');
                        if(!turn||!composer)return false;
                        const x=composer.getBoundingClientRect().left;
                        const logo=turn.querySelector('.assistant-brand img');
                        const aligned=['.assistant-brand','.answer-content','.evidence-bar','.turn-actions'].every(selector=>{
                            const node=turn.querySelector(selector);
                            return !node||Math.abs(node.getBoundingClientRect().left-x)<=1;
                        });
                        const label=turn.querySelector('.assistant-brand > span');
                        return aligned && logo && label && logo.complete && logo.naturalWidth===96 &&
                            Math.abs(logo.getBoundingClientRect().left-x)<=1 &&
                            label.getBoundingClientRect().left>=logo.getBoundingClientRect().right;
                    }""")
                page.set_viewport_size({'width':1440,'height':900})

                # Switch model & send follow-up while inspecting turn 1 -> no focus stealing
                page.locator('.chat-turn').first.locator('.evidence-bar').get_by_role('button', name='SQL 与执行').click()
                expect(page.locator('#inspector-turn-label')).to_have_text('第 1 / 1 轮')
                page.get_by_role('button', name='选择模型', exact=True).click()
                page.get_by_role('button', name='Cloud Lab：cloud-b', exact=True).click()
                page.locator('#question').fill('这个城市每个月的销售额是多少？')
                page.get_by_role('button', name='发送', exact=True).click()
                expect(page.locator('.chat-turn:not(.pending-turn)')).to_have_count(2)
                # Inspector stays on turn 1 and shows passive banner
                expect(page.locator('#inspector-turn-label')).to_have_text('第 1 / 2 轮')
                expect(page.locator('.inspector-banner')).to_be_visible()
                assert calls[0] == [] and '广州' in calls[1][1]['content']
                assert chosen_models == ['demo-custom-model', 'cloud-b'], chosen_models

                # A long transcript exposes a return-to-latest affordance without affecting the inspector.
                transcript = page.locator('#chat-scroll')
                transcript.evaluate('(el)=>el.scrollTop=0')
                expect(page.locator('#jump-latest')).to_be_visible()
                page.locator('#jump-latest').click()
                expect(page.locator('#jump-latest')).to_be_hidden()
                expect(transcript).to_be_focused()
                assert transcript.evaluate('(el)=>el.scrollHeight-el.clientHeight-el.scrollTop<=2')
                expect(page.locator('#inspector-turn-label')).to_have_text('第 1 / 2 轮')

                # Stop generation preserves input & does not persist aborted turn
                page.locator('#question').fill('停止生成测试')
                send_size = page.locator('#send').bounding_box()
                page.locator('#send').click()
                expect(page.locator('.live-pill')).to_be_visible()
                expect(page.locator('#send')).to_be_hidden()
                expect(page.locator('#stop-answer')).to_have_attribute('aria-label','停止生成')
                stop_size = page.locator('#stop-answer').bounding_box()
                assert abs(send_size['width']-stop_size['width'])<1 and abs(send_size['height']-stop_size['height'])<1
                expect(page.locator('#stop-answer svg')).to_have_count(1)
                assert page.locator('#stop-answer').evaluate("el=>{const r=el.getBoundingClientRect();return Math.abs(r.width-r.height)<1 && parseFloat(getComputedStyle(el).borderTopLeftRadius)>=r.width/2}")
                page.wait_for_function("""() => {
                    const turn=document.querySelector('.pending-turn');
                    const composer=document.querySelector('.composer-box');
                    if(!turn||!composer)return false;
                    const x=composer.getBoundingClientRect().left;
                    const brand=turn.querySelector('.assistant-brand > span');
                    const logo=turn.querySelector('.assistant-brand img');
                    const pill=turn.querySelector('.live-pill');
                    return brand&&pill&&logo&&logo.complete&&logo.naturalWidth===96&&
                        Math.abs(logo.getBoundingClientRect().left-x)<=1&&
                        brand.getBoundingClientRect().left>=logo.getBoundingClientRect().right&&
                        Math.abs(pill.getBoundingClientRect().left-x)<=1;
                }""")
                page.locator('#stop-answer').click()
                expect(page.locator('#question')).to_have_value('停止生成测试')
                expect(page.locator('#stop-answer')).to_be_hidden()
                expect(page.locator('#send')).to_be_enabled()
                expect(page.locator('.pending-turn')).to_have_count(0)
                expect(page.locator('.chat-turn:not(.pending-turn)')).to_have_count(2)
                page.reload()
                expect(page.locator('.chat-turn')).to_have_count(2)

                assert not errors, errors
                browser.close()
            print('DataLens 2.0 browser smoke passed across all breakpoints, Route P1 SQLite persistence, and 6 exports')
        finally:
            server.should_exit = True
            thread.join(5)


if __name__ == '__main__':
    run()
))
                expect(page.locator('#app-shell')).to_have_attribute('data-sidebar-effective', 'collapsed')
                assert page.locator('main').evaluate("el=>getComputedStyle(el).viewTransitionName") == 'none'
                page.emulate_media(reduced_motion='no-preference')
                page.locator('#sidebar-collapse-btn').click()
                expect(page.locator('#app-shell')).to_have_attribute('data-sidebar-effective', 'expanded')
                page.wait_for_timeout(220)

                # 2. Verify migrated secondary pages share DataLens 2.0 unified shell & single-scroll layout
                page.set_viewport_size({'width': 1536, 'height': 600})
                for route in ('/settings', '/sources', '/evaluation'):
                    page.goto(base_url + route)
                    sidebar_locator = page.locator('#sidebar')
                    scroll_locator = page.locator('.page-scroll')
                    expect(sidebar_locator).to_be_visible()
                    assert_sidebar_nav()
                    expect(page.locator('#new-session')).not_to_have_attribute('aria-current', 'page')
                    brand = sidebar_locator.locator('.sidebar-brand img.brand-mark-svg')
                    expect(brand).to_be_visible()
                    expect(brand).to_have_attribute('src','/static/icons/datalens-logo.png?v=1')
                    assert brand.evaluate("el=>el.complete && el.naturalWidth === 96")
                    scroll_locator.evaluate('(el) => el.scrollTop = el.scrollHeight')
                    page.wait_for_timeout(40)
                    assert abs(sidebar_locator.bounding_box()['y']) < 1
                    assert abs(sidebar_locator.bounding_box()['width'] - 252) < 1.5
                    # Empty library states need not overflow; long states must scroll without moving the sidebar.
                    assert scroll_locator.evaluate('(el) => el.scrollHeight <= el.clientHeight + 1 || el.scrollTop > 0'), route
                    assert page.evaluate('document.documentElement.scrollWidth <= window.innerWidth')
                    assert page.locator('.page-inner').evaluate("el=>getComputedStyle(el).maxWidth") == '1180px'
                    assert page.locator('.page-header h1').evaluate("el=>getComputedStyle(el).fontSize") == '22px'
                    assert scroll_locator.evaluate("el=>getComputedStyle(el).scrollbarWidth") == 'thin'
                    assert page.evaluate("getComputedStyle(document.documentElement).getPropertyValue('--control-height').trim()") == '36px'
                    assert page.evaluate("getComputedStyle(document.documentElement).getPropertyValue('--menu-row-height').trim()") == '32px'

                # F4.6: secondary pages at narrow and short viewport sizes.
                for width, height in [(320, 568), (390, 844), (844, 390), (768, 600)]:
                    page.set_viewport_size({'width': width, 'height': height})
                    for route in ('/settings', '/sources', '/evaluation'):
                        page.goto(base_url + route)
                        inner = page.locator('.page-inner')
                        expect(inner).to_be_visible()
                        assert inner.evaluate('(el)=>el.scrollWidth <= el.clientWidth + 1'), (route, width, height)
                        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth + 1'), (route, width, height)
                # 3. Settings configuration & persistence roundtrip back to DataLens homepage
                page.set_viewport_size({'width': 1440, 'height': 900})
                page.goto(base_url + '/#analysis')
                page.get_by_role('button', name='选择模型', exact=True).click()
                expect(page.locator('#model-menu')).to_be_visible()
                menu_style = page.locator('#model-menu').evaluate("el=>{const s=getComputedStyle(el);return [s.padding,s.borderRadius,s.boxShadow]}")
                assert menu_style[0:2] == ['5px','12px']
                assert page.locator('#model-menu .composer-picker-item').first.evaluate("el=>getComputedStyle(el).minHeight") == '32px'
                page.get_by_role('link', name='配置自定义模型', exact=True).click()
                expect(page.get_by_role('heading', name='系统设置', exact=True)).to_be_visible()

                page.get_by_role('button', name='添加供应商', exact=True).click()
                expect(page.locator('#provider-create-dialog')).to_be_visible()
                page.locator('#provider-name').fill('Local Lab')
                provider_picker = page.locator('.dl-select').filter(has=page.locator('#model-provider')).locator('.dl-select-trigger')
                assert provider_picker.evaluate("el=>getComputedStyle(el).borderRadius") == page.locator('#provider-name').evaluate("el=>getComputedStyle(el).borderRadius") == '8px'
                provider_picker.click()
                expect(page.get_by_role('option', name='OpenAI 兼容')).to_have_attribute('aria-selected','true')
                provider_picker.press('Escape')
                expect(provider_picker).to_have_attribute('aria-expanded','false')
                # F4.1: motion never owns selection or modal state.
                page.emulate_media(reduced_motion='no-preference')
                for _ in range(3):
                    provider_picker.click()
                    menu = page.locator('.dl-select-menu')
                    expect(menu).to_be_visible()
                    assert menu.evaluate("(el)=>getComputedStyle(el).animationName") == 'dl-menu-enter'
                    placement = menu.get_attribute('data-placement')
                    assert placement in ('above','below','overlay')
                    expect(provider_picker).to_have_attribute('data-menu-placement', placement)
                    page.wait_for_function("""() => {
                        const menu=document.querySelector('.dl-select-menu');
                        const trigger=document.querySelector('.dl-select-trigger[aria-expanded=true]');
                        const rotate=getComputedStyle(trigger.querySelector('.dl-select-chevron')).rotate;
                        return menu.dataset.placement==='above' ? rotate==='180deg' : ['none','0deg'].includes(rotate);
                    }""")
                    provider_picker.press('Escape')
                    expect(menu).to_have_count(0)
                    expect(provider_picker).to_be_focused()
                page.emulate_media(reduced_motion='reduce')
                provider_picker.click()
                menu = page.locator('.dl-select-menu')
                expect(menu).to_be_visible()
                assert menu.evaluate("(el)=>getComputedStyle(el).animationName") == 'none'
                assert page.locator('#provider-create-dialog').evaluate("(el)=>getComputedStyle(el).animationName") == 'none'
                provider_picker.press('Escape')
                expect(menu).to_have_count(0)
                expect(page.locator('#provider-create-dialog')).to_be_visible()
                page.emulate_media(reduced_motion='no-preference')
                page.locator('#model-provider').select_option('openai')
                page.locator('#model-base-url').fill('http://127.0.0.1:3425/v1')
                page.locator('#model-api-key').fill('fake-browser-test-key')
                page.get_by_role('button', name='获取模型列表', exact=True).click()
                expect(page.locator('#discovery-panel')).to_be_visible()
                page.get_by_role('checkbox', name='导入 demo-custom-model', exact=True).check()
                page.get_by_role('checkbox', name='导入 demo-second-model', exact=True).check()
                page.get_by_role('button', name='导入所选模型（2）', exact=True).click()
                expect(page.locator('#discovery-panel')).not_to_be_visible()
                expect(page.locator('#provider-create-dialog')).to_be_visible()
                page.get_by_role('button', name='获取模型列表', exact=True).click()
                expect(page.locator('#discovery-list input').first).to_have_attribute('aria-label','导入 demo-custom-model')
                expect(page.get_by_role('checkbox', name='导入 demo-custom-model', exact=True)).to_be_disabled()
                expect(page.get_by_role('checkbox', name='导入 demo-custom-model', exact=True)).to_be_checked()
                page.locator('#discovery-search').fill('third')
                expect(page.locator('#discovery-list input')).to_have_count(1)
                third_checkbox = page.get_by_role('checkbox', name='导入 demo-third-model', exact=True)
                third_checkbox.evaluate("el=>el.dataset.f44Identity='original'")
                page.locator('#select-discovered').click()
                expect(third_checkbox).to_be_checked()
                expect(third_checkbox).to_have_attribute('data-f44-identity','original')
                page.locator('#select-discovered').click()
                expect(third_checkbox).not_to_be_checked()
                expect(third_checkbox).to_have_attribute('data-f44-identity','original')
                expect(page.locator('#select-discovered')).to_be_focused()
                page.locator('#cancel-discovery').click()
                expect(page.locator('#configured-model-list .configured-model-row')).to_have_count(2)
                page.get_by_role('button', name='保存供应商', exact=True).click()
                expect(page.locator('#provider-create-dialog')).not_to_be_visible()
                expect(page.locator('#save-model-settings')).to_have_attribute('aria-busy','false')
                expect(page.locator('#model-settings-feedback')).to_contain_text('供应商已保存')
                expect(page.locator('#model-settings-feedback .dl-feedback-close')).to_be_visible()
                page.locator('#model-settings-feedback .dl-feedback-close').click()
                expect(page.locator('#model-settings-feedback')).to_be_hidden()

                page.get_by_role('button', name='添加供应商', exact=True).click()
                page.locator('#provider-name').fill('Cloud Lab')
                page.locator('#model-base-url').fill('https://example.test/v1')
                page.locator('#model-api-key').fill('fake-cloud-key')
                page.locator('#toggle-batch-models').click()
                expect(page.locator('#batch-model-editor')).to_be_visible()
                page.locator('#batch-model-input').fill('cloud-a, cloud-b, cloud-a')
                expect(page.locator('#batch-model-count')).to_have_text('2 个模型')
                page.locator('#apply-batch').click()
                expect(page.locator('#configured-model-list .configured-model-row')).to_have_count(2)
                page.get_by_role('button', name='保存供应商', exact=True).click()
                expect(page.locator('#model-settings-feedback')).to_contain_text('供应商已保存')
                page.locator('#toggle-batch-models').click()
                page.locator('#batch-model-input').fill('discard-this')
                page.locator('#cancel-batch').click()
                expect(page.locator('#configured-model-list .configured-model-row')).to_have_count(2)
                expect(page.locator('#configured-model-list')).not_to_contain_text('discard-this')
                page.locator('#add-provider').click()
                page.locator('#provider-name').fill('Discard me')
                page.locator('#cancel-provider-create-footer').click()
                confirm = page.get_by_role('dialog').filter(has_text='放弃未保存的修改？')
                confirm.get_by_role('button', name='取消', exact=True).click()
                expect(page.locator('#provider-create-dialog')).to_be_visible()
                page.locator('#cancel-provider-create-footer').click()
                confirm.get_by_role('button', name='放弃修改', exact=True).click()
                expect(page.locator('#provider-create-dialog')).not_to_be_visible()
                expect(page.locator('#provider-name')).to_have_value('Cloud Lab')
                page.locator('#settings-tab-defaults').click()
                expect(page.locator('#settings-runtime-status')).to_have_text('已连接')
                expect(page.locator('#settings-model-total')).to_have_text('4')
                assert page.locator('.page-inner').evaluate('(el)=>getComputedStyle(el).maxWidth') == '1180px'

                page.get_by_role('link', name='DataLens 首页', exact=True).click()
                expect(page.locator('#analysis')).to_be_visible()
                page.get_by_role('button', name='选择模型', exact=True).click()
                page.get_by_role('button', name='Local Lab：demo-custom-model', exact=True).click()
                expect(page.locator('#current-model-name')).to_have_text('demo-custom-model')
                page.reload()
                expect(page.locator('#current-model-name')).to_have_text('demo-custom-model')

                # 4. Route P1 SQLite persistence: custom dataset group + pin + section collapse
                page.locator('#create-group-btn').click()
                page.locator('.datalens-dialog-input').fill('年度经营分析')
                page.locator('.datalens-dialog button[type="submit"]').click()
                expect(page.locator('.sidebar-folder-name', has_text='年度经营分析')).to_be_visible()

                # Assign & pin session via sidebar menu
                recent_group = page.locator('.sidebar-group[data-group-key="recent"]')
                pinned_group = page.locator('.sidebar-group[data-group-key="pinned"]')
                pinned_title = recent_group.locator('.session-title').first.inner_text()
                recent_group.locator('.session-row-more').first.click()
                page.get_by_role('menuitem', name='置顶会话').click()
                expect(pinned_group.get_by_role('button', name=pinned_title, exact=True)).to_be_visible()
                expect(recent_group.get_by_role('button', name=pinned_title, exact=True)).to_have_count(0)
                recent_toggle = recent_group.get_by_role('button', name='会话列表', exact=True)
                recent_toggle.click()
                expect(recent_toggle).to_have_attribute('aria-expanded', 'false')
                recent_toggle.click()
                expect(recent_toggle).to_have_attribute('aria-expanded', 'true')

                pinned_group.locator('.session-row-more').click()
                page.get_by_role('menuitem', name='归类到数据集…').click()
                page.locator('.datalens-dialog button[type="submit"]').click()
                expect(page.locator('.sidebar-group[data-group-key="datasets"] .sidebar-folder .session-link')).to_have_count(1)

                page.reload()
                expect(page.locator('.sidebar-group[data-group-key="pinned"] .session-link')).to_have_count(1)
                expect(page.locator('.sidebar-group[data-group-key="datasets"] .sidebar-folder .session-link')).to_have_count(1)
                expect(recent_group.get_by_role('button', name=pinned_title, exact=True)).to_have_count(0)

                # Delete group must NOT delete the conversation
                page.locator('.folder-row-more').first.click()
                page.get_by_role('menuitem', name='删除数据集分组').click()
                page.locator('.datalens-dialog button[type="submit"]').click()
                expect(page.locator('.sidebar-folder')).to_have_count(0)
                expect(recent_group.locator('.session-link')).to_have_count(3)
                pinned_group.locator('.session-row-more').click()
                page.get_by_role('menuitem', name='取消置顶').click()
                expect(pinned_group.locator('.session-link')).to_have_count(0)
                expect(recent_group.get_by_role('button', name=pinned_title, exact=True)).to_be_visible()
                expect(recent_group.locator('.session-link')).to_have_count(4)

                # 5. Single Authoritative Evidence Container + Right 3-Tab Inspector + 6 Exports
                recent_group.get_by_role('button', name='哪个城市的销售额最高？', exact=True).click()
                expect(page.locator('.chat-turn')).to_have_count(2)
                expect(page.locator('#messages .raw-result-details')).to_have_count(0)
                expect(page.locator('#messages .sql-details')).to_have_count(0)
                expect(page.locator('#messages .query-chart-card')).to_have_count(0)
                expect(page.locator('.evidence-bar')).to_have_count(2)
                assert not calls, 'Restoring history must not call the model'

                first_turn = page.locator('.chat-turn').first
                first_turn.locator('.evidence-bar').get_by_role('button', name='图表').click()
                expect(page.locator('#inspector-panel')).to_be_visible()
                expect(page.locator('#inspector-panel .query-chart-card')).to_have_count(1)
                expect(page.locator('#inspector-turn-label')).to_have_text('第 1 / 2 轮')
                expect(page.locator('.inspector-readonly-badge')).to_have_count(0)
                assert page.locator('#inspector-turn-label').evaluate("el=>getComputedStyle(el).whiteSpace") == 'nowrap'

                def download_file(locator, extension):
                    with page.expect_download() as event:
                        locator.click()
                    download = event.value
                    assert download.suggested_filename.startswith('sql-analyst-agent-analysis-'), download.suggested_filename
                    assert download.suggested_filename.endswith(extension), download.suggested_filename
                    return Path(download.path()).read_bytes()

                chart = page.locator('#inspector-panel .query-chart-card').first
                assert download_file(chart.get_by_role('button', name='下载 revenue_cny PNG'), '.png').startswith(b'\x89PNG\r\n\x1a\n')
                chart_svg = download_file(chart.get_by_role('button', name='下载 revenue_cny SVG'), '.svg')
                assert b'<svg ' in chart_svg and b'DataLens' in chart_svg

                # Switch to Results tab for CSV and AI Table XLSX
                page.locator('#inspector-panel [data-tab="results"]').click()
                assert '广州' in download_file(page.locator('#inspector-panel').get_by_role('button', name='下载 CSV'), '.csv').decode('utf-8-sig')
                xlsx_bytes = download_file(page.locator('#inspector-panel').get_by_role('button', name='下载 AI 整理的表格 1 Excel'), '.xlsx')
                wb = load_workbook(io.BytesIO(xlsx_bytes))
                assert [list(row) for row in wb.active.values] == [['月份', '客单价', '环比变化'], ['2025-02', '¥500.61', '+20.8%']]
                wb.close()

                # Report exports (HTML & MD)
                for label, extension in [('HTML 报告（可另存 PDF）', '.html'), ('Markdown 报告', '.md')]:
                    page.locator('#inspector-export-btn').click()
                    payload = download_file(page.get_by_role('button', name=label), extension)
                    assert '广州' in payload.decode('utf-8')
                    if extension == '.html':
                        assert b'<svg ' in payload and b'report-charts' in payload

                # Switch to SQL & Execution tab
                page.locator('#inspector-panel [data-tab="sql"]').click()
                expect(page.locator('#inspector-panel .sql-card')).to_have_count(1)
                assert not calls

                # 6. Responsive Breakpoints Matrix (1920 / 1440 / 1280 / 1216 / 1215 / 1024 / 1016 / 1015 / 768 / 390)
                for w, h, expected_sidebar, expected_mode in [
                    (1920, 1080, 'expanded', 'docked'),
                    (1440, 900, 'expanded', 'docked'),
                    (1280, 800, 'expanded', 'docked'),
                    (1216, 800, 'expanded', 'docked'),
                    (1215, 800, 'collapsed', 'docked'),
                    (1024, 768, 'collapsed', 'docked'),
                    (1016, 768, 'collapsed', 'docked'),
                    (1015, 768, 'expanded', 'sheet'),
                    (768, 900, 'drawer', 'sheet'),
                    (390, 844, 'drawer', 'sheet'),
                ]:
                    page.set_viewport_size({'width': w, 'height': h})
                    page.wait_for_timeout(40)
                    attrs = page.evaluate("""() => {
                        const s = document.getElementById('app-shell');
                        return {
                            sidebar: s.dataset.sidebarEffective,
                            mode: s.dataset.inspectorMode,
                            ox: document.documentElement.scrollWidth - window.innerWidth
                        };
                    }""")
                    assert attrs['sidebar'] == expected_sidebar, (w, attrs)
                    assert attrs['mode'] == expected_mode, (w, attrs)
                    assert attrs['ox'] <= 0, (w, attrs)

                # F4.2: docked splitter supports keyboard and captured pointer; only final width persists.
                page.set_viewport_size({'width': 1440, 'height': 900})
                splitter = page.locator('#inspector-resizer')
                expect(splitter).to_be_visible()
                expect(page.locator('#toggle-inspector-btn')).to_have_attribute('aria-expanded','true')
                original_width = int(splitter.get_attribute('aria-valuenow'))
                original_pref = page.evaluate("localStorage.getItem('datalens:v2:inspector-width')")
                splitter.focus()
                splitter.press('Home')
                expect(splitter).to_have_attribute('aria-valuenow','420')
                splitter.press('ArrowLeft')
                expect(splitter).to_have_attribute('aria-valuenow','436')
                assert page.evaluate("localStorage.getItem('datalens:v2:inspector-width')") == '436'
                page.wait_for_timeout(250)
                rect = splitter.bounding_box()
                x, y = rect['x']+rect['width']/2, rect['y']+rect['height']/2
                page.mouse.move(x,y)
                page.mouse.down()
                page.mouse.move(x-48,y,steps=5)
                expect(splitter).to_have_class(re.compile('is-dragging'))
                assert page.evaluate("localStorage.getItem('datalens:v2:inspector-width')") == '436'
                page.mouse.up()
                expect(splitter).not_to_have_class(re.compile('is-dragging'))
                assert int(page.evaluate("localStorage.getItem('datalens:v2:inspector-width')")) > 436
                page.evaluate("([w,p])=>{if(p===null)localStorage.removeItem('datalens:v2:inspector-width');else localStorage.setItem('datalens:v2:inspector-width',p)}", [original_width,original_pref])
                # Return to the mobile sheet for the existing mutual-exclusion checks.
                page.set_viewport_size({'width':390,'height':844})
                expect(splitter).to_be_hidden()

                # Mutual exclusion on 390x844 mobile
                expect(page.locator('#inspector-panel')).to_be_visible()
                page.locator('#inspector-close').click()
                expect(page.locator('#inspector-panel')).to_be_hidden()
                page.locator('#open-sidebar').click()
                expect(page.locator('#app-shell')).to_have_attribute('data-drawer-open', 'true')
                expect(page.locator('#inspector-panel')).to_be_hidden()
                page.locator('#sidebar-overlay').click(position={'x': page.viewport_size['width'] - 16, 'y': 40})
                expect(page.locator('#sidebar-overlay')).to_be_hidden()

                # Long model labels must not push the composer outside the viewport.
                for width, height in [(320,568),(390,844),(844,390)]:
                    page.set_viewport_size({'width':width,'height':height})
                    page.locator('#current-model-name').evaluate("el=>el.textContent='provider/'+'long-model-id-'.repeat(20)")
                    assert page.locator('.composer-toolbar').evaluate('(el)=>el.scrollWidth<=el.clientWidth+1')
                    page.locator('#current-model').click()
                    menu=page.locator('#model-menu')
                    expect(menu).to_be_visible()
                    page.wait_for_timeout(220)
                    rect=menu.bounding_box()
                    assert rect and rect['x']>=0 and rect['y']>=0 and rect['x']+rect['width']<=width+1 and rect['y']+rect['height']<=height+1, (width,height,rect)
                    page.keyboard.press('Escape')
                    expect(menu).to_be_hidden()
                    expect(page.locator('#current-model')).to_be_focused()
                # Restore desktop and confirm the manual sidebar preference survived the sheet.
                page.set_viewport_size({'width': 1440, 'height': 900})
                expect(page.locator('#app-shell')).to_have_attribute('data-sidebar-effective', 'expanded')

                # 7. Streaming, multi-turn, stop generation & anti-focus-stealing check
                page.locator('#new-session').click()
                expect(page.locator('#chat-empty')).to_be_visible()
                expect(page.locator('#new-session')).to_have_attribute('aria-current', 'page')
                expect(page.locator('.session-link[aria-current="true"]')).to_have_count(0)
                expect(page.locator('#chat-empty-description')).to_be_hidden()
                expect(page.locator('#analysis-suggestions')).to_have_count(0)
                expect(page.locator('#chat-empty h2')).to_have_text('今天想分析什么？')
                assert page.locator('#chat-empty img').evaluate('el=>el.getBoundingClientRect().width') == 56
                for width, height in [(1440,900),(1280,800),(390,844)]:
                    page.set_viewport_size({'width':width,'height':height})
                    bounds=page.evaluate("""() => {
                        const scroll=document.querySelector('#chat-scroll').getBoundingClientRect();
                        const empty=document.querySelector('#chat-empty').getBoundingClientRect();
                        return {offset:Math.abs((empty.top+empty.bottom-scroll.top-scroll.bottom)/2),
                            available:scroll.height, inside:empty.top>=scroll.top && empty.bottom<=scroll.bottom,
                            overflow:document.documentElement.scrollWidth>innerWidth+1};
                    }""")
                    assert bounds['inside'] and not bounds['overflow'], bounds
                    assert bounds['offset'] <= max(40,bounds['available']*0.12), bounds
                page.set_viewport_size({'width':1440,'height':900})
                # Composer controls are embedded; the privacy disclosure lives in the model menu.
                expect(page.locator('.composer-hint')).to_have_count(0)
                expect(page.locator('#current-model .model-dot')).to_have_count(0)
                assert page.locator('#send').evaluate("el=>{const r=el.getBoundingClientRect();return Math.abs(r.width-r.height)<1 && parseFloat(getComputedStyle(el).borderTopLeftRadius)>=r.width/2}")
                expect(page.locator('#chat-source > svg')).to_have_count(0)
                expect(page.locator('#send')).to_be_disabled()
                assert page.locator('#send').evaluate("el=>getComputedStyle(el).cursor") == 'default'
                assert page.locator('.composer-right').evaluate("el=>parseFloat(getComputedStyle(el).gap)") == 14
                expect(page.locator('#source-disclosure')).to_be_hidden()
                assert page.locator('#question').evaluate("el=>el.getBoundingClientRect().height") >= 46
                page.mouse.move(500,40)
                page.locator('#question').focus()
                page.wait_for_function("""() => ['chat-source','current-model'].every(id=>{
                    const s=getComputedStyle(document.getElementById(id));
                    return s.backgroundColor==='rgba(0, 0, 0, 0)' && s.borderTopColor==='rgba(0, 0, 0, 0)';
                })""")
                for trigger_id, menu_id in [('chat-source','source-menu'),('current-model','model-menu')]:
                    trigger=page.locator('#'+trigger_id)
                    trigger.hover()
                    page.wait_for_function("""id=>{
                        const el=document.getElementById(id);
                        const expected=getComputedStyle(document.documentElement).getPropertyValue('--bg-selected').trim();
                        const probe=document.createElement('span');
                        probe.style.backgroundColor=expected;
                        document.body.append(probe);
                        const color=getComputedStyle(probe).backgroundColor;
                        probe.remove();
                        return getComputedStyle(el).backgroundColor===color;
                    }""", arg=trigger_id)
                    page.emulate_media(reduced_motion='no-preference')
                    trigger.hover()
                    page.mouse.down()
                    page.wait_for_function("""id=>Math.abs(parseFloat(getComputedStyle(document.getElementById(id)).scale)-.98)<.001""", arg=trigger_id)
                    page.mouse.up()
                    expect(trigger).to_have_attribute('aria-expanded','true')
                    page.wait_for_function("""id=>['none','1'].includes(getComputedStyle(document.getElementById(id)).scale)""", arg=trigger_id)
                    expect(page.locator('#'+menu_id)).to_be_visible()
                    placement = page.locator('#'+menu_id).get_attribute('data-placement')
                    expect(trigger).to_have_attribute('data-menu-placement', placement)
                    page.wait_for_function("""id=>{
                        const trigger=document.getElementById(id);
                        const rotate=getComputedStyle(trigger.querySelector('.picker-chevron')).rotate;
                        return trigger.dataset.menuPlacement==='above' ? rotate==='180deg' : ['none','0deg'].includes(rotate);
                    }""", arg=trigger_id)
                    if menu_id=='model-menu':
                        expect(page.locator('#source-disclosure')).to_be_visible()
                    page.keyboard.press('Escape')
                    expect(trigger).to_have_attribute('aria-expanded','false')
                    expect(trigger).to_be_focused()
                page.emulate_media(reduced_motion='reduce')
                trigger=page.locator('#current-model')
                trigger.hover()
                page.mouse.down()
                assert trigger.evaluate("el=>['none','1'].includes(getComputedStyle(el).scale)")
                page.mouse.up()
                expect(trigger).to_have_attribute('aria-expanded','true')
                page.keyboard.press('Escape')
                page.emulate_media(reduced_motion='no-preference')
                expect(page.locator('#send')).to_be_disabled()
                page.locator('#question').fill('   ')
                expect(page.locator('#send')).to_be_disabled()
                page.locator('#question').fill('哪个城市的销售额最高？')
                expect(page.locator('#send')).to_be_enabled()
                page.locator('#question').press('Enter')
                expect(page.locator('.live-pill')).to_be_visible()
                expect(page.locator('.chat-turn:not(.pending-turn)')).to_have_count(1)
                expect(page.locator('#chat-empty')).to_be_hidden()
                expect(page.locator('#new-session')).not_to_have_attribute('aria-current', 'page')
                expect(page.locator('.session-link[aria-current="true"]')).to_have_count(1)
                assert page.locator('.chat-inner').evaluate("el=>getComputedStyle(el).justifyContent") != 'center'
                expect(page.locator('.answer-content h2')).to_have_text('分析结论')

                # Brand icon, answer and composer share the same reading edge.
                for width, height in [(1440,900),(1280,800),(390,844),(320,568)]:
                    page.set_viewport_size({'width':width,'height':height})
                    page.wait_for_function("""() => {
                        const turn=document.querySelector('.chat-turn:not(.pending-turn)');
                        const composer=document.querySelector('.composer-box');
                        if(!turn||!composer)return false;
                        const x=composer.getBoundingClientRect().left;
                        const logo=turn.querySelector('.assistant-brand img');
                        const aligned=['.assistant-brand','.answer-content','.evidence-bar','.turn-actions'].every(selector=>{
                            const node=turn.querySelector(selector);
                            return !node||Math.abs(node.getBoundingClientRect().left-x)<=1;
                        });
                        const label=turn.querySelector('.assistant-brand > span');
                        return aligned && logo && label && logo.complete && logo.naturalWidth===96 &&
                            Math.abs(logo.getBoundingClientRect().left-x)<=1 &&
                            label.getBoundingClientRect().left>=logo.getBoundingClientRect().right;
                    }""")
                page.set_viewport_size({'width':1440,'height':900})

                # Switch model & send follow-up while inspecting turn 1 -> no focus stealing
                page.locator('.chat-turn').first.locator('.evidence-bar').get_by_role('button', name='SQL 与执行').click()
                expect(page.locator('#inspector-turn-label')).to_have_text('第 1 / 1 轮')
                page.get_by_role('button', name='选择模型', exact=True).click()
                page.get_by_role('button', name='Cloud Lab：cloud-b', exact=True).click()
                page.locator('#question').fill('这个城市每个月的销售额是多少？')
                page.get_by_role('button', name='发送', exact=True).click()
                expect(page.locator('.chat-turn:not(.pending-turn)')).to_have_count(2)
                # Inspector stays on turn 1 and shows passive banner
                expect(page.locator('#inspector-turn-label')).to_have_text('第 1 / 2 轮')
                expect(page.locator('.inspector-banner')).to_be_visible()
                assert calls[0] == [] and '广州' in calls[1][1]['content']
                assert chosen_models == ['demo-custom-model', 'cloud-b'], chosen_models

                # A long transcript exposes a return-to-latest affordance without affecting the inspector.
                transcript = page.locator('#chat-scroll')
                transcript.evaluate('(el)=>el.scrollTop=0')
                expect(page.locator('#jump-latest')).to_be_visible()
                page.locator('#jump-latest').click()
                expect(page.locator('#jump-latest')).to_be_hidden()
                expect(transcript).to_be_focused()
                assert transcript.evaluate('(el)=>el.scrollHeight-el.clientHeight-el.scrollTop<=2')
                expect(page.locator('#inspector-turn-label')).to_have_text('第 1 / 2 轮')

                # Stop generation preserves input & does not persist aborted turn
                page.locator('#question').fill('停止生成测试')
                send_size = page.locator('#send').bounding_box()
                page.locator('#send').click()
                expect(page.locator('.live-pill')).to_be_visible()
                expect(page.locator('#send')).to_be_hidden()
                expect(page.locator('#stop-answer')).to_have_attribute('aria-label','停止生成')
                stop_size = page.locator('#stop-answer').bounding_box()
                assert abs(send_size['width']-stop_size['width'])<1 and abs(send_size['height']-stop_size['height'])<1
                expect(page.locator('#stop-answer svg')).to_have_count(1)
                assert page.locator('#stop-answer').evaluate("el=>{const r=el.getBoundingClientRect();return Math.abs(r.width-r.height)<1 && parseFloat(getComputedStyle(el).borderTopLeftRadius)>=r.width/2}")
                page.wait_for_function("""() => {
                    const turn=document.querySelector('.pending-turn');
                    const composer=document.querySelector('.composer-box');
                    if(!turn||!composer)return false;
                    const x=composer.getBoundingClientRect().left;
                    const brand=turn.querySelector('.assistant-brand > span');
                    const logo=turn.querySelector('.assistant-brand img');
                    const pill=turn.querySelector('.live-pill');
                    return brand&&pill&&logo&&logo.complete&&logo.naturalWidth===96&&
                        Math.abs(logo.getBoundingClientRect().left-x)<=1&&
                        brand.getBoundingClientRect().left>=logo.getBoundingClientRect().right&&
                        Math.abs(pill.getBoundingClientRect().left-x)<=1;
                }""")
                page.locator('#stop-answer').click()
                expect(page.locator('#question')).to_have_value('停止生成测试')
                expect(page.locator('#stop-answer')).to_be_hidden()
                expect(page.locator('#send')).to_be_enabled()
                expect(page.locator('.pending-turn')).to_have_count(0)
                expect(page.locator('.chat-turn:not(.pending-turn)')).to_have_count(2)
                page.reload()
                expect(page.locator('.chat-turn')).to_have_count(2)

                assert not errors, errors
                browser.close()
            print('DataLens 2.0 browser smoke passed across all breakpoints, Route P1 SQLite persistence, and 6 exports')
        finally:
            server.should_exit = True
            thread.join(5)


if __name__ == '__main__':
    run()
