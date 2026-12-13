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
        release_spa_run = threading.Event()
        parallel_release = {name: threading.Event() for name in ('并行会话A', '并行会话B', '运行中操作校验')}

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
            if question == '跨页流式测试':
                while not release_spa_run.is_set():
                    await asyncio.sleep(.05)
            elif question in parallel_release:
                while not parallel_release[question].is_set():
                    await asyncio.sleep(.05)
            else:
                await asyncio.sleep(30 if question == '停止生成测试' else 0.6)
            emit({'type': 'delta', 'text': a[5:]})
            emit({'type': 'model_end', 'mode': 'stream', 'duration_ms': 600, 'usage': None, 'has_tools': False})
            return {'messages': [{'role': 'assistant', 'content': [SimpleNamespace(type='text', text=a)]}],
                    'executed_sql': sql, 'query_results': results}

        def probe(settings):
            assert settings.api_key == 'fake-browser-test-key'
            assert settings.model in ('demo-custom-model', 'demo-second-model', 'demo-third-model')
            if settings.model == 'demo-third-model':
                raise TimeoutError('test fixture timeout')
            return {'ok': settings.model == 'demo-custom-model'}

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
                    expect(nav.locator('#new-session use')).to_have_attribute('href', '/static/icons/sprite.svg?v=2.0.12#icon-compose')
                    source_icon = nav.locator('a[href="/sources"] .source-nav-icon')
                    expect(source_icon).to_have_count(1)
                    expect(source_icon).to_have_css('width', '18px')
                    expect(source_icon).to_have_css('height', '18px')
                    expect(source_icon.locator('use')).to_have_attribute('href', '/static/icons/sprite.svg?v=2.0.12#icon-source')
                    evaluation_icon = nav.locator('#evaluation-link .evaluation-nav-icon')
                    expect(evaluation_icon).to_have_count(1)
                    expect(evaluation_icon).to_have_css('width', '18px')
                    expect(evaluation_icon).to_have_css('height', '18px')
                    expect(evaluation_icon.locator('use')).to_have_attribute('href', '/static/icons/sprite.svg?v=2.0.12#icon-evaluation')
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

                def assert_collapsed_sidebar():
                    expect(page.locator('.sidebar-header .sidebar-brand')).to_be_hidden()
                    expect(page.locator('.sidebar-search-trigger')).to_be_hidden()
                    expect(page.locator('#open-model-settings .model-dot')).to_have_count(0)
                    assert page.evaluate("""() => {
                        const sidebar = document.querySelector('#sidebar');
                        const footer = sidebar.querySelector('.sidebar-footer');
                        const button = sidebar.querySelector('#sidebar-collapse-btn');
                        const center = el => {
                            const r = el.getBoundingClientRect();
                            return [r.left + r.width / 2, r.top + r.height / 2];
                        };
                        const logo = button.querySelector('.sidebar-collapse-mark');
                        const icon = button.querySelector('.sidebar-collapse-icon');
                        const b = sidebar.getBoundingClientRect();
                        return Math.abs(footer.getBoundingClientRect().bottom - b.bottom) < 1 &&
                            getComputedStyle(footer).borderTopWidth === '1px' &&
                            getComputedStyle(footer).borderTopColor === 'rgba(0, 0, 0, 0)' &&
                            Math.abs(center(button)[0] - center(sidebar)[0]) < 1 &&
                            center(logo).every((value, i) => Math.abs(value - center(icon)[i]) < 1);
                    }""")

                def assert_settings_rotation(collapsed=False):
                    entry = page.locator('#open-model-settings')
                    icon = entry.locator('.settings-icon')
                    expect(icon).to_have_count(1)
                    expect(icon).to_have_css('width', '18px')
                    expect(icon).to_have_css('height', '18px')
                    expect(icon.locator('use')).to_have_attribute('href', '/static/icons/sprite.svg?v=2.0.12#icon-settings')
                    page.mouse.move(500, 40)
                    expect(icon).to_have_css('transform', 'none')
                    before = icon.bounding_box()
                    if collapsed:
                        entry.hover()
                    else:
                        entry.locator('.sidebar-nav-label').hover()
                    expect(icon).to_have_css('transform', 'matrix(0, 1, -1, 0, 0, 0)')
                    after = icon.bounding_box()
                    assert all(abs(before[key] - after[key]) < 1 for key in ('x', 'y', 'width', 'height'))
                    page.mouse.move(500, 40)
                    expect(icon).to_have_css('transform', 'none')

                # 1. DataLens 2.0 unified sidebar & CSS @layer tokens on homepage
                assert_sidebar_nav()
                expect(page.locator('#open-model-settings')).to_have_attribute('aria-label', '设置')
                expect(page.locator('#open-model-settings .model-dot')).to_have_count(0)
                assert page.locator('.sidebar-footer').evaluate("el => getComputedStyle(el).borderTopColor === 'rgba(0, 0, 0, 0)'")
                # Sidebar entries share press feedback in expanded and collapsed layouts.
                page.emulate_media(reduced_motion='no-preference')
                assert_settings_rotation()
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
                assert abs(sidebar_box['width'] - 294) < 1.5, sidebar_box
                assert page.evaluate("getComputedStyle(document.documentElement).getPropertyValue('--chat-max-width').trim()") == '800px'
                expect(page.locator('#sidebar')).to_contain_text('DataLens')
                expect(page.locator('.session-link')).to_have_count(4)
                expect(page.locator('.session-link svg')).to_have_count(0)
                section_order = page.locator('#session-list > .sidebar-group .sidebar-group-toggle')
                expect(section_order).to_have_text(['置顶', '数据集', '会话列表'])

                # Collapse & expand sidebar; action-specific glyphs share the same custom tooltip.
                toggle_icon = page.locator('#sidebar-collapse-btn .sidebar-collapse-icon')
                expect(toggle_icon).to_have_css('width', '18px')
                expect(toggle_icon).to_have_css('height', '18px')
                expect(toggle_icon.locator('use')).to_have_attribute('href', '/static/icons/sprite.svg?v=2.0.12#icon-sidebar-collapse')
                expect(page.locator('#sidebar-collapse-btn')).to_have_attribute('aria-expanded','true')
                expect(page.locator('#sidebar-collapse-btn')).to_have_attribute('aria-label','显示/隐藏侧边栏')
                page.locator('#sidebar-collapse-btn').hover()
                expect(page.locator('.sidebar-tooltip')).to_have_text('显示/隐藏侧边栏')
                page.locator('#sidebar-collapse-btn').click()
                expect(page.locator('#sidebar-collapse-btn')).to_have_attribute('aria-expanded','false')
                expect(page.locator('#sidebar-collapse-btn')).to_have_attribute('aria-label','显示/隐藏侧边栏')
                page.wait_for_timeout(220)
                assert abs(page.locator('#sidebar').bounding_box()['width'] - 52) < 1.5
                assert_sidebar_nav()
                assert_collapsed_sidebar()
                assert_settings_rotation(collapsed=True)
                collapse = page.locator('#sidebar-collapse-btn')
                mark = collapse.locator('.sidebar-collapse-mark')
                glyph = collapse.locator('.sidebar-collapse-icon')
                expect(mark).to_have_css('opacity', '1')
                expect(glyph).to_have_css('opacity', '0')
                collapse.hover()
                expect(mark).to_have_css('opacity', '0')
                expect(glyph).to_have_css('opacity', '1')
                expect(glyph.locator('use')).to_have_attribute('href', '/static/icons/sprite.svg?v=2.0.12#icon-sidebar-expand')
                expect(page.locator('.sidebar-tooltip')).to_have_text('显示/隐藏侧边栏')
                page.locator('#sidebar-collapse-btn').click()
                page.wait_for_timeout(220)
                assert abs(page.locator('#sidebar').bounding_box()['width'] - 294) < 1.5
                expect(page.locator('#sidebar-collapse-btn')).to_have_attribute('aria-expanded','true')
                expect(mark).to_be_hidden()
                expect(glyph.locator('use')).to_have_attribute('href', '/static/icons/sprite.svg?v=2.0.12#icon-sidebar-collapse')

                # Shared sidebar resizing: pointer capture, threshold, remembered width and cancellation.
                sidebar_resizer = page.locator('#sidebar-resizer')
                expect(sidebar_resizer).to_have_attribute('aria-valuenow', '294')
                rect = sidebar_resizer.bounding_box()
                page.mouse.move(rect['x']+3, rect['y']+200)
                page.mouse.down()
                page.mouse.move(rect['x']+43, rect['y']+200, steps=4)
                expect(sidebar_resizer).to_have_attribute('aria-valuenow', '334')
                assert page.evaluate("localStorage.getItem('datalens:v2:sidebar-width')") is None
                page.mouse.up()
                assert page.evaluate("localStorage.getItem('datalens:v2:sidebar-width')") == '334'
                rect = sidebar_resizer.bounding_box()
                page.mouse.move(rect['x']+3, rect['y']+200)
                page.mouse.down()
                page.mouse.move(140, rect['y']+200, steps=6)
                expect(page.locator('#app-shell')).to_have_attribute('data-sidebar-effective','collapsed')
                page.mouse.up()
                expect(sidebar_resizer).to_have_attribute('aria-valuenow','52')
                assert page.evaluate("localStorage.getItem('datalens:v2:sidebar-width')") == '334'
                collapse.click()
                page.wait_for_timeout(220)
                expect(sidebar_resizer).to_have_attribute('aria-valuenow','334')
                sidebar_resizer.focus()
                sidebar_resizer.press('ArrowLeft')
                expect(sidebar_resizer).to_have_attribute('aria-valuenow','318')
                # Cancel a preview without committing its width.
                page.wait_for_timeout(220)
                rect = sidebar_resizer.bounding_box()
                page.mouse.move(rect['x']+3, rect['y']+200)
                page.mouse.down()
                page.mouse.move(rect['x']+35, rect['y']+200)
                page.keyboard.press('Escape')
                page.mouse.up()
                expect(sidebar_resizer).to_have_attribute('aria-valuenow','318')
                assert page.evaluate("localStorage.getItem('datalens:v2:sidebar-width')") == '318'
                # Resize state survives secondary-page navigation and reload.
                page.locator('#evaluation-link').click()
                page.wait_for_url(base_url + '/evaluation')
                expect(sidebar_resizer).to_have_attribute('aria-valuenow','318')
                page.reload()
                expect(sidebar_resizer).to_have_attribute('aria-valuenow','318')
                page.get_by_role('link', name='DataLens 首页', exact=True).click()
                page.wait_for_url(base_url + '/#analysis')
                sidebar_resizer.press('Home')
                expect(sidebar_resizer).to_have_attribute('aria-valuenow','52')
                collapse.click()
                expect(sidebar_resizer).to_have_attribute('aria-valuenow','318')
                # Restore default width for remaining layout assertions.
                page.evaluate("localStorage.setItem('datalens:v2:sidebar-width','294')")
                page.reload()
                expect(page.locator('#sidebar-resizer')).to_have_attribute('aria-valuenow','294')
                expect(page.locator('.sidebar-header .sidebar-brand')).to_be_visible()
                expect(page.locator('.sidebar-search-trigger')).to_be_visible()
                search_icon = page.locator('.sidebar-search-trigger .search-icon')
                expect(search_icon).to_have_css('width', '18px')
                expect(search_icon).to_have_css('height', '18px')
                expect(search_icon.locator('use')).to_have_attribute('href', '/static/icons/sprite.svg?v=2.0.12#icon-search')
                session_search = page.locator('#session-search')
                was_search_visible = session_search.is_visible()
                if not was_search_visible:
                    page.locator('.sidebar-search-trigger').click()
                expect(session_search).to_be_visible()
                session_search_icon = page.locator('.search-field').filter(has=session_search).locator('.search-icon')
                expect(session_search_icon).to_be_visible()
                expect(session_search_icon).to_have_css('width', '18px')
                expect(session_search_icon.locator('use')).to_have_attribute('href', '/static/icons/sprite.svg?v=2.0.12#icon-search')
                if not was_search_visible:
                    page.locator('.sidebar-search-trigger').click()
                group = page.locator('.sidebar-group[data-group-key="datasets"]')
                toggle = group.locator('.sidebar-group-toggle')
                for _ in range(2):
                    before = toggle.get_attribute('aria-expanded')
                    toggle.click()
                    expect(toggle).to_have_attribute('aria-expanded', 'false' if before == 'true' else 'true')

                for key, action_id in [('datasets', 'create-group-btn'), ('pinned', None),
                                       ('recent', 'sidebar-recent-new-session')]:
                    section = page.locator(f'.sidebar-group[data-group-key="{key}"]')
                    header = section.locator('.sidebar-group-header')
                    arrow = header.locator('.sidebar-group-chevron')
                    action = header.locator('#' + action_id) if action_id else None
                    page.mouse.move(500, 40)
                    expect(arrow).to_have_css('opacity', '0')
                    if action is not None:
                        expect(action).to_have_css('pointer-events', 'none')
                    header.hover()
                    expect(arrow).to_have_css('opacity', '1')
                    if action is not None:
                        expect(action).to_have_css('opacity', '1')
                        expect(action).to_have_css('pointer-events', 'auto')
                    section.locator('.sidebar-fold-content').hover()
                    expect(arrow).to_have_css('opacity', '1')
                    if action is not None:
                        expect(action).to_have_css('opacity', '0')
                        expect(action).to_have_css('pointer-events', 'none')
                recent_shortcut = page.locator('#sidebar-recent-new-session')
                expect(recent_shortcut.locator('use')).to_have_attribute('href', '/static/icons/sprite.svg?v=2.0.12#icon-compose')
                page.mouse.move(500, 40)
                page.get_by_role('button', name='会话列表', exact=True).press('Tab')
                expect(recent_shortcut).to_be_focused()
                expect(recent_shortcut).to_have_css('opacity', '1')

                # SPA navigation: document/sidebar/workspace identity and unchanged draft.
                expect(page.locator('#app-shell')).to_have_attribute('data-navigation', 'spa')
                expect(page.locator('#question')).to_be_enabled()
                question = page.locator('#question')
                prompt_prefix = '向数据源提问'
                wrapped_prompt = prompt_prefix + '1' * 350
                question.fill(wrapped_prompt)
                question.press('ControlOrMeta+Home')
                question.press('End')
                assert len(prompt_prefix) < question.evaluate('el => el.selectionStart') < len(wrapped_prompt)
                question.press('ControlOrMeta+End')
                question.press('Shift+Enter')
                expect(question).to_have_value(wrapped_prompt + '\n')
                page.locator('#question').fill('跨页保留的未发送草稿')
                page.evaluate("""() => {
                    window.__spaDocument = document;
                    window.__spaSidebar = document.querySelector('#sidebar');
                    window.__spaQuestion = document.querySelector('#question');
                }""")
                document_requests = []
                page.on('request', lambda req: document_requests.append(req.url) if req.resource_type == 'document' else None)

                def assert_same_spa_document():
                    assert page.evaluate("""() => window.__spaDocument === document &&
                        window.__spaSidebar === document.querySelector('#sidebar')""")
                    assert not document_requests, document_requests

                page.locator('#sidebar-collapse-btn').click()
                expect(page.locator('#app-shell')).to_have_attribute('data-sidebar-effective', 'collapsed')
                page.wait_for_timeout(220)
                for target, route in [('#sidebar a[href="/sources"]', '/sources'),
                                      ('#evaluation-link', '/evaluation')]:
                    expect(page.locator('#new-session')).to_be_enabled()
                    page.locator(target).click()
                    page.wait_for_url(base_url + route)
                    expect(page.locator('#app-shell')).to_have_attribute('data-sidebar-effective', 'collapsed')
                    assert_same_spa_document()
                    page.wait_for_timeout(180)
                    assert abs(page.locator('#sidebar').bounding_box()['width'] - 52) < 1.5
                    assert_collapsed_sidebar()
                page.locator('#open-model-settings').click()
                expect(page.locator('#settings-modal')).to_be_visible()
                page.wait_for_url(base_url + '/evaluation')
                assert_same_spa_document()
                page.get_by_role('button', name='关闭设置', exact=True).click()
                expect(page.locator('#settings-modal')).to_have_count(0)
                page.emulate_media(reduced_motion='reduce')
                expect(page.locator('#new-session')).to_be_enabled()
                for route in ('/sources', '/#analysis'):
                    page.go_back()
                    page.wait_for_url(base_url + route)
                expect(page.locator('#question')).to_have_value('跨页保留的未发送草稿')
                assert page.evaluate("window.__spaQuestion===document.querySelector('#question')")
                assert_same_spa_document()
                expect(page.locator('#app-shell')).to_have_attribute('data-sidebar-effective', 'collapsed')
                expect(page.locator('#new-session')).to_be_enabled()
                page.locator('#new-session').click()
                expect(page.locator('#question')).to_have_value('')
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
                    expect(brand).to_have_attribute('src','/static/icons/datalens-logo.svg?v=1')
                    assert brand.evaluate("el=>el.complete && el.naturalWidth === 32 && el.naturalHeight === 32")
                    scroll_locator.evaluate('(el) => el.scrollTop = el.scrollHeight')
                    page.wait_for_timeout(40)
                    assert abs(sidebar_locator.bounding_box()['y']) < 1
                    assert abs(sidebar_locator.bounding_box()['width'] - 294) < 1.5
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
                expect(page.locator('#model-menu .composer-picker-title')).to_have_text('模型')
                expect(page.locator('#model-menu #source-disclosure')).to_have_count(0)
                expect(page.locator('#model-menu .composer-model-disclosure')).to_have_count(0)
                menu_style = page.locator('#model-menu').evaluate("el=>{const s=getComputedStyle(el);return [s.padding,s.borderRadius,s.boxShadow]}")
                assert menu_style[0:2] == ['5px','12px']
                # A clean test profile has no model providers yet; verify the empty state
                # here instead of assuming a model row exists before configuration.
                expect(page.locator('#model-menu-list .model-menu-empty')).to_be_visible()
                expect(page.locator('#model-menu .composer-picker-item')).to_have_count(0)
                page.get_by_role('link', name='配置自定义模型', exact=True).click()
                expect(page.get_by_role('heading', name='设置', exact=True)).to_be_visible()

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
                # Model discovery is a cancellable read, not a whole-editor write lock.
                page.evaluate("""() => {
                    const original=window.fetch;
                    window.__restoreDiscoveryFetch=()=>{window.fetch=original;};
                    window.fetch=(path,options)=>String(path).endsWith('/api/model-catalog/discover')
                      ? new Promise((resolve,reject)=>options.signal.addEventListener('abort',()=>reject(options.signal.reason),{once:true}))
                      : original(path,options);
                }""")
                page.get_by_role('button', name='获取模型列表', exact=True).click()
                expect(page.locator('#discover-models')).to_have_attribute('aria-busy','true')
                expect(page.locator('#provider-name')).to_be_enabled()
                expect(page.locator('#save-model-settings')).to_be_enabled()
                expect(page.locator('#model-settings-feedback')).to_be_hidden()
                name_before_discovery = page.locator('#provider-name').input_value()
                page.locator('#provider-name').fill(name_before_discovery + ' temp')
                expect(page.locator('#discover-models')).to_have_attribute('aria-busy','false')
                expect(page.locator('#discovery-panel')).not_to_be_visible()
                page.locator('#provider-name').fill(name_before_discovery)
                page.evaluate('window.__restoreDiscoveryFetch()')
                page.get_by_role('button', name='获取模型列表', exact=True).click()
                expect(page.locator('#discovery-panel')).to_be_visible()
                expect(page.locator('#discovery-panel .settings-modal-head h2')).to_have_text('选择模型')
                expect(page.locator('#discovery-panel .settings-modal-head p')).to_have_count(0)
                expect(page.locator('#cancel-discovery')).to_have_count(0)
                expect(page.locator('#import-discovered')).to_be_enabled()
                page.locator('#import-discovered').click()
                expect(page.locator('#discovery-test-notice')).to_have_text('没有需要导入的模型')
                expect(page.locator('#discovery-panel')).to_be_visible()
                page.locator('#close-discovery').click()
                expect(page.locator('#discovery-panel')).not_to_be_visible()
                page.get_by_role('button', name='获取模型列表', exact=True).click()
                expect(page.locator('#discovery-panel')).to_be_visible()
                discovery_search_icon = page.locator('.search-field').filter(has=page.locator('#discovery-search')).locator('.search-icon')
                expect(discovery_search_icon).to_be_visible()
                expect(discovery_search_icon).to_have_css('width', '18px')
                expect(discovery_search_icon.locator('use')).to_have_attribute('href', '/static/icons/sprite.svg?v=2.0.12#icon-search')
                expect(page.locator('#discovery-panel .discovery-list-head')).to_have_count(0)
                expect(page.locator('#discovery-list .discovery-model-status')).to_have_count(0)
                expect(page.locator('#discovery-list .discovery-group')).to_have_count(2)
                assert page.locator('#discovery-list').evaluate("""el => {
                    const [left,right] = [...el.children].map(group=>group.getBoundingClientRect());
                    return left.right <= right.left + 1 && Math.abs(left.top-right.top)<2;
                }""")
                expect(page.locator('#discovery-only-available')).to_be_enabled()
                page.locator('#discovery-only-available').click()
                expect(page.locator('#discovery-test-notice')).to_have_text('请先测试模型')
                expect(page.locator('#discovery-test-notice')).to_be_hidden(timeout=3500)
                expect(page.locator('#discovery-list input')).to_have_count(0)
                first_model = page.get_by_role('button', name='选择模型 demo-custom-model', exact=True)
                first_model.focus()
                first_model.press('Space')
                expect(first_model).to_have_attribute('aria-pressed','true')
                first_model.press('Enter')
                expect(first_model).to_have_attribute('aria-pressed','false')
                page.get_by_role('button', name='选择模型 demo-custom-model', exact=True).click()
                page.get_by_role('button', name='选择模型 demo-second-model', exact=True).click()
                page.get_by_role('button', name='应用', exact=True).click()
                expect(page.locator('#discovery-panel')).not_to_be_visible()
                expect(page.locator('#provider-create-dialog')).to_be_visible()
                page.get_by_role('button', name='获取模型列表', exact=True).click()
                expect(page.locator('#discovery-list .discovery-option').first).to_have_attribute('aria-label','选择模型 demo-custom-model')
                expect(page.get_by_role('button', name='选择模型 demo-custom-model', exact=True)).to_be_enabled()
                expect(page.get_by_role('button', name='选择模型 demo-custom-model', exact=True)).to_have_attribute('aria-pressed','true')
                page.locator('#discovery-search').fill('third')
                expect(page.locator('#discovery-list .discovery-option')).to_have_count(1)
                third_checkbox = page.get_by_role('button', name='选择模型 demo-third-model', exact=True)
                third_checkbox.evaluate("el=>el.dataset.f44Identity='original'")
                page.locator('#select-discovered').click()
                expect(third_checkbox).to_have_attribute('aria-pressed','true')
                expect(third_checkbox).to_have_attribute('data-f44-identity','original')
                page.locator('#clear-discovered').click()
                expect(third_checkbox).to_have_attribute('aria-pressed','false')
                expect(third_checkbox).to_have_attribute('data-f44-identity','original')
                expect(page.locator('#select-discovered')).to_be_focused()
                expect(page.locator('#clear-discovered')).to_be_enabled()
                page.locator('#clear-discovered').click()
                expect(third_checkbox).to_have_attribute('aria-pressed','false')
                expect(third_checkbox).to_have_attribute('data-f44-identity','original')
                expect(page.locator('#discovery-selection-count')).to_have_text('已选 0 / 共 3')
                expect(page.locator('#test-discovered')).to_be_enabled()
                unexpected_probes = []
                def reject_empty_probe(route):
                    unexpected_probes.append(route.request.url)
                    route.abort()
                page.route('**/api/model-catalog/test', reject_empty_probe)
                geometry_before = page.locator('#discovery-panel').evaluate("""dialog => [dialog, dialog.querySelector('.settings-modal-body'), dialog.querySelector('.settings-modal-foot')].map(el => { const r=el.getBoundingClientRect(); return [r.x,r.y,r.width,r.height]; })""")
                page.locator('#test-discovered').click()
                notice = page.locator('#discovery-test-notice')
                expect(notice).to_have_text('请先选择模型')
                expect(notice).to_have_class(re.compile(r'\bdl-toast\b'))
                expect(notice).to_have_class(re.compile(r'\bis-error\b'))
                page.wait_for_timeout(200)
                assert notice.evaluate("""el => {
                    const style=getComputedStyle(el), r=el.getBoundingClientRect();
                    const card=el.closest('dialog').getBoundingClientRect();
                    return style.position==='absolute' && style.pointerEvents==='none'
                        && r.width<=card.width/2+1
                        && Math.abs(r.left+r.width/2-card.left-card.width/2)<2
                        && card.bottom-r.bottom>=14 && card.bottom-r.bottom<=16;
                }""")
                geometry_after = page.locator('#discovery-panel').evaluate("""dialog => [dialog, dialog.querySelector('.settings-modal-body'), dialog.querySelector('.settings-modal-foot')].map(el => { const r=el.getBoundingClientRect(); return [r.x,r.y,r.width,r.height]; })""")
                assert geometry_before == geometry_after, (geometry_before, geometry_after)
                assert notice.evaluate("""el => {
                    const original=el.textContent, shortWidth=el.getBoundingClientRect().width;
                    el.textContent='模型测试结果：'.repeat(30);
                    const longWidth=el.getBoundingClientRect().width;
                    el.textContent=original;
                    const card=el.closest('dialog').getBoundingClientRect();
                    return longWidth>shortWidth && longWidth<=card.width/2+1;
                }""")
                expect(notice).to_be_hidden(timeout=3500)
                assert not unexpected_probes
                page.unroute('**/api/model-catalog/test', reject_empty_probe)
                page.locator('#select-discovered').click()
                page.locator('#discovery-search').fill('')
                expect(page.locator('#discovery-list .discovery-option[aria-pressed="true"]')).to_have_count(3)
                expect(page.locator('#select-discovered')).to_be_enabled()
                page.locator('#select-discovered').click()
                expect(page.locator('#discovery-list .discovery-option[aria-pressed="true"]')).to_have_count(3)
                expect(page.locator('#import-discovered')).to_have_text('应用')
                expect(page.locator('#discovery-change-count')).to_have_text('新增 1 · 移除 0')
                page.locator('#test-discovered').click()
                expect(page.locator('#discovery-list [data-test-state="success"]')).to_have_count(1)
                expect(page.locator('#discovery-list [data-test-state="failure"]')).to_have_count(2)
                expect(page.locator('#discovery-test-notice')).to_contain_text('1 个通过，2 个未通过')
                expect(page.locator('#discovery-test-notice')).to_be_hidden(timeout=3500)
                expect(page.locator('#discovery-list [data-test-state="failure"]')).to_have_count(2)
                page.locator('#discovery-only-available').click()
                expect(page.locator('#discovery-list .discovery-option[aria-pressed="true"]')).to_have_count(1)
                expect(page.get_by_role('button', name='选择模型 demo-custom-model', exact=True)).to_have_attribute('aria-pressed','true')
                expect(page.locator('#discovery-change-count')).to_have_text('新增 0 · 移除 1')
                page.locator('#close-discovery').click()
                expect(page.locator('#configured-model-list .configured-model-row')).to_have_count(2)
                # Configured models use display-only family groups and wrapping chips.
                expect(page.locator('#provider-count')).to_have_count(0)
                page.locator('#toggle-batch-models').click()
                page.locator('#batch-model-input').fill('\n'.join(f'model-{i}' for i in range(501)))
                batch_error = page.locator('#batch-model-error')
                expect(batch_error).to_have_text('每个供应商最多保存 500 个模型')
                expect(batch_error).to_be_visible()
                expect(page.locator('#apply-batch')).to_be_enabled()
                page.locator('#apply-batch').click()
                expect(batch_error).to_have_text('每个供应商最多保存 500 个模型')
                page.wait_for_timeout(200)
                assert batch_error.evaluate("""el => {
                    const r=el.getBoundingClientRect(), card=el.closest('dialog').getBoundingClientRect();
                    return el.classList.contains('dl-toast') && el.classList.contains('is-error')
                        && getComputedStyle(el).position==='absolute'
                        && Math.abs(r.left+r.width/2-card.left-card.width/2)<2
                        && r.width<=card.width/2+1
                        && card.bottom-r.bottom>=14 && card.bottom-r.bottom<=16;
                }""")
                expect(batch_error).to_be_hidden(timeout=3500)
                grouped_ids = ['auto/gpt-5', 'webai2api/GLM-5.3', 'anthropic/claude-sonnet-4', 'auto/gpt-5-mini', 'custom-model', 'auto/deepseek-v4.1-flash', 'gemini-3-flash', 'raccoon/sn-deepseek-v4-1-flash-1017', 'raccoon/sn-sensenova-6-8-flash', 'sensenova-token-plan/sensenova-6.8-flash', 'kilo/baidu/ernie-5.5-flash-preview:free', 'nvidia/stepfun-ai/step-5-preview', 'raccoon/notdeepseek-v4', 'raccoon/sn-deepseek-gpt-5', 'raccoon/sn-GLM-5.3', 'vercel/meta/muse-ember-1.1', 'raccoon/sn-muse-ember', 'meta/llama-3.3-70b']
                page.locator('#batch-model-input').fill('\n'.join(grouped_ids))
                page.locator('#apply-batch').click()
                configured = page.locator('#configured-model-list')
                expect(configured.locator('.configured-model-group-title')).to_have_text(['Anthropic','OpenAI','Google','DeepSeek','智谱','Meta','百度','阶跃星辰','商汤','其他'])
                expect(configured.locator('section[aria-label="OpenAI"] .configured-model-name')).to_have_text(['auto/gpt-5','auto/gpt-5-mini'])
                expect(configured.locator('section[aria-label="DeepSeek"] .configured-model-name')).to_have_text(['auto/deepseek-v4.1-flash','raccoon/sn-deepseek-v4-1-flash-1017'])
                expect(configured.locator('section[aria-label="智谱"] .configured-model-name')).to_have_text(['webai2api/GLM-5.3','raccoon/sn-GLM-5.3'])
                expect(configured.locator('section[aria-label="Meta"] .configured-model-name')).to_have_text(['vercel/meta/muse-ember-1.1','raccoon/sn-muse-ember','meta/llama-3.3-70b'])
                expect(configured.locator('section[aria-label="百度"] .configured-model-name')).to_have_text(['kilo/baidu/ernie-5.5-flash-preview:free'])
                expect(configured.locator('section[aria-label="阶跃星辰"] .configured-model-name')).to_have_text(['nvidia/stepfun-ai/step-5-preview'])
                expect(configured.locator('section[aria-label="商汤"] .configured-model-name')).to_have_text(['raccoon/sn-sensenova-6-8-flash','sensenova-token-plan/sensenova-6.8-flash'])
                expect(configured.locator('section[aria-label="其他"] .configured-model-name')).to_have_text(['custom-model','raccoon/notdeepseek-v4','raccoon/sn-deepseek-gpt-5'])
                expect(configured.locator('.configured-model-row > svg')).to_have_count(0)
                expect(page.locator('#model-id')).to_have_value('\n'.join(grouped_ids))
                assert configured.locator('section[aria-label="OpenAI"] .configured-model-group-chips').evaluate("""el => {const [a,b]=[...el.children].map(x=>x.getBoundingClientRect()); return getComputedStyle(el).flexWrap==='wrap' && Math.abs(a.top-b.top)<2 && b.left>=a.right;}""")
                configured.get_by_role('button',name='移除模型 auto/gpt-5',exact=True).click()
                expect(configured.locator('section[aria-label="OpenAI"] .configured-model-name')).to_have_text(['auto/gpt-5-mini'])
                expect(page.locator('#model-id')).to_have_value('\n'.join(grouped_ids[1:]))
                # Model selection is a replacement draft, not an append-only import.
                retained = ['demo-custom-model', 'demo-second-model'] + [f'retained-{i}' for i in range(50)]
                missing = [f'missing-{i}' for i in range(100)]
                page.locator('#toggle-batch-models').click()
                page.locator('#batch-model-input').fill('\n'.join(retained + missing))
                page.locator('#apply-batch').click()
                expect(page.locator('#configured-model-list .configured-model-row')).to_have_count(152)
                assert page.locator('#configured-model-list').evaluate("""el => el.scrollHeight > el.clientHeight && el.scrollWidth <= el.clientWidth + 1 && [...el.querySelectorAll('.configured-model-group-chips')].every(group=>getComputedStyle(group).flexWrap==='wrap')""")
                page.route('**/api/model-catalog/discover', lambda route: route.fulfill(json={'models':retained}))
                page.get_by_role('button', name='获取模型列表', exact=True).click()
                expect(page.locator('#discovery-list .discovery-option')).to_have_count(152)
                expect(page.locator('#discovery-list [data-group="returned"] .discovery-option')).to_have_count(52)
                expect(page.locator('#discovery-list [data-group="missing"] .discovery-option')).to_have_count(100)
                missing_rows = page.locator('#discovery-list [data-group="missing"] .discovery-option')
                expect(missing_rows).to_have_count(100)
                expect(page.locator('#select-discovered')).to_be_enabled()
                page.locator('#select-discovered').click()
                expect(page.locator('#discovery-change-count')).to_have_text('新增 0 · 移除 0')
                expect(page.locator('#import-discovered')).to_be_enabled()
                page.locator('#import-discovered').click()
                expect(page.locator('#discovery-test-notice')).to_have_text('没有需要导入的模型')
                expect(page.locator('#discovery-panel')).to_be_visible()
                page.locator('#close-discovery').click()
                expect(page.locator('#discovery-panel')).not_to_be_visible()
                expect(page.locator('#configured-model-list .configured-model-row')).to_have_count(152)
                page.get_by_role('button', name='获取模型列表', exact=True).click()
                expect(missing_rows).to_have_count(100)
                expect(missing_rows.first).to_be_enabled()
                expect(missing_rows.first).to_have_attribute('aria-pressed','true')
                missing_rows.first.click()
                expect(missing_rows.first).to_have_attribute('aria-pressed','false')
                expect(missing_rows.first).to_be_enabled()
                expect(page.locator('#discovery-change-count')).to_have_text('新增 0 · 移除 1')
                missing_rows.first.click()
                expect(missing_rows.first).to_have_attribute('aria-pressed','false')
                expect(page.locator('#discovery-test-notice')).to_have_text('该模型未由供应商返回，无法选中')
                expect(page.locator('#discovery-test-notice')).to_be_hidden(timeout=3500)
                # Even a programmatic click and global select-all cannot restore missing models.
                missing_rows.first.evaluate("el => el.dispatchEvent(new MouseEvent('click', {bubbles:true}))")
                expect(missing_rows.first).to_have_attribute('aria-pressed','false')
                missing_rows.nth(1).focus()
                missing_rows.nth(1).press('Space')
                expect(missing_rows.nth(1)).to_have_attribute('aria-pressed','false')
                expect(missing_rows.nth(1)).to_be_enabled()
                expect(page.locator('#discovery-list [data-group="missing"] .discovery-option:disabled')).to_have_count(0)
                expect(page.locator('#discovery-change-count')).to_have_text('新增 0 · 移除 2')
                returned_row = page.locator('#discovery-list [data-group="returned"] .discovery-option').first
                returned_row.click()
                page.locator('#select-discovered').click()
                expect(returned_row).to_have_attribute('aria-pressed','true')
                expect(page.locator('#discovery-list [data-group="missing"] .discovery-option:disabled')).to_have_count(0)
                tested = []
                def test_returned(route):
                    model = route.request.post_data_json['models'][0]
                    tested.append(model)
                    route.fulfill(json={'ok':model != 'demo-second-model'})
                page.route('**/api/model-catalog/test', test_returned)
                page.locator('#test-discovered').click()
                expect(page.locator('#discovery-list [data-test-state="success"]')).to_have_count(51)
                expect(page.locator('#discovery-list [data-test-state="failure"]')).to_have_count(1)
                assert set(tested) == set(retained) and len(tested) == 52
                page.locator('#discovery-only-available').click()
                expect(page.locator('#discovery-selection-count')).to_have_text('已选 51 / 共 152')
                expect(page.locator('#discovery-list [data-group="missing"] .discovery-option[aria-pressed="true"]')).to_have_count(0)
                page.locator('#select-discovered').click()
                expect(page.locator('#discovery-list [data-group="missing"] .discovery-option[aria-pressed="true"]')).to_have_count(0)
                page.locator('#close-discovery').click()
                page.unroute('**/api/model-catalog/test')
                page.get_by_role('button', name='获取模型列表', exact=True).click()
                page.locator('#discovery-clear-missing').click()
                expect(page.locator('#discovery-selection-count')).to_have_text('已选 52 / 共 152')
                expect(page.locator('#discovery-change-count')).to_have_text('新增 0 · 移除 100')
                expect(page.locator('#discovery-clear-missing')).to_be_enabled()
                page.locator('#discovery-clear-missing').click()
                expect(page.locator('#discovery-selection-count')).to_have_text('已选 52 / 共 152')
                page.locator('#discovery-selected-only').check()
                expect(page.locator('#discovery-list .discovery-option')).to_have_count(52)
                page.locator('#close-discovery').click()
                expect(page.locator('#configured-model-list .configured-model-row')).to_have_count(152)
                page.get_by_role('button', name='获取模型列表', exact=True).click()
                page.locator('#discovery-clear-missing').click()
                # Abort a hanging probe without waiting for the entire batch.
                page.evaluate("""() => {
                    const original = window.fetch;
                    window.__restoreProbeFetch = () => { window.fetch = original; };
                    window.fetch = (path, options) => {
                        if (String(path).endsWith('/api/model-catalog/test')) return new Promise((resolve,reject)=>{
                            options.signal.addEventListener('abort',()=>reject(options.signal.reason),{once:true});
                        });
                        return original(path,options);
                    };
                }""")
                page.locator('#test-discovered').click()
                expect(page.locator('#test-discovered')).to_have_text('停止测试')
                expect(page.locator('#test-discovered')).to_be_enabled()
                expect(page.locator('#select-discovered')).to_be_enabled()
                expect(page.locator('#clear-discovered')).to_be_enabled()
                expect(page.locator('#close-discovery')).to_be_enabled()
                expect(page.locator('#add-provider')).to_be_enabled()
                expect(page.locator('#save-model-settings')).to_be_enabled()
                page.locator('#select-discovered').click()
                expect(page.locator('#discovery-test-notice')).to_have_text('模型操作正在处理中，请稍候')
                page.locator('#test-discovered').click()
                expect(page.locator('#test-discovered')).to_have_text('测试模型')
                expect(page.locator('#import-discovered')).to_be_enabled()
                expect(page.locator('#discovery-list [data-test-state]')).to_have_count(0)
                page.evaluate('window.__restoreProbeFetch()')
                page.locator('#import-discovered').click()
                expect(page.locator('#configured-model-list .configured-model-row')).to_have_count(52)
                expect(page.locator('#configured-model-list')).not_to_contain_text('missing-')
                page.unroute('**/api/model-catalog/discover')
                # Retain the original two-model fixture for subsequent chat tests.
                page.locator('#toggle-batch-models').click()
                page.locator('#batch-model-input').fill('\n'.join(retained[:2]))
                page.locator('#apply-batch').click()
                page.get_by_role('button', name='保存供应商', exact=True).click()
                expect(page.locator('#provider-create-dialog')).not_to_be_visible()
                expect(page.locator('#save-model-settings')).to_have_attribute('aria-busy','false')
                expect(page.locator('#model-settings-feedback .dl-feedback-text')).to_have_text('供应商已保存')
                saved_notice = page.locator('#model-settings-feedback')
                # Shared toast formatting preserves inner punctuation, strips only the ending.
                assert page.evaluate("""async () => {
                    const {showFeedback}=await import('/static/js/components/feedback.js?v=2.0.3');
                    const node=document.createElement('div');
                    showFeedback(node,'新增 1 个，移除 0 个模型，尚未保存。','info');
                    const info=node.querySelector('.dl-feedback-text').textContent;
                    showFeedback(node,'操作失败！？  ','error',{transient:true});
                    const error=node.querySelector('.dl-feedback-text').textContent;
                    showFeedback(node,'需要重试。','error');
                    const inline=node.querySelector('.dl-feedback-text').textContent;
                    showFeedback(node,'');
                    return info==='新增 1 个，移除 0 个模型，尚未保存' && error==='操作失败' && inline==='需要重试。';
                }""")
                expect(saved_notice).to_have_class(re.compile(r'\bdl-toast\b'))
                expect(saved_notice).to_have_css('position','absolute')
                expect(saved_notice.locator('.dl-feedback-close')).to_have_count(0)
                page.wait_for_timeout(200)
                assert saved_notice.evaluate("""el => {
                    const r=el.getBoundingClientRect(), card=el.closest('[data-feedback-dialog-anchor]').getBoundingClientRect();
                    return r.width<=card.width/2+1 && Math.abs(r.left+r.width/2-card.left-card.width/2)<2
                        && card.bottom-r.bottom>=14 && card.bottom-r.bottom<=16;
                }""")
                expect(saved_notice).to_be_hidden(timeout=3500)

                # Once a provider is saved, the picker contains real model rows.
                # Assert row sizing only after the fixture has created those rows.
                page.get_by_role('button', name='关闭设置', exact=True).click()
                expect(page.locator('#settings-modal')).to_have_count(0)
                expect(page.locator('#analysis')).to_be_visible()
                page.get_by_role('button', name='选择模型', exact=True).click()
                expect(page.locator('#model-menu .composer-picker-item')).to_have_count(2)
                assert page.locator('#model-menu .composer-picker-item').first.evaluate("el=>getComputedStyle(el).minHeight") == '32px'
                assert page.locator('#model-menu').evaluate("""menu => {
                    const groups = [...menu.querySelectorAll('.model-menu-group')];
                    return groups.length > 0 && groups.every(group => {
                        const heading = group.querySelector('.model-group-name');
                        const labels = [...group.querySelectorAll('.model-menu-label')];
                        const x = heading.getBoundingClientRect().left + parseFloat(getComputedStyle(heading).paddingLeft);
                        return labels.length > 0 && labels.every(label => Math.abs(label.getBoundingClientRect().left - x) < 1);
                    });
                }"""), 'Provider headings and model names must align'
                page.get_by_role('link', name='配置自定义模型', exact=True).click()
                expect(page.get_by_role('heading', name='设置', exact=True)).to_be_visible()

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
                expect(page.locator('#model-settings-feedback .dl-feedback-text')).to_have_text('供应商已保存')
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
                expect(page.locator('.page-header-actions #add-provider')).to_be_visible()
                expect(page.locator('.settings-model-actions #toggle-batch-models')).to_be_visible()
                expect(page.locator('.settings-model-actions #discover-models')).to_be_visible()
                expect(page.locator('#settings-editor-pane .settings-privacy-note')).to_be_visible()
                expect(page.locator('#provider-list .provider-item')).to_have_count(2)
                expect(page.locator('#configured-model-list .configured-model-row')).to_have_count(2)
                expect(page.locator('#test-model-settings')).to_have_count(0)
                expect(page.locator('#settings-tab-defaults, #defaults-runtime-panel, #provider-active-badge')).to_have_count(0)
                expect(page.locator('.provider-live-dot, .configured-model-active')).to_have_count(0)
                expect(page.locator('#settings-modal')).to_be_visible()
                assert page.locator('#settings-dirty-dot').evaluate("el => getComputedStyle(el).backgroundColor === 'rgb(21, 128, 61)'")
                assert page.locator('#settings-modal .settings-action-bar').evaluate("el => getComputedStyle(el).borderTopColor === 'rgba(0, 0, 0, 0)' && getComputedStyle(el).paddingTop === '10px' && getComputedStyle(el).paddingBottom === '6px'")
                assert page.locator('#settings-modal .settings-privacy-note').evaluate("el => getComputedStyle(el).paddingBottom === '8px'")
                assert page.locator('#settings-modal #save-model-settings').evaluate("el => getComputedStyle(el).transform === 'matrix(1, 0, 0, 1, 0, 10)'")
                for width, height in [(1440,900), (1024,768), (390,844), (320,568)]:
                    page.set_viewport_size({'width':width, 'height':height})
                    assert page.locator('#settings-modal .page-inner').evaluate('el=>el.scrollWidth<=el.clientWidth+1'), width
                    assert page.locator('#settings-modal').evaluate('el=>el.getBoundingClientRect().height<=innerHeight && el.scrollWidth<=el.clientWidth+1'), width
                    assert page.locator('#settings-editor-pane').evaluate('el=>el.scrollWidth<=el.clientWidth+1'), width
                page.set_viewport_size({'width':1440, 'height':900})

                # Desktop settings keep the interface and Save fixed while only the model list scrolls.
                page.locator('#toggle-batch-models').click()
                page.locator('#batch-model-input').fill('\n'.join([f'auto/gpt-layout-{i}' for i in range(152)]))
                page.locator('#apply-batch').click()
                for width, height in [(1440,900),(1280,800),(1200,720)]:
                    page.set_viewport_size({'width':width,'height':height})
                    page.wait_for_function("""() => {
                        const list=document.querySelector('#configured-model-list');
                        const editor=document.querySelector('.settings-master-detail .settings-editor-scroll');
                        return getComputedStyle(editor).overflowY==='hidden' && list.clientHeight>40 && list.scrollHeight>list.clientHeight && editor.scrollHeight<=editor.clientHeight+2;
                    }""")
                    assert page.locator('#configured-model-list').evaluate("""el => {
                        const editor=el.closest('.settings-editor-scroll');
                        const connection=editor.querySelector('[aria-labelledby="connection-title"]');
                        const save=document.querySelector('#save-model-settings');
                        const top=connection.getBoundingClientRect().top, bottom=save.getBoundingClientRect().bottom;
                        el.scrollTop=el.scrollHeight;
                        return el.scrollTop>0 && editor.scrollTop===0 && connection.getBoundingClientRect().top===top && save.getBoundingClientRect().bottom===bottom && bottom<=innerHeight;
                    }""")
                page.set_viewport_size({'width':1440,'height':900})
                page.locator('#toggle-batch-models').click()
                page.locator('#batch-model-input').fill('demo-custom-model\ndemo-second-model')
                page.locator('#apply-batch').click()

                # Closing a dirty settings overlay must require confirmation without navigating away.
                page.locator('#provider-name').fill('Unsaved draft')
                page.get_by_role('button', name='关闭设置', exact=True).click()
                leave_dialog = page.get_by_role('dialog').filter(has=page.get_by_role('heading', name='离开当前页面？', exact=True))
                expect(leave_dialog).to_be_visible()
                leave_dialog.get_by_role('button', name='取消', exact=True).click()
                expect(page.locator('#settings-modal')).to_be_visible()
                expect(page.locator('#provider-name')).to_have_value('Unsaved draft')
                page.get_by_role('button', name='关闭设置', exact=True).click()
                leave_dialog.get_by_role('button', name='放弃修改并离开', exact=True).click()
                expect(page.locator('#settings-modal')).to_have_count(0)
                expect(page.locator('#analysis')).to_be_visible()
                page.locator('#open-model-settings').click()
                expect(page.locator('#settings-modal')).to_be_visible()
                expect(page.locator('#provider-name')).not_to_have_value('Unsaved draft')
                page.keyboard.press('Escape')
                expect(page.locator('#settings-modal')).to_have_count(0)
                expect(page.locator('#open-model-settings')).to_be_focused()
                page.get_by_role('button', name='选择模型', exact=True).click()
                page.get_by_role('button', name='Local Lab：demo-custom-model', exact=True).click()
                expect(page.locator('#current-model-name')).to_have_text('demo-custom-model')
                page.reload()
                expect(page.locator('#current-model-name')).to_have_text('demo-custom-model')

                # 4. Route P1 SQLite persistence: custom dataset group + pin + section collapse
                page.locator('.sidebar-group[data-group-key="datasets"] .sidebar-group-header').hover()
                page.locator('#create-group-btn').click()
                page.locator('.datalens-dialog-input').fill('年度经营分析')
                page.locator('.datalens-dialog button[type="submit"]').click()
                expect(page.locator('.sidebar-folder-name', has_text='年度经营分析')).to_be_visible()

                # Assign & pin session via sidebar menu
                recent_group = page.locator('.sidebar-group[data-group-key="recent"]')
                pinned_group = page.locator('.sidebar-group[data-group-key="pinned"]')
                pinned_title = recent_group.locator('.session-title').first.inner_text()
                recent_group.locator('.sidebar-session-row').first.hover()
                recent_group.locator('.session-row-more').first.click()
                page.get_by_role('menuitem', name='置顶会话').click()
                expect(pinned_group.get_by_role('button', name=pinned_title, exact=True)).to_be_visible()
                expect(recent_group.get_by_role('button', name=pinned_title, exact=True)).to_have_count(0)
                recent_toggle = recent_group.get_by_role('button', name='会话列表', exact=True)
                recent_toggle.click()
                expect(recent_toggle).to_have_attribute('aria-expanded', 'false')
                recent_toggle.click()
                expect(recent_toggle).to_have_attribute('aria-expanded', 'true')

                datasets_group = page.locator('.sidebar-group[data-group-key="datasets"]')
                folder = datasets_group.locator('.sidebar-folder')
                folder_toggle = folder.locator('.sidebar-folder-toggle')
                folder_icon = folder_toggle.locator('.folder-icon use')
                datasets_toggle = datasets_group.get_by_role('button', name='数据集', exact=True)
                folder_toggle.click()
                expect(folder_icon).to_have_attribute('href', re.compile(r'#icon-folder-closed$'))
                datasets_toggle.click()
                expect(datasets_toggle).to_have_attribute('aria-expanded', 'false')

                pinned_group.locator('.sidebar-session-row').hover()
                pinned_group.locator('.session-row-more').hover()
                expect(page.locator('.sidebar-tooltip')).to_have_text('更多')
                pinned_group.locator('.session-row-more').click()
                move = page.get_by_role('menuitem', name='移至数据集')
                expect(move.locator('.folder-icon use')).to_have_attribute('href', re.compile(r'#icon-folder-closed$'))
                move.hover()
                expect(move.locator('.folder-icon use')).to_have_attribute('href', re.compile(r'#icon-folder-open$'))
                choice = page.get_by_role('menuitem', name='年度经营分析')
                expect(choice.locator('.folder-icon use')).to_have_attribute('href', re.compile(r'#icon-folder-closed$'))
                choice.press('Escape')
                expect(move.locator('.folder-icon use')).to_have_attribute('href', re.compile(r'#icon-folder-closed$'))
                move.press('ArrowRight')
                choice.click()
                expect(datasets_toggle).to_have_attribute('aria-expanded', 'true')
                expect(folder_toggle).to_have_attribute('aria-expanded', 'true')
                expect(folder.locator('.session-link')).to_have_count(1)
                expect(folder.locator('.sidebar-folder-count')).to_have_count(0)
                assert folder.evaluate("""el => {
                    const name = el.querySelector('.sidebar-folder-name').getBoundingClientRect();
                    const title = el.querySelector('.session-title').getBoundingClientRect();
                    return Math.abs(name.left - title.left) < 1;
                }""")
                expect(folder_toggle.locator('svg')).to_have_count(1)
                expect(folder_icon).to_have_attribute('href', re.compile(r'#icon-folder-open$'))
                folder_toggle.click()
                expect(folder_toggle).to_have_attribute('aria-expanded', 'false')
                expect(folder_icon).to_have_attribute('href', re.compile(r'#icon-folder-closed$'))
                folder_toggle.press('Enter')
                expect(folder_toggle).to_have_attribute('aria-expanded', 'true')
                expect(folder_icon).to_have_attribute('href', re.compile(r'#icon-folder-open$'))

                def drag_sidebar(source, target, highlight, fraction=.5):
                    start, end = source.bounding_box(), target.bounding_box()
                    page.mouse.move(start['x'] + 20, start['y'] + start['height'] / 2)
                    page.mouse.down()
                    page.mouse.move(start['x'] + 24, start['y'] + start['height'] / 2)
                    expect(page.locator('.sidebar-drag-ghost')).to_have_count(0)
                    page.mouse.move(end['x'] + min(20, end['width'] / 2), end['y'] + end['height'] * fraction, steps=10)
                    expect(page.locator('.sidebar-drag-ghost')).to_be_visible()
                    expect(page.locator(highlight)).to_be_visible()
                    page.mouse.up()
                    expect(page.locator('.sidebar-drag-ghost')).to_have_count(0)
                    expect(page.locator('.sidebar-drop-line')).to_have_count(0)

                drag_title = recent_group.locator('.session-title').first.inner_text()
                folder_toggle.click()
                expect(folder.locator('.sidebar-folder-sessions')).to_have_css('grid-template-rows', '0px')
                drag_sidebar(recent_group.get_by_role('button', name=drag_title, exact=True),
                             folder.locator('.sidebar-folder-row'), '.sidebar-folder-row.is-drop-target')
                expect(folder_icon).to_have_attribute('href', re.compile(r'#icon-folder-open$'))
                expect(folder.locator('.session-link')).to_have_count(2)
                drag_sidebar(folder.get_by_role('button', name=drag_title, exact=True),
                             pinned_group.get_by_role('button', name=pinned_title, exact=True), '.sidebar-drop-line', .25)
                expect(pinned_group.locator('.session-title').first).to_have_text(drag_title)
                drag_sidebar(pinned_group.get_by_role('button', name=drag_title, exact=True),
                             pinned_group.get_by_role('button', name=pinned_title, exact=True), '.sidebar-drop-line', .75)
                expect(pinned_group.locator('.session-title').first).to_have_text(pinned_title)
                page.reload()
                expect(pinned_group.locator('.session-title')).to_have_text([pinned_title, drag_title])
                restored_pin = pinned_group.get_by_role('button', name=drag_title, exact=True)
                expect(restored_pin).to_be_enabled()
                drag_sidebar(restored_pin,
                             recent_group.locator('.sidebar-group-header'), '.sidebar-group-header.is-drop-target')
                expect(pinned_group.locator('.session-link')).to_have_count(1)
                folder.locator('.sidebar-session-row').filter(has_text=drag_title).hover()
                folder.locator('.sidebar-session-row').filter(has_text=drag_title).locator('.session-row-more').click()
                page.get_by_role('menuitem', name='从数据集中移除').click()
                expect(folder.locator('.session-link')).to_have_count(1)

                drag_sidebar(folder.locator('.sidebar-folder-toggle'),
                             pinned_group.locator('.sidebar-group-header'), '.sidebar-drop-line')
                expect(pinned_group.locator('.sidebar-folder')).to_have_count(1)
                expect(folder).to_have_count(0)
                drag_sidebar(pinned_group.locator('.sidebar-folder-toggle'),
                             datasets_group.locator('.sidebar-group-header'), '.sidebar-group-header.is-drop-target')
                expect(folder).to_have_count(1)

                page.reload()
                expect(page.locator('.sidebar-group[data-group-key="pinned"] .session-link')).to_have_count(1)
                expect(page.locator('.sidebar-group[data-group-key="datasets"] .sidebar-folder .session-link')).to_have_count(1)
                expect(recent_group.get_by_role('button', name=pinned_title, exact=True)).to_have_count(0)

                # Delete group must NOT delete the conversation
                page.locator('.sidebar-folder-row').first.hover()
                page.locator('.folder-row-more').first.click()
                page.get_by_role('menuitem', name='删除数据集分组').click()
                page.locator('.datalens-dialog button[type="submit"]').click()
                expect(page.locator('.sidebar-folder')).to_have_count(0)
                expect(recent_group.locator('.session-link')).to_have_count(3)
                pinned_group.locator('.sidebar-session-row').hover()
                pinned_group.locator('.session-row-more').click()
                page.get_by_role('menuitem', name='取消置顶').click()
                expect(pinned_group.locator('.session-link')).to_have_count(0)
                expect(recent_group.get_by_role('button', name=pinned_title, exact=True)).to_be_visible()
                expect(recent_group.locator('.session-link')).to_have_count(4)

                datasets_title = datasets_group.get_by_role('button', name='数据集', exact=True)
                datasets_title.click()
                expect(datasets_title).to_have_attribute('aria-expanded', 'false')
                drag_sidebar(datasets_title, pinned_group.locator('.sidebar-group-header'), '.sidebar-drop-line', .25)
                expect(section_order).to_have_text(['数据集', '置顶', '会话列表'])
                drag_sidebar(datasets_title, recent_group.locator('.sidebar-group-header'), '.sidebar-drop-line', .75)
                expect(section_order).to_have_text(['置顶', '会话列表', '数据集'])
                page.reload()
                expect(section_order).to_have_text(['置顶', '会话列表', '数据集'])
                expect(datasets_title).to_have_attribute('aria-expanded', 'false')
                datasets_title.press('Alt+ArrowUp')
                expect(section_order).to_have_text(['置顶', '数据集', '会话列表'])
                expect(datasets_title).to_be_focused()
                datasets_title.click()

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
                for key, label, shortcut_label, symbol in [
                    ('results', '数据结果', '数据结果', 'table'),
                    ('charts', '图表视图', '图表', 'chart'),
                    ('sql', 'SQL 与执行', 'SQL 与执行', 'code'),
                ]:
                    tab = page.locator(f'#inspector-panel [data-tab="{key}"]')
                    expect(tab).to_have_text(label)
                    icon = tab.locator('svg.ui-icon')
                    expect(icon).to_have_count(1)
                    expect(icon).to_have_css('width', '16px')
                    expect(icon).to_have_css('height', '16px')
                    href = f'/static/icons/sprite.svg?v=2.0.12#icon-{symbol}'
                    expect(icon.locator('use')).to_have_attribute('href', href)
                    for turn in page.locator('.chat-turn').all():
                        shortcut = turn.locator('.evidence-bar').get_by_role('button', name=shortcut_label, exact=True)
                        shortcut_icon = shortcut.locator('svg.ui-icon')
                        expect(shortcut_icon).to_have_count(1)
                        expect(shortcut_icon).to_have_css('width', '16px')
                        expect(shortcut_icon).to_have_css('height', '16px')
                        expect(shortcut_icon.locator('use')).to_have_attribute('href', href)
                expect(page.locator('#inspector-turn-label')).to_have_text('第 1 / 2 轮')
                expect(page.locator('.inspector-readonly-badge')).to_have_count(0)
                assert page.locator('#inspector-turn-label').evaluate("el=>getComputedStyle(el).whiteSpace") == 'nowrap'

                def download_file(locator, extension):
                    with page.expect_download() as event:
                        locator.click()
                    download = event.value
                    assert download.suggested_filename.startswith('datalens-analysis-'), download.suggested_filename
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

                # 6. Responsive Breakpoints Matrix (1920 / 1440 / 1280 / 1258 / 1257 / 1024 / 1016 / 1015 / 768 / 390)
                for w, h, expected_sidebar, expected_mode in [
                    (1920, 1080, 'expanded', 'docked'),
                    (1440, 900, 'expanded', 'docked'),
                    (1280, 800, 'expanded', 'docked'),
                    (1258, 800, 'expanded', 'docked'),
                    (1257, 800, 'collapsed', 'docked'),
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

                # Explicitly expanding the sidebar in a two-column viewport frees the docked panel.
                page.set_viewport_size({'width': 1024, 'height': 768})
                expect(page.locator('#app-shell')).to_have_attribute('data-sidebar-effective', 'collapsed')
                expect(collapse).to_be_visible()
                expect(collapse).to_have_attribute('aria-expanded', 'false')
                expect(page.locator('#toggle-inspector-btn')).to_have_attribute('aria-expanded', 'true')
                collapse.press('Enter')
                expect(collapse).to_have_attribute('aria-expanded', 'true')
                expect(page.locator('#toggle-inspector-btn')).to_have_attribute('aria-expanded', 'false')

                # The analysis panel toggle retains its icon in both states.
                panel_icon = page.locator('#toggle-inspector-btn .analysis-panel-icon')
                expect(panel_icon).to_have_count(1)
                expect(panel_icon).to_have_css('width', '18px')
                expect(panel_icon).to_have_css('height', '18px')
                expect(panel_icon.locator('use')).to_have_attribute('href', '/static/icons/sprite.svg?v=2.0.12#icon-panel')

                # F4.2: docked splitter supports keyboard and captured pointer; only final width persists.
                page.set_viewport_size({'width': 1440, 'height': 900})
                page.locator('#toggle-inspector-btn').click()
                splitter = page.locator('#inspector-resizer')
                expect(splitter).to_be_visible()
                expect(page.locator('#toggle-inspector-btn')).to_have_attribute('aria-expanded','true')
                expect(panel_icon.locator('use')).to_have_attribute('href', '/static/icons/sprite.svg?v=2.0.12#icon-panel')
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
                page.locator('.sidebar-group[data-group-key="recent"] .sidebar-group-header').hover()
                recent_shortcut.click()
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
                # Composer controls are embedded; privacy disclosure remains accessible without visual menu clutter.
                expect(page.locator('.composer-hint')).to_have_count(0)
                expect(page.locator('#current-model .model-dot')).to_have_count(0)
                assert page.locator('#send').evaluate("el=>{const r=el.getBoundingClientRect();return Math.abs(r.width-r.height)<1 && parseFloat(getComputedStyle(el).borderTopLeftRadius)>=r.width/2}")
                expect(page.locator('#chat-source > svg')).to_have_count(0)
                expect(page.locator('#send')).to_be_enabled()
                page.locator('#send').click()
                expect(page.locator('#notice')).to_have_text('请先输入问题')
                expect(page.locator('#notice')).to_have_css('position', 'absolute')
                page.wait_for_timeout(200)
                assert page.locator('#notice').evaluate("""el => {
                    const anchor=el.closest('[data-feedback-anchor]');
                    const r=el.getBoundingClientRect(), card=anchor.getBoundingClientRect();
                    return el.parentElement===anchor && el.offsetParent===anchor
                        && anchor.id==='composer-area' && r.width<=card.width/2+1
                        && Math.abs(r.left+r.width/2-card.left-card.width/2)<2
                        && card.top-r.bottom>=7 && card.top-r.bottom<=9;
                }""")
                assert page.locator('#send').evaluate("el=>getComputedStyle(el).cursor") == 'pointer'
                assert page.locator('.composer-right').evaluate("el=>parseFloat(getComputedStyle(el).gap)") == 14
                expect(page.locator('#source-disclosure')).to_have_class('sr-only')
                expect(page.locator('#question')).to_have_attribute('aria-describedby', 'source-disclosure')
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
                        expect(page.locator('#model-menu #source-disclosure')).to_have_count(0)
                        expect(page.locator('#model-menu .composer-picker-title')).to_have_text('模型')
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
                expect(page.locator('#send')).to_be_enabled()
                page.locator('#question').fill('   ')
                expect(page.locator('#send')).to_be_enabled()
                page.locator('#send').click()
                expect(page.locator('#notice')).to_have_text('请先输入问题')
                expect(page.locator('#notice')).to_be_hidden(timeout=3500)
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
                        return aligned && logo && label && logo.complete && logo.naturalWidth===32 &&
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
                    return brand&&pill&&logo&&logo.complete&&logo.naturalWidth===32&&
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

                # beforeunload protection is limited to a non-persisted live workspace run.
                def unload_is_prevented():
                    return page.evaluate("""() => {
                        const event = new Event('beforeunload', {cancelable: true});
                        window.dispatchEvent(event);
                        return event.defaultPrevented;
                    }""")
                assert not unload_is_prevented(), 'An idle workspace should not block page unload'

                # A live SSE request completes while the retained workspace is detached.
                document_requests.clear()
                page.evaluate("""() => {
                    window.__spaDocument = document;
                    window.__spaSidebar = document.querySelector('#sidebar');
                    window.__spaQuestion = document.querySelector('#question');
                }""")
                before_calls = len(calls)
                expect(page.locator('#question')).to_be_enabled()
                page.locator('#question').fill('跨页流式测试')
                page.locator('#send').click()
                expect(page.locator('.pending-turn')).to_be_visible()
                assert unload_is_prevented(), 'An active SSE run must protect against page unload'
                page.locator('#open-model-settings').click()
                expect(page.locator('#settings-modal')).to_be_visible()
                assert_same_spa_document()
                assert unload_is_prevented(), 'An active SSE run must protect page unload under settings'
                release_spa_run.set()
                page.get_by_role('button', name='关闭设置', exact=True).click()
                expect(page.locator('#settings-modal')).to_have_count(0)
                page.wait_for_url(re.compile(re.escape(base_url) + r'/#analysis$'))
                expect(page.locator('.chat-turn:not(.pending-turn)')).to_have_count(3)
                expect(page.locator('.pending-turn')).to_have_count(0)
                # The turn is rendered before post-submit reconciliation and finally cleanup finish.
                expect(page.locator('#stop-answer')).to_be_hidden()
                assert not unload_is_prevented(), 'Completed SSE runs must release page-unload protection'
                assert len(calls) == before_calls + 1, calls
                assert page.evaluate("window.__spaQuestion===document.querySelector('#question')")
                assert_same_spa_document()
                page.reload()
                expect(page.locator('.chat-turn')).to_have_count(3)
                assert len(calls) == before_calls + 1

                # Simulate the browser receiving an early EOF after the server has saved the answer.
                page.locator('#new-session').click()
                page.evaluate("""() => {
                    const original = window.fetch.bind(window);
                    window.__restoreFetch = () => { window.fetch = original; };
                    window.fetch = async (input, init) => {
                        const url = typeof input === 'string' ? input : input?.url;
                        if (url === '/api/query/stream') {
                            const response = await original(input, init);
                            const body = await response.text();
                            const started = body.split('\\n\\n').find(frame => frame.startsWith('data:'));
                            if (!started) throw new Error('Missing SSE started frame');
                            return new Response(started + '\\n\\n', {
                                status: 200, headers: {'Content-Type': 'text/event-stream'}
                            });
                        }
                        return original(input, init);
                    };
                }""")
                page.locator('#question').fill('断连恢复测试')
                page.locator('#send').click()
                expect(page.locator('.chat-turn:not(.pending-turn)')).to_have_count(1)
                expect(page.locator('.pending-turn')).to_have_count(0)
                expect(page.locator('#question')).to_have_value('')
                page.evaluate('window.__restoreFetch?.()')
                assert any(item['title'] == '断连恢复测试' for item in store.sessions())

                # An expired/missing receipt must not restore the draft as if it were safe to retry.
                page.locator('#new-session').click()
                page.evaluate("""() => {
                    const original = window.fetch.bind(window);
                    window.__restoreFetch = () => { window.fetch = original; };
                    window.fetch = async (input, init) => {
                        const url = typeof input === 'string' ? input : input?.url;
                        if (url === '/api/query/stream') {
                            const response = await original(input, init);
                            const body = await response.text();
                            const started = body.split('\\n\\n').find(frame => frame.startsWith('data:'));
                            if (!started) throw new Error('Missing SSE started frame');
                            return new Response(started + '\\n\\n', {
                                status: 200, headers: {'Content-Type': 'text/event-stream'}
                            });
                        }
                        if (typeof url === 'string' && url.endsWith('/result')) {
                            return new Response(JSON.stringify({detail: 'receipt unavailable'}), {
                                status: 404, headers: {'Content-Type': 'application/json'}
                            });
                        }
                        return original(input, init);
                    };
                }""")
                page.locator('#question').fill('断连状态未知')
                page.locator('#send').click()
                expect(page.locator('.chat-turn:not(.pending-turn)')).to_have_count(0)
                expect(page.locator('.pending-turn')).to_have_count(0)
                expect(page.locator('#question')).to_have_value('')
                expect(page.locator('#query-message')).to_contain_text('不要重复提交')
                page.evaluate('window.__restoreFetch?.()')
                assert any(item['title'] == '断连状态未知' for item in store.sessions())

                sidebar_group = store.create_group('侧栏建会话')
                topbar_group = store.create_group('顶栏归类测试')
                page.reload()
                sidebar_folder = page.locator('.sidebar-folder').filter(has_text='侧栏建会话')
                sidebar_folder.locator('.sidebar-folder-toggle').click()
                sidebar_folder.locator('.sidebar-folder-row').hover()
                sidebar_folder.locator('.folder-row-new').click()
                expect(sidebar_folder.locator('.folder-icon use')).to_have_attribute('href', re.compile(r'#icon-folder-open$'))
                expect(page.locator('#question')).to_be_focused()
                page.locator('#question').fill('组内首次分析')
                page.locator('#send').click()
                expect(sidebar_folder.locator('.session-title')).to_have_text('组内首次分析')
                assert next(item for item in store.sessions() if item['title'] == '组内首次分析')['group_id'] == sidebar_group['id']
                sidebar_folder.locator('.sidebar-session-row').hover()
                sidebar_folder.locator('.session-row-more').click()
                page.keyboard.press('r')
                page.get_by_role('textbox', name='会话标题').fill('侧栏重命名')
                page.locator('.datalens-dialog button[type="submit"]').click()
                expect(sidebar_folder.locator('.session-title')).to_have_text('侧栏重命名')
                expect(page.locator('#chat-title')).to_have_text('侧栏重命名')

                topbar_folder = page.locator('.sidebar-folder').filter(has_text='顶栏归类测试')
                topbar_folder.locator('.sidebar-folder-toggle').click()
                page.locator('#chat-title-btn').click()
                topbar_move = page.locator('#topbar-session-menu button').filter(has_text='移动到其他数据集')
                expect(topbar_move.locator('.folder-icon use')).to_have_attribute('href', re.compile(r'#icon-folder-closed$'))
                topbar_move.click()
                page.locator('.datalens-dialog-select').select_option(topbar_group['id'])
                page.locator('.datalens-dialog button[type="submit"]').click()
                expect(topbar_folder.locator('.folder-icon use')).to_have_attribute('href', re.compile(r'#icon-folder-open$'))
                expect(topbar_folder.locator('.session-title')).to_have_text('侧栏重命名')

                # Two independent chats can stream concurrently; finishing a parked run must
                # not change the foreground transcript, inspector, composer, or stop control.
                page.locator('#new-session').click()
                page.locator('#question').fill('并行会话A')
                page.locator('#send').click()
                run_a = page.locator('.session-link[data-pending-session]').filter(has_text='并行会话A')
                expect(run_a).to_have_attribute('aria-busy','true')
                expect(page.locator('#new-session')).to_be_enabled()
                page.locator('#new-session').click()
                expect(page.locator('#question')).to_be_enabled()
                expect(page.locator('.pending-turn')).to_have_count(0)
                page.locator('#question').fill('并行会话B')
                page.locator('#send').click()
                run_b = page.locator('.session-link[data-pending-session]').filter(has_text='并行会话B')
                expect(run_b).to_have_attribute('aria-busy','true')
                run_a.click()
                expect(page.locator('.pending-turn')).to_contain_text('并行会话A')
                expect(page.locator('.pending-turn')).not_to_contain_text('并行会话B')
                expect(page.locator('#stop-answer')).to_be_visible()
                parallel_release['并行会话B'].set()
                saved_b = page.locator('.session-link:not([data-pending-session])').filter(has_text='并行会话B')
                expect(saved_b).to_have_count(1)
                expect(page.locator('.pending-turn')).to_contain_text('并行会话A')
                expect(page.locator('#stop-answer')).to_be_visible()
                saved_b.click()
                expect(page.locator('.chat-turn')).to_have_count(1)
                expect(page.locator('.chat-turn')).to_contain_text('并行会话B')
                expect(page.locator('#question')).to_be_enabled()
                page.locator('#question').fill('保留当前草稿')
                assert unload_is_prevented(), 'Parked run must retain unload protection'
                parallel_release['并行会话A'].set()
                saved_a = page.locator('.session-link:not([data-pending-session])').filter(has_text='并行会话A')
                expect(saved_a).to_have_count(1)
                expect(page.locator('.chat-turn')).to_contain_text('并行会话B')
                expect(page.locator('#question')).to_have_value('保留当前草稿')
                expect(page.locator('#stop-answer')).to_be_hidden()
                saved_a.click()
                expect(page.locator('.chat-turn')).to_have_count(1)
                expect(page.locator('.chat-turn')).to_contain_text('并行会话A')
                expect(page.locator('.chat-turn')).not_to_contain_text('并行会话B')

                # A running session keeps its action menu clickable; only that session's
                # mutation is blocked, while unrelated completed sessions remain manageable.
                page.locator('#question').fill('运行中操作校验')
                page.locator('#send').click()
                expect(page.locator('.live-pill')).to_be_visible()
                expect(page.locator('#chat-title-btn')).to_be_enabled()
                page.locator('#chat-title-btn').click()
                page.get_by_role('button', name='删除整个会话').click()
                expect(page.locator('#notice')).to_have_text('当前会话正在运行，暂不能删除')
                expect(page.locator('#notice')).to_have_class(re.compile(r'dl-toast'))
                expect(page.locator('#notice')).to_be_hidden(timeout=3500)

                turn_delete = page.locator('.chat-turn:not(.pending-turn) .turn-actions .turn-action').last
                expect(turn_delete).to_be_enabled()
                turn_delete.click()
                expect(page.locator('#notice')).to_have_text('当前会话正在运行，暂不能删除问答')
                expect(page.locator('#notice')).to_be_hidden(timeout=3500)

                running_a_row = page.locator('.sidebar-session-row').filter(has_text='并行会话A')
                expect(running_a_row.locator('.session-link')).to_have_attribute('data-run-state', 'running')
                expect(running_a_row.locator('.session-link')).to_have_attribute('aria-current', 'true')
                running_a_row.hover()
                expect(running_a_row.locator('.session-row-more')).to_be_enabled()
                page.evaluate("""() => {
                    const notice = document.querySelector('#notice');
                    window.__noticeEvents = [];
                    window.__noticeObserver = new MutationObserver(() => {
                        const text = notice.textContent.trim();
                        if (text) window.__noticeEvents.push(text);
                    });
                    window.__noticeObserver.observe(notice, {
                        childList:true, subtree:true, characterData:true, attributes:true
                    });
                }""")
                running_a_row.locator('.session-row-more').click()
                page.get_by_role('menuitem', name='置顶会话').click()
                page.wait_for_function("() => window.__noticeEvents?.includes('当前会话正在运行，暂不能修改')")
                page.evaluate("window.__noticeObserver?.disconnect()")
                expect(page.locator('dialog[open]')).to_have_count(0)
                expect(page.locator('#notice')).to_be_hidden(timeout=3500)

                saved_b_row = page.locator('.sidebar-session-row').filter(has_text='并行会话B')
                saved_b_row.hover()
                expect(saved_b_row.locator('.session-row-pin')).to_be_enabled()
                saved_b_row.locator('.session-row-pin').click()
                expect(saved_b_row.locator('.session-row-pin')).to_have_attribute('aria-pressed', 'true')
                expect(saved_b_row.locator('.session-row-pin')).to_be_enabled()
                parallel_release['运行中操作校验'].set()
                expect(page.locator('.pending-turn')).to_have_count(0)
                expect(page.locator('#stop-answer')).to_be_hidden()
                page.wait_for_function("""() => {
                    const event = new Event('beforeunload', {cancelable: true});
                    window.dispatchEvent(event);
                    return !event.defaultPrevented;
                }""")
                assert not unload_is_prevented()
                assert not errors, errors
                browser.close()
            print('DataLens 2.0 browser smoke passed across all breakpoints, Route P1 SQLite persistence, and 6 exports')
        finally:
            release_spa_run.set()
            for event in parallel_release.values(): event.set()
            server.should_exit = True
            thread.join(5)


if __name__ == '__main__':
    run()
