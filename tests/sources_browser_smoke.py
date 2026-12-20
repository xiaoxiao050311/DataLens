"""Local file upload and source-bound conversations in real Chromium."""
import base64
from contextlib import ExitStack
import io
import json
import os
import socket
import sqlite3
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from openpyxl import Workbook
import uvicorn
from playwright.sync_api import sync_playwright, expect
from datalens.web import create_app


def run():
    os.environ['LLM_PROVIDER']='openai'
    os.environ['OPENAI_MODEL']='source-browser-stub'
    os.environ['OPENAI_BASE_URL']='http://127.0.0.1:1/v1'
    os.environ['OPENAI_API_KEY']=''
    with tempfile.TemporaryDirectory() as tmp:
        root=Path(tmp)
        calls=[]
        async def runner(question, **kwargs):
            calls.append(kwargs)
            with sqlite3.connect(kwargs['db_path'].resolve().as_uri()+'?mode=ro',uri=True) as db:
                tables=[row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")]
                if 'inventory' in tables:
                    table='inventory'
                    count=db.execute('SELECT SUM(amount) FROM inventory').fetchone()[0]
                    sql='SELECT SUM(amount) FROM inventory'
                    answer=f'总量为 {count}'
                else:
                    table=tables[0]
                    columns={row[1] for row in db.execute(f'PRAGMA table_info("{table}")')}
                    if 'cnt' in columns:
                        count=db.execute(f'SELECT SUM(cnt) FROM "{table}"').fetchone()[0]
                        sql=f'SELECT SUM(cnt) FROM "{table}"'
                        answer=f'总租赁量为 {count}'
                    else:
                        count=db.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
                        sql=f'SELECT COUNT(*) FROM "{table}"'
                        answer=f'记录数为 {count}'
            return {'messages':[{'role':'assistant','content':[SimpleNamespace(type='text',text=answer)]}],
                    'executed_sql':[sql],'query_results':[{'status':'success','sql':sql,'columns':['total'],
                    'rows':[[count]],'truncated':False,'error':None,'duration_ms':1}]}
        app=create_app(root/'history.db',agent_runner=runner)
        with socket.socket() as sock:
            sock.bind(('127.0.0.1',0));port=sock.getsockname()[1]
        server=uvicorn.Server(uvicorn.Config(app,host='127.0.0.1',port=port,log_level='warning'))
        thread=threading.Thread(target=server.run,daemon=True);thread.start()
        try:
            for _ in range(100):
                if server.started:break
                time.sleep(.05)
            assert server.started
            with sync_playwright() as pw, ExitStack() as cleanup:
                options={'headless':True,'args':['--no-sandbox']}
                executable=os.getenv('DATALENS_CHROMIUM_EXECUTABLE') or os.getenv('DATALENS_CHROMIUM')
                if executable:options['executable_path']=executable
                browser=pw.chromium.launch(**options)
                cleanup.callback(browser.close)
                page=browser.new_page(viewport={'width':1440,'height':900})
                errors=[];page.on('pageerror',lambda e:errors.append(str(e)))
                url=f'http://127.0.0.1:{port}'
                def open_source_menu():
                    menu = page.locator('#source-actions-menu')
                    if menu.get_attribute('open') is None:
                        menu.locator('summary').click()
                    expect(menu.locator('.source-action-list')).to_be_visible()

                def assert_empty_analysis_home():
                    expect(page.locator('#chat-empty')).to_be_visible()
                    expect(page.get_by_role('heading', name='今天想分析什么？', exact=True)).to_be_visible()
                    # The three suggested-prompt cards were intentionally removed from the UI.
                    expect(page.locator('#analysis-suggestions')).to_have_count(0)
                def assert_import_toast(text):
                    toast=page.locator('#source-import-error')
                    expect(toast).to_contain_text(text)
                    expect(toast).to_be_in_viewport()
                    page.wait_for_function("() => document.querySelector('#source-import-error').getAnimations().every(a => a.playState!=='running')")
                    layout=toast.evaluate('''el => {
                        const r=el.getBoundingClientRect();
                        const form=el.parentElement.querySelector('#source-upload');
                        const card=form?.getBoundingClientRect();
                        const buttons=form?.querySelectorAll('.dialog-foot button');
                        return {
                            modal:el.parentElement.matches('#source-import-dialog:modal'),
                            styled:el.classList.contains('dl-toast') && el.classList.contains('is-error'),
                            centerDelta:Math.abs(r.left+r.width/2-card.left-card.width/2),
                            gap:r.top-card.bottom, remaining:innerHeight-r.bottom,
                            width:r.width, halfWidth:card.width/2,
                            noOverlap:[...buttons].every(b=>b.getBoundingClientRect().bottom<=card.bottom)
                        };
                    }''')
                    assert layout['modal'] and layout['styled'] and layout['noOverlap'], layout
                    assert layout['centerDelta']<=2 and 7<=layout['gap']<=9, layout
                    assert layout['remaining']>=5 and layout['width']<=layout['halfWidth']+1, layout
                    expect(page.locator('#source-upload-button')).to_be_in_viewport()
                    expect(page.locator('#source-import-cancel')).to_be_in_viewport()
                    return toast
                page.goto(url+'/#analysis')
                expect(page.locator('#chat-title-btn')).to_be_hidden()
                expect(page.locator('#topbar-source-pill')).to_have_count(0)
                expect(page.locator('#chat-source')).to_be_disabled()
                expect(page.locator('#chat-import-cta')).to_be_visible()
                assert_empty_analysis_home()
                # New conversations can chat without an imported database. The
                # deleted-source history check below must still block the composer.
                expect(page.locator('#question')).to_be_enabled()
                expect(page.locator('#send')).to_be_enabled()
                page.goto(url+'/sources')
                expect(page.locator('#source-count')).to_have_count(0)
                expect(page.locator('#source-refresh')).to_have_count(0)
                expect(page.locator('#open-import-dialog')).to_be_visible()
                expect(page.locator('#source-library')).to_be_visible()
                expect(page.locator('#source-detail-pane')).to_be_hidden()
                # Asset library is centered at desktop sizes and remains within the viewport.
                for width,height in [(1920,1080),(1440,900),(1280,800),(390,844)]:
                    page.set_viewport_size({'width':width,'height':height})
                    frame=page.locator('.page-inner')
                    assert frame.evaluate("(el)=>getComputedStyle(el).maxWidth")=='1180px'
                    assert frame.evaluate("(el)=>{const r=el.getBoundingClientRect(),p=el.parentElement;const left=r.left-p.getBoundingClientRect().left-p.clientLeft;return Math.abs(left-(p.clientWidth-r.width-left))<=2}")
                    assert page.evaluate('document.documentElement.scrollWidth<=innerWidth+1')
                page.set_viewport_size({'width':1440,'height':900})
                expect(page.locator('#source-empty')).to_be_visible()
                expect(page.locator('#active-source-group .source-list-header')).to_be_visible()
                expect(page.locator('#active-source-group #source-empty')).to_be_visible()
                expect(page.locator('#source-list .source-item')).to_have_count(0)
                page.locator('#library-archived').click()
                expect(page.locator('#source-empty')).to_have_text('暂无已归档数据源。')
                expect(page.locator('#archived-source-group #source-empty')).to_be_visible()
                assert page.locator('#source-empty').evaluate('el => getComputedStyle(el).textAlign') == 'center'
                page.locator('#library-active').click()
                # Invalid submission must leave the action row uncovered, including on short screens.
                for width,height in ((1440,900),(390,650),(320,360),(700,300)):
                    page.set_viewport_size({'width':width,'height':height})
                    page.locator('#open-import-dialog').click()
                    page.locator('#source-upload-button').click()
                    toast=assert_import_toast('请选择要导入的数据文件')
                    if width==1440:
                        expect(toast).to_be_hidden(timeout=3500)
                    page.keyboard.press('Escape')
                    expect(page.locator('#source-import-dialog')).to_be_hidden()
                    expect(page.locator('#open-import-dialog')).to_be_focused()
                page.set_viewport_size({'width':1440,'height':900})
                page.locator('#open-import-dialog').click()
                page.locator('#source-file').set_input_files({'name':'inventory.csv','mimeType':'text/csv','buffer':b'item,amount\nTea,4\nCoffee,7'})
                expect(page.locator('#source-file-name')).to_have_text('inventory.csv')
                page.locator('#source-name').fill('库存表')
                page.locator('#source-upload-button').click()
                expect(page.locator('#detail-title')).to_have_text('库存表')
                expect(page.locator('#source-meta .source-meta-item')).to_have_count(2)
                expect(page.locator('#source-meta')).to_contain_text('CSV')
                expect(page.locator('#source-meta')).not_to_contain_text('工作表')
                expect(page.locator('#source-meta')).not_to_contain_text('记录数')
                expect(page.locator('#source-preview tbody tr')).to_have_count(2)
                preview_geometry = page.locator('#source-preview').evaluate("""table => {
                    const head=table.tHead.rows[0], body=table.tBodies[0], wrap=table.parentElement;
                    const original=[...body.rows], header=[...head.cells];
                    const widths=()=>JSON.stringify([...head.cells].map(cell=>cell.getBoundingClientRect().width));
                    const initial=widths();
                    const centered=[...header,...original[0].cells].every(cell=>getComputedStyle(cell).textAlign==='center');
                    try {
                        const wideRow=original[0].cloneNode(true);
                        wideRow.cells[0].textContent='不分词的超长字段值'.repeat(40);
                        body.replaceChildren(wideRow);
                        const longStable=initial===widths();
                        body.replaceChildren();
                        const emptyStable=initial===widths();
                        for (let i=0;i<14;i++) head.append(header[0].cloneNode(true));
                        wrap.scrollLeft=9999;
                        return {centered,longStable,emptyStable,wide:wrap.scrollLeft>0};
                    } finally {
                        head.replaceChildren(...header); body.replaceChildren(...original); wrap.scrollLeft=0;
                    }
                }""")
                assert all(preview_geometry.values()), preview_geometry
                expect(page.locator('#source-schema')).to_contain_text('INTEGER')
                expect(page.locator('#source-table option')).to_have_count(1)
                expect(page.locator('#source-analyze')).to_have_text('使用此数据源分析 ↗')
                expect(page.locator('#profile-fields tbody tr')).to_have_count(2)
                page.locator('#sources-tab-semantics').click()
                assert page.locator('#panel-semantics .profile-table-scroll').evaluate('(el)=>el.scrollWidth<=el.clientWidth+1')
                for width in (1440, 390):
                    page.set_viewport_size({'width':width,'height':900})
                    semantic_layout = page.locator('#profile-fields').evaluate("""table => {
                        const wrap=table.parentElement, headerCell=table.tHead.rows[0].cells[6];
                        const box=el=>el.getBoundingClientRect(), center=el=>(box(el).left+box(el).right)/2;
                        const rows=[...table.tBodies[0].rows], centerLine=center(headerCell);
                        const auto=rows.find(row=>row.querySelector('.profile-status.auto'));
                        const pending=rows.find(row=>row.querySelector('.profile-confirm'));
                        const status=auto.querySelector('.profile-status'), pct=auto.querySelector('.profile-confidence small');
                        const before=center(status), original=pct.textContent;
                        pct.textContent='9%'; const small=center(status), pctLeft=box(pct).left;
                        pct.textContent='100%'; const large=center(status), pctRight=box(pct).right;
                        pct.textContent=original;
                        wrap.scrollTop=0;
                        const headTop=box(headerCell).top, headBottom=box(headerCell).bottom;
                        const firstTop=box(rows[0]).top;
                        const heights=rows.map(row=>({height:box(row).height, action:!!row.querySelector('.profile-confirm')}));
                        const statusDeltas=rows.map(row=>Math.abs(center(row.querySelector('.profile-status'))-centerLine));
                        const buttonDelta=Math.abs(center(pending.querySelector('.profile-confirm'))-centerLine);
                        const firstBefore=box(rows[0]).bottom;
                        const autoscroll=()=>wrap.scrollLeft=9999;
                        if (innerWidth < 400) autoscroll();
                        const horizontal=wrap.scrollLeft;
                        wrap.scrollLeft=0;
                        const copies=Array.from({length:20},()=>rows[0].cloneNode(true));
                        table.tBodies[0].append(...copies);
                        let sticky;
                        try {
                            wrap.scrollTop=195;
                            sticky={scroll:wrap.scrollTop, headDelta:Math.abs(box(headerCell).top-headTop),
                                    rowMoved:firstBefore-box(rows[0]).bottom};
                        } finally {
                            copies.forEach(row=>row.remove()); wrap.scrollTop=0;
                        }
                        return {
                            heights, statusDeltas, buttonDelta, pctDelta:Math.max(Math.abs(before-small),Math.abs(large-small)),
                            pctNonoverlap:pctLeft>=box(status).right && pctRight<=box(auto.cells[6]).right, firstTop, headBottom,
                            horizontal, sticky
                        };
                    }""")
                    assert abs(semantic_layout["firstTop"]-semantic_layout["headBottom"]) <= 2, semantic_layout
                    heights = [row["height"] for row in semantic_layout["heights"]]
                    assert max(heights)-min(heights) <= 1, semantic_layout
                    assert max(semantic_layout["statusDeltas"]+[semantic_layout["buttonDelta"],semantic_layout["pctDelta"]]) <= 1.5, semantic_layout
                    assert semantic_layout["pctNonoverlap"], semantic_layout
                    assert semantic_layout["sticky"]["scroll"]>0 and semantic_layout["sticky"]["headDelta"]<=2 and semantic_layout["sticky"]["rowMoved"]>100, semantic_layout
                    if width == 390:
                        assert semantic_layout["horizontal"] > 0, semantic_layout
                page.set_viewport_size({'width':1440,'height':900})
                expect(page.locator('#profile-save')).to_be_enabled()
                page.locator('#profile-save').click()
                expect(page.locator('#profile-save-feedback')).to_have_text('没有待保存的字段设置')
                assert page.locator('#profile-save-feedback').evaluate("""el => {
                    const table=el.closest('#panel-semantics').querySelector('.profile-table-scroll');
                    return el.getBoundingClientRect().top >= table.getBoundingClientRect().bottom;
                }""")
                expect(page.locator('#profile-save')).to_be_enabled()
                amount_row=page.locator('#profile-fields tbody tr').filter(has_text='amount')
                expect(amount_row.locator('.profile-status')).to_have_text('自动识别')
                page.locator('#sources-tab-semantics').click()
                amount_row.locator('.field-open').click()
                page.locator('#field-inspector .profile-unit').fill('items')
                page.locator('#field-inspector-close').click()
                page.locator('#sources-tab-semantics').click()
                amount_row.locator('.field-open').click()
                page.locator('#field-inspector .profile-aggregation').select_option('sum')
                page.locator('#field-inspector-close').click()
                item_row=page.locator('#profile-fields tbody tr').filter(has_text='item')
                expect(item_row.locator('.profile-status')).to_have_text('待确认')
                page.locator('#sources-tab-semantics').click()
                item_row.locator('.field-open').click()
                expect(page.locator('#field-inspector .profile-aggregation')).to_be_disabled()
                page.locator('#field-inspector .profile-unit').fill('category')
                page.locator('#field-inspector-close').click()
                expect(item_row.locator('.profile-confirm')).to_be_enabled()
                expect(page.locator('#profile-save')).to_be_enabled()
                page.locator('#profile-save').click()
                expect(amount_row.locator('.profile-status')).to_have_text('自动识别')
                expect(amount_row.locator('.profile-role')).to_have_value('measure')
                expect(amount_row.locator('.profile-unit')).to_have_value('items')
                expect(amount_row.locator('.profile-aggregation')).to_have_value('sum')
                expect(item_row.locator('.profile-status')).to_have_text('待确认')
                expect(item_row.locator('.profile-unit')).to_have_value('category')
                item_row=page.locator('#profile-fields tbody tr').filter(has_text='item')
                page.locator('#sources-tab-semantics').click()
                item_row.locator('.profile-confirm').click()
                expect(item_row.locator('.profile-role')).to_have_value('text')
                page.locator('#profile-save').click()
                expect(amount_row.locator('.profile-status')).to_have_text('自动识别')
                expect(item_row.locator('.profile-status')).to_have_text('已确认')
                source_desktop=page.screenshot(type='jpeg',quality=55)
                if os.getenv('CI'):
                    encoded=base64.b64encode(source_desktop).decode()
                    for i in range(0,len(encoded),6000):
                        print('SOURCE_DESKTOP_SCREENSHOT:'+encoded[i:i+6000])
                expect(page.locator('#source-active-count')).to_have_text('1')
                page.locator('#source-back').click()
                expect(page.locator('#source-library')).to_be_visible()
                assert page.locator('#source-list .source-item').first.evaluate("""row => {
                    const header = document.querySelector('#active-source-group .source-list-header');
                    if (!header.getClientRects().length) return true;
                    const center = el => { const r = el.getBoundingClientRect(); return r.left + r.width / 2; };
                    return [...row.children].every((cell,i) => Math.abs(center(cell) - center(header.children[i])) < 2)
                        && [...row.children].every(cell => getComputedStyle(cell).textAlign === 'center');
                }""")
                page.locator('#source-list').evaluate("""list => {
                    const row = list.firstElementChild;
                    for (let i=0;i<35;i++) { const copy=row.cloneNode(true); copy.dataset.overflowFixture='1'; list.append(copy); }
                }""")
                assert page.locator('#active-source-group').evaluate("""el => {
                    const header=el.querySelector('.source-list-header');
                    const before=header.getBoundingClientRect().top;
                    if (el.scrollHeight <= el.clientHeight) return false;
                    el.scrollTop=el.scrollHeight;
                    return el.scrollTop>0 && Math.abs(header.getBoundingClientRect().top-before)<2;
                }""")
                page.locator('#source-list').evaluate("""list => {
                    list.querySelectorAll('[data-overflow-fixture]').forEach(el=>el.remove()); list.parentElement.scrollTop=0;
                }""")
                row_menu=page.locator('.source-library-row').filter(has_text='库存表').locator('.source-row-menu')
                row_menu.locator('summary').click()
                expect(row_menu.get_by_role('link',name='开始分析 ↗')).to_be_visible()
                page.keyboard.press('Escape')
                source_search_icon = page.locator('.search-field').filter(has=page.locator('#source-search')).locator('.search-icon')
                expect(source_search_icon).to_be_visible()
                expect(source_search_icon).to_have_css('width', '18px')
                expect(source_search_icon.locator('use')).to_have_attribute('href', '/static/icons/sprite.svg?v=2.0.12#icon-search')
                page.locator('#source-search').fill('库存表')
                expect(page.locator('#source-list .source-item')).to_have_count(1)
                expect(page.locator('#source-list .source-item')).to_have_attribute('title','库存表')
                page.locator('#source-search').fill('')
                assert not calls
                page.set_viewport_size({'width':390,'height':844})
                page.wait_for_timeout(220)
                expect(page.locator('#open-sidebar')).to_be_visible()
                expect(page.locator('#source-list .source-item').first).to_be_visible()
                assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                mobile_source = page.screenshot(type='jpeg',quality=55)
                if os.getenv('CI'):
                    encoded = base64.b64encode(mobile_source).decode()
                    for i in range(0,len(encoded),6000):
                        print('SOURCE_MOBILE_SCREENSHOT:'+encoded[i:i+6000])
                page.set_viewport_size({'width':1440,'height':900})
                page.locator('#source-list .source-item[title="库存表"]').click()
                expect(page.locator('#source-library')).to_be_hidden()
                expect(page.locator('#panel-preview')).to_be_visible()
                expect(page.locator('#sources-tab-preview')).to_have_attribute('aria-selected','true')
                # Detail and library share the centered layout at every breakpoint.
                for width,height in [(2048,1008),(1440,900),(1280,800),(390,844)]:
                    page.set_viewport_size({'width':width,'height':height})
                    frame=page.locator('.page-inner')
                    assert frame.evaluate("(el)=>getComputedStyle(el).maxWidth")=='1180px'
                    assert frame.evaluate("""el => {
                        const r=el.getBoundingClientRect(), p=el.parentElement.getBoundingClientRect();
                        return Math.abs((r.left-p.left)-(p.right-r.right)) <= 2;
                    }""")
                    assert page.evaluate('document.documentElement.scrollWidth<=innerWidth+1')
                page.set_viewport_size({'width':1440,'height':900})
                page.locator('#source-analyze').click()
                expect(page.locator('#chat-source-name')).to_have_text('库存表')
                assert_empty_analysis_home()
                expect(page.locator('#chat-source')).to_be_enabled()
                expect(page.locator('#chat-source-chevron')).to_be_visible()
                page.locator('#chat-source').press('Enter')
                expect(page.locator('#source-menu')).to_be_visible()
                expect(page.locator('#source-menu').get_by_role('button', name='库存表', pressed=True)).to_be_visible()
                page.keyboard.press('Escape')
                expect(page.locator('#source-menu')).to_be_hidden()
                expect(page.locator('#chat-source')).to_be_focused()
                page.locator('#chat-source').click()
                page.locator('#source-menu-schema').click()
                expect(page.get_by_role('heading', name='表结构 · 库存表')).to_be_visible()
                page.get_by_role('button', name='关闭表结构').click()
                expect(page.locator('#chat-source')).to_be_focused()
                page.locator('#question').fill('统计总量')
                page.locator('#send').click()
                expect(page.locator('.answer-content')).to_contain_text('总量为 11')
                expect(page.locator('#chat-source')).to_be_disabled()
                expect(page.locator('#chat-source-chevron')).to_be_hidden()
                expect(page.locator('#chat-title-btn')).to_be_visible()
                expect(page.locator('#topbar-source-pill')).to_have_count(0)
                page.locator('#chat-title-btn').click()
                page.locator('#topbar-session-menu').get_by_role('button', name='查看表结构').click()
                expect(page.get_by_role('heading', name='表结构 · 库存表')).to_be_visible()
                page.get_by_role('button', name='关闭表结构').click()
                expect(page.locator('.session-link')).to_have_count(1)
                page.reload()
                expect(page.locator('#chat-source-name')).to_have_text('库存表')
                expect(page.locator('#chat-source')).to_be_disabled()
                page.locator('#new-session').click()
                expect(page.locator('#chat-source')).to_be_enabled()
                expect(page.locator('#chat-source-name')).to_have_text('库存表')
                assert_empty_analysis_home()
                page.goto(url+'/sources')
                page.locator('.source-item[title="库存表"]').click()
                expect(page.locator('#detail-title')).to_have_text('库存表')
                persisted_amount=page.locator('#profile-fields tbody tr').filter(has_text='amount')
                expect(persisted_amount.locator('.profile-status')).to_have_text('自动识别')
                expect(persisted_amount.locator('.profile-unit')).to_have_value('items')
                expect(persisted_amount.locator('.profile-aggregation')).to_have_value('sum')
                persisted_item=page.locator('#profile-fields tbody tr').filter(has_text='item')
                expect(persisted_item.locator('.profile-status')).to_have_text('已确认')
                expect(persisted_item.locator('.profile-role')).to_have_value('text')
                expect(persisted_item.locator('.profile-unit')).to_have_value('category')
                open_source_menu()
                page.locator('#source-archive').click()
                expect(page.locator('#detail-state')).to_have_text('已归档')
                expect(page.locator('#source-archived-list .source-item')).to_have_count(1)
                expect(page.locator('#source-archived-list .source-item')).to_have_attribute('title','库存表')
                expect(page.locator('#source-analyze')).to_be_hidden()
                page.goto(url+'/#analysis')
                expect(page.locator('.session-link')).to_have_count(1)
                expect(page.locator('#chat-source')).to_be_disabled()
                page.locator('.session-link').first.click()
                expect(page.locator('#chat-source-name')).to_contain_text('已归档')
                assert 'data_source_kind' not in calls[0]
                assert calls[0]['semantic_context']
                assert len(calls)==1
                page.goto(url+'/sources')
                page.locator('#library-archived').click()
                page.locator('#source-archived-list .source-item').click()
                expect(page.locator('#detail-state')).to_have_text('已归档')
                open_source_menu()
                page.locator('#sources-tab-manage').click()
                page.locator('#edit-name').fill('库存表-更新')
                page.locator('#source-edit button[type="submit"]').click()
                expect(page.locator('#detail-title')).to_have_text('库存表-更新')
                open_source_menu()
                page.locator('#sources-tab-manage').click()
                page.locator('#edit-name').fill('库存表')
                page.locator('#source-edit button[type="submit"]').click()
                expect(page.locator('#detail-title')).to_have_text('库存表')
                open_source_menu()
                page.locator('#source-archive').click()
                expect(page.locator('#detail-state')).to_have_text('可使用')
                page.locator('#source-back').click()
                page.locator('#library-active').click()
                expect(page.locator('#source-list .source-item[title="库存表"]')).to_be_visible()
                expect(page.locator('#source-archived-list .source-item')).to_have_count(0)
                # Import an attributed, non-e-commerce public dataset to validate generic schema handling.
                bike_fixture = Path(__file__).parent / 'fixtures' / 'uci_bike_sharing_hour_sample.csv'
                page.goto(url+'/sources')
                page.locator('#open-import-dialog').click()
                page.locator('#source-file').set_input_files(str(bike_fixture))
                expect(page.locator('#source-file-name')).to_have_text('uci_bike_sharing_hour_sample.csv')
                page.locator('#source-name').fill('Capital Bikeshare')
                page.locator('#source-upload-button').click()
                expect(page.locator('#detail-title')).to_have_text('Capital Bikeshare')
                expect(page.locator('#source-preview tbody tr')).to_have_count(20)
                expect(page.locator('#profile-fields tbody tr')).to_have_count(17)

                date_row = page.locator('#profile-fields tbody tr').filter(has_text='dteday')
                count_row = page.locator('#profile-fields tbody tr').filter(has_text='cnt')
                index_row = page.locator('#profile-fields tbody tr').filter(has_text='instant')
                expect(date_row.locator('.profile-status')).to_have_text('待确认')
                expect(count_row.locator('.profile-status')).to_have_text('待确认')
                expect(index_row.locator('.profile-status')).to_have_text('待确认')
                page.locator('#sources-tab-semantics').click()
                date_row.locator('.profile-confirm').click()
                page.locator('#sources-tab-semantics').click()
                count_row.locator('.field-open').click()
                page.locator('#field-inspector .profile-unit').fill('rentals')
                page.locator('#field-inspector-close').click()
                page.locator('#sources-tab-semantics').click()
                count_row.locator('.profile-confirm').click()
                page.locator('#sources-tab-semantics').click()
                count_row.locator('.field-open').click()
                page.locator('#field-inspector .profile-aggregation').select_option('sum')
                page.locator('#field-inspector-close').click()
                page.locator('#profile-save').click()
                expect(date_row.locator('.profile-status')).to_have_text('已确认')
                expect(date_row.locator('.profile-role')).to_have_value('time')
                expect(count_row.locator('.profile-status')).to_have_text('已确认')
                expect(count_row.locator('.profile-role')).to_have_value('measure')
                expect(count_row.locator('.profile-unit')).to_have_value('rentals')
                expect(count_row.locator('.profile-aggregation')).to_have_value('sum')
                expect(index_row.locator('.profile-status')).to_have_text('待确认')
                expect(index_row.locator('.profile-role')).to_have_value('measure')
                expect(index_row.locator('.profile-confirm')).to_be_enabled()

                page.locator('#source-analyze').click()
                expect(page.locator('#chat-source-name')).to_have_text('Capital Bikeshare')
                expect(page.locator('#topbar-source-pill')).to_have_count(0)
                page.locator('#chat-source').click()
                page.locator('#source-menu').get_by_role('button', name='库存表').click()
                expect(page.locator('#chat-source-name')).to_have_text('库存表')
                expect(page.locator('#source-menu')).to_be_hidden()
                page.locator('#chat-source').click()
                page.locator('#source-menu').get_by_role('button', name='Capital Bikeshare').click()
                expect(page.locator('#chat-source-name')).to_have_text('Capital Bikeshare')
                assert_empty_analysis_home()
                page.locator('#question').fill('统计总租赁量')
                page.locator('#send').click()
                expect(page.locator('.answer-content')).to_contain_text('总租赁量为')
                expect(page.locator('.raw-result-details')).to_have_count(0)
                page.locator('.evidence-bar').get_by_role('button', name='数据结果').click()
                expect(page.locator('#inspector-panel')).to_be_visible()
                expect(page.locator('#inspector-panel')).to_contain_text('total')
                page.locator('#inspector-close').click()
                expect(page.locator('#chat-source')).to_be_disabled()
                assert 'data_source_kind' not in calls[1]
                assert calls[1]['semantic_context']
                semantic_payload = json.loads(calls[1]['semantic_context'].split('\n', 1)[1])
                semantic_fields = {field['column']: field for field in semantic_payload['fields']}
                assert semantic_fields['dteday']['status'] == 'user_confirmed'
                assert semantic_fields['dteday']['role'] == 'time'
                assert semantic_fields['cnt']['status'] == 'user_confirmed'
                assert semantic_fields['cnt']['role'] == 'measure'
                assert semantic_fields['cnt']['aggregation'] == 'sum'
                assert semantic_fields['cnt']['unit'] == 'rentals'
                assert semantic_fields['instant']['status'] == 'needs_confirmation'
                assert '2011-01-01' not in calls[1]['semantic_context']
                assert len(calls) == 2
                bike_screenshot = page.screenshot(type='jpeg',quality=55)
                if os.getenv('CI'):
                    encoded = base64.b64encode(bike_screenshot).decode()
                    for i in range(0,len(encoded),6000):
                        print('BIKE_DATASET_WORKBENCH_SCREENSHOT:'+encoded[i:i+6000])
                # Phase D: XLSX multi-sheet navigation, field-quality counts, original headers and draft safety.
                page.goto(url+'/sources')
                workbook=Workbook()
                events=workbook.active
                events.title='Event Log'
                events.append(['record id','amount','segment'])
                events.append(['evt-1',12,'A'])
                events.append(['evt-2',None,'B'])
                events.append(['evt-3',20,'C'])
                summary=workbook.create_sheet('Summary')
                summary.append(['metric','value'])
                summary.append(['events',3])
                workbook_buffer=io.BytesIO()
                workbook.save(workbook_buffer)
                page.locator('#open-import-dialog').click()
                page.locator('#source-file').set_input_files({
                    'name':'quality.xlsx',
                    'mimeType':'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
                    'buffer':workbook_buffer.getvalue()
                })
                page.locator('#source-name').fill('质量数据')
                page.locator('#source-upload-button').click()
                expect(page.locator('#detail-title')).to_have_text('质量数据')
                expect(page.locator('#source-table option')).to_have_count(2)
                table_picker = page.locator('.dl-select').filter(has=page.locator('#source-table')).locator('.dl-select-trigger')
                table_picker.click()
                page.get_by_role('option',name='Event_Log',exact=True).click()
                expect(page.locator('#source-table')).to_have_value('Event_Log')
                expect(page.locator('#panel-preview')).to_have_attribute('aria-busy','false')
                expect(page.locator('#panel-semantics')).to_have_attribute('aria-busy','false')
                expect(page.locator('#profile-fields tbody tr')).to_have_count(3)
                amount_row=page.locator('#profile-fields tbody tr').filter(has_text='amount')
                expect(amount_row.locator('.profile-non-null')).to_have_text('2')
                expect(amount_row.locator('.profile-null-count > span')).to_have_text('1')
                expect(amount_row.locator('.profile-null-count .profile-subvalue')).to_have_text('33.3% 缺失率')
                page.locator('#sources-tab-profile').click()
                expect(page.locator('#quality-fields tbody tr').filter(has_text='amount')).to_contain_text('33.3% 缺失率')
                metrics = page.locator('#profile-metrics')
                expect(metrics.locator('dt')).to_have_text(['记录数','字段数','空值单元格','完整率'])
                expect(metrics.locator('.profile-metric-amount')).to_have_text(['3','3','1','88.9%'])
                expect(metrics.locator('.profile-metric').nth(2)).to_have_attribute('title','缺失比例 11.1%')
                expect(metrics.locator('.profile-metric').nth(3)).to_have_attribute('title','按字段单元格计算')
                for width, height, columns in [(1440,900,4),(390,650,2),(320,360,4)]:
                    page.set_viewport_size({'width':width,'height':height})
                    page.wait_for_function('([w,h]) => innerWidth === w && innerHeight === h',arg=[width,height])
                    assert metrics.evaluate('''(strip, columns) => {
                        const tracks = new Set([...strip.children].map(el=>Math.round(el.getBoundingClientRect().left)));
                        return tracks.size===columns && strip.scrollWidth<=strip.clientWidth+1 &&
                            (innerHeight>480 || strip.offsetHeight<45);
                    }''',arg=columns), (width,height)
                    expect(page.locator('#quality-fields tbody tr')).to_have_count(3)
                page.set_viewport_size({'width':1440,'height':900})
                assert page.locator('#quality-fields').evaluate("""table => {
                    const head = [...table.tHead.rows[0].cells], row = [...table.tBodies[0].rows[0].cells];
                    const center = el => { const r=el.getBoundingClientRect(); return (r.left+r.right)/2; };
                    return [...table.querySelectorAll('.profile-field-name strong,.profile-original-name')].every(el=>Math.abs(center(el)-center(head[0]))<1)
                        && head.every((th,i) => Math.abs(th.getBoundingClientRect().left - row[i].getBoundingClientRect().left) < 1)
                        && [...head,...row].every(cell => getComputedStyle(cell).textAlign === 'center')
                        && [...table.querySelectorAll('.profile-number > .profile-subvalue')].every(el => getComputedStyle(el).textAlign === 'center');
                }""")
                page.locator('#sources-tab-semantics').click()
                record_row=page.locator('#profile-fields tbody tr').filter(has_text='record_id')
                expect(record_row.locator('.profile-original-name')).to_have_text('原始名：record id')
                segment_row=page.locator('#profile-fields tbody tr').filter(has_text='segment')
                expect(segment_row.locator('.profile-status')).to_have_text('待确认')
                page.locator('#sources-tab-semantics').click()
                segment_row.locator('.profile-role').select_option('dimension')
                expect(segment_row.locator('.profile-status')).to_have_text('待保存')
                expect(page.locator('#profile-pending')).not_to_contain_text('1 个待确认')
                expect(page.locator('#profile-pending')).to_contain_text('1 项待保存')
                expect(page.locator('#profile-save')).to_have_text('保存 1 项修改')
                # Returning to the library or switching sources must not silently discard drafts.
                page.locator('#source-back').click()
                confirm=page.locator('dialog[open]')
                expect(confirm).to_contain_text('放弃未保存的语义修改')
                confirm.get_by_role('button',name='取消',exact=True).click()
                expect(page.locator('#source-detail-pane')).to_be_visible()
                expect(segment_row.locator('.profile-status')).to_have_text('待保存')
                current_source=page.locator('#source-switch').input_value()
                page.locator('#source-switch').select_option(label='库存表')
                confirm=page.locator('dialog[open]')
                expect(confirm).to_contain_text('放弃未保存的语义修改')
                confirm.get_by_role('button',name='取消',exact=True).click()
                expect(page.locator('#source-switch')).to_have_value(current_source)
                expect(segment_row.locator('.profile-role')).to_have_value('dimension')
                expect(page.locator('#profile-save')).to_be_enabled()
                native_dialogs=[]
                def dismiss_native_dialog(dialog):
                    native_dialogs.append(dialog.type)
                    dialog.dismiss()
                page.on('dialog',dismiss_native_dialog)
                page.locator('#source-analyze').click()
                leave_confirm=page.locator('dialog[open]')
                expect(leave_confirm).to_contain_text('当前数据源有未保存的字段语义修改')
                leave_confirm.get_by_role('button',name='取消',exact=True).click()
                expect(page).to_have_url(url+'/sources')
                expect(segment_row.locator('.profile-status')).to_have_text('待保存')
                expect(page.locator('#profile-save')).to_be_enabled()
                assert native_dialogs==[],native_dialogs
                page.locator('#source-table').select_option('Summary')
                expect(page.locator('#table-row-count')).to_contain_text('1 行 · 2 列')
                expect(page.locator('#source-preview tbody tr')).to_have_count(1)
                expect(page.locator('#profile-pending')).to_contain_text('1 项待保存')
                expect(page.locator('#profile-save')).to_have_text('保存 1 项修改')
                expect(page.locator('#profile-save')).to_be_enabled()
                # Profile errors must preserve drafts but prevent saving against an unloaded table.
                profile_route='**/api/sources/*/profile'
                page.route(profile_route, lambda route: route.abort())
                page.locator('#source-table').select_option('Event_Log')
                expect(page.locator('#profile-summary')).to_have_text('数据画像读取失败')
                expect(page.locator('#profile-save')).to_be_enabled()
                page.locator('#profile-save').click()
                expect(page.locator('#profile-save-feedback')).to_contain_text('请先选择数据表')
                expect(page.locator('#profile-pending')).to_contain_text('1 项待保存')
                expect(page.locator('#source-table')).to_have_value('Event_Log')
                page.unroute(profile_route)
                page.locator('#source-table').select_option('Summary')
                expect(page.locator('#profile-save')).to_be_enabled()
                expect(page.locator('#source-table')).to_have_value('Summary')
                expect(page.locator('#profile-pending')).to_contain_text('1 项待保存')
                page.locator('#source-table').select_option('Event_Log')
                segment_row=page.locator('#profile-fields tbody tr').filter(has_text='segment')
                expect(segment_row.locator('.profile-role')).to_have_value('dimension')
                expect(segment_row.locator('.profile-status')).to_have_text('待保存')
                page.locator('#sources-tab-semantics').click()
                pending_semantics = []
                def hold_semantics(route):
                    pending_semantics.append(route)
                semantics_route = '**/api/sources/*/semantics'
                page.route(semantics_route, hold_semantics)
                with page.expect_request(semantics_route):
                    page.locator('#profile-save').click()
                expect(page.locator('#profile-save')).to_be_disabled()
                expect(page.locator('#source-back')).to_be_enabled()
                page.locator('#source-back').click()
                expect(page.locator('#source-message')).to_contain_text('当前数据源操作正在处理中')
                page.locator('#profile-fields tbody tr').filter(has_text='segment').locator('.field-open').click()
                expect(page.locator('#field-inspector')).to_be_visible()
                expect(page.locator('#field-inspector .profile-role')).to_be_disabled()
                page.locator('#field-inspector-close').click()
                assert len(pending_semantics) == 1
                pending_semantics.pop().continue_()
                page.unroute(semantics_route, hold_semantics)
                expect(page.locator('#profile-save-feedback')).to_contain_text('字段语义已保存')
                assert page.locator('#profile-save-feedback').evaluate("""el => {
                    const table=el.closest('#panel-semantics').querySelector('.profile-table-scroll');
                    return el.getBoundingClientRect().top >= table.getBoundingClientRect().bottom;
                }""")
                expect(page.locator('#profile-save')).to_have_text('保存字段设置')
                expect(page.locator('#profile-save')).to_have_attribute('aria-busy','false')
                expect(page.locator('#profile-fields tbody tr').filter(has_text='segment').locator('.profile-status')).to_have_text('已确认')
                page.reload()
                page.locator('.source-item[title="质量数据"]').click()
                expect(page.locator('#profile-fields tbody tr').filter(has_text='segment').locator('.profile-status')).to_have_text('已确认')
                expect(page.locator('#profile-fields tbody tr').filter(has_text='amount').locator('.profile-null-count > span')).to_have_text('1')
                # SQLite upload uses the same registry and source picker as CSV/XLSX.
                from contextlib import closing
                sqlite_path = Path(tmp) / 'relational.db'
                with closing(sqlite3.connect(sqlite_path)) as db, db:
                    db.executescript('CREATE TABLE parent(id INTEGER PRIMARY KEY); CREATE TABLE child(id INTEGER PRIMARY KEY,parent_id INTEGER REFERENCES parent(id),amount REAL); INSERT INTO parent VALUES(1); INSERT INTO child VALUES(1,1,12.5);')
                page.locator('#open-import-dialog').click()
                page.locator('#source-file').set_input_files(str(sqlite_path))
                page.locator('#source-name').fill('SQLite 关联数据')
                page.locator('#source-upload-button').click()
                expect(page.locator('#detail-title')).to_have_text('SQLite 关联数据')
                expect(page.locator('#source-meta')).to_contain_text('SQLite')
                expect(page.locator('#source-table option')).to_have_count(2)
                page.locator('#source-table').select_option('child')
                expect(page.locator('#source-schema')).to_contain_text('PK')
                expect(page.locator('#source-preview tbody tr')).to_have_count(1)
                page.locator('#source-analyze').click()
                expect(page.locator('#chat-source-name')).to_have_text('SQLite 关联数据')
                page.goto(url+'/evaluation')
                page.locator('#eval-new').click()
                assert page.locator('.page-inner').evaluate('(el)=>getComputedStyle(el).maxWidth')=='1180px'
                page.locator('#eval-source-switch').click()
                expect(page.locator('#eval-source-menu')).to_contain_text('SQLite 关联数据')
                # E7: delete only the managed inventory source; retained conversation and test set remain readable.
                inventory = next(item for item in page.request.get(url+'/api/sources').json()
                                 if item['name']=='库存表')
                sid=inventory['id']
                created=page.request.post(url+'/api/evaluation/datasets',data={
                    'source_id':sid,'name':'历史库存测试'
                })
                assert created.ok,created.text()
                page.goto(url+'/sources')
                page.locator('.source-item[title="库存表"]').click()
                expect(page.locator('#detail-title')).to_have_text('库存表')
                open_source_menu()
                page.locator('#source-delete').click()
                expect(page.locator('#source-delete-dialog')).to_be_visible()
                expect(page.locator('#source-delete-summary')).to_contain_text('关联会话')
                expect(page.locator('#source-delete-summary')).to_contain_text('历史库存测试')
                expect(page.locator('#source-delete-confirm')).to_be_enabled()
                page.locator('#source-delete-cancel').click()
                expect(page.locator('#source-delete-dialog')).to_be_hidden()
                expect(page.locator('.source-item[title="库存表"]')).to_have_count(1)
                def block_active_delete(route):
                    route.fulfill(json={
                        'source': {'name':'库存表','filename':'inventory.csv'},
                        'references': {'conversations':{},'evaluation_datasets':{},'evaluation_reports':{}},
                        'active': {'analysis':1,'evaluation':0},
                        'active_total':1
                    })
                dependency_url=f"{url}/api/sources/{sid}/dependencies"
                page.route(dependency_url, block_active_delete)
                open_source_menu()
                page.locator('#source-delete').click()
                expect(page.locator('#source-delete-active')).to_contain_text('当前有任务正在使用此数据源')
                expect(page.locator('#source-delete-confirm')).to_be_enabled()
                page.locator('#source-delete-confirm').click()
                expect(page.locator('#source-message')).to_have_text('当前有任务正在使用此数据源，请等待任务结束后再删除')
                expect(page.locator('#source-delete-dialog')).to_be_visible()
                page.locator('#source-delete-cancel').click()
                page.unroute(dependency_url, block_active_delete)
                open_source_menu()
                page.locator('#source-delete').click()
                expect(page.locator('#source-delete-confirm')).to_be_enabled()
                page.locator('#source-delete-confirm').click()
                expect(page.locator('#source-delete-dialog')).to_be_hidden()
                expect(page.locator('.source-item[title="库存表"]')).to_have_count(0)
                expect(page.locator('#source-message')).to_contain_text('已永久删除')
                page.goto(url+'/#analysis')
                page.locator('.session-link').filter(has_text='统计总量').click()
                expect(page.locator('#chat-source-name')).to_contain_text('已永久删除')
                expect(page.locator('.answer-content')).to_contain_text('总量为 11')
                expect(page.locator('#question')).to_be_disabled()
                page.goto(url+'/evaluation')
                page.locator('#eval-new').click()
                page.locator('#eval-source-switch').click()
                page.locator('#eval-source-menu button').filter(has_text='库存表（已永久删除）').click()
                expect(page.locator('#eval-dataset-meta')).to_contain_text('原数据源已永久删除')
                expect(page.locator('#eval-start')).to_be_enabled()
                page.locator('#eval-start').click()
                create_toast = page.locator('#eval-create-selection-toast')
                expect(create_toast).to_contain_text('当前测试集不可用')
                expect(create_toast).to_be_hidden()
                expect(page.locator('#eval-manage-questions')).to_be_enabled()
                page.locator('#eval-manage-questions').click()
                expect(page.locator('#eval-manage-dialog')).to_be_visible()
                expect(page.locator('#eval-case-add')).to_be_enabled()
                page.locator('#eval-case-add').click()
                manage_toast = page.locator('#eval-manage-selection-toast')
                expect(manage_toast).to_contain_text('当前数据源版本不可用')
                expect(manage_toast).to_be_hidden()
                page.locator('#eval-manage-close').click()
                # E8: download both portable formats and restore through the same import UI.
                page.goto(url+'/sources')
                page.locator('.source-item[title="质量数据"]').click()
                expect(page.locator('#detail-title')).to_have_text('质量数据')
                open_source_menu()
                page.locator('#source-export').click()
                expect(page.locator('#source-export-dialog')).to_be_visible()
                pending_export = []
                def hold_export(route):
                    pending_export.append(route)
                export_route = '**/api/sources/*/export/db'
                page.route(export_route, hold_export)
                with page.expect_download() as raw_info:
                    with page.expect_request(export_route):
                        page.locator('#source-export-db').click()
                    expect(page.locator('#source-export-db')).to_be_disabled()
                    expect(page.locator('#source-export-close')).to_be_enabled()
                    expect(page.locator('#source-export-cancel')).to_be_enabled()
                    page.locator('#source-export-close').click()
                    expect(page.locator('#source-export-dialog')).to_be_hidden()
                    assert len(pending_export) == 1
                    pending_export.pop().continue_()
                page.unroute(export_route, hold_export)
                raw=raw_info.value
                assert raw.suggested_filename.endswith('.db')
                assert Path(raw.path()).read_bytes()[:16] == b'SQLite format 3\x00'
                expect(page.locator('#source-export-dialog')).to_be_hidden()
                open_source_menu()
                page.locator('#source-export').click()
                with page.expect_download() as backup_info:
                    page.locator('#source-export-zip').click()
                backup=backup_info.value
                assert backup.suggested_filename.endswith('.zip')
                backup_path=root/'portable.zip'
                backup.save_as(backup_path)
                expect(page.locator('#source-export-dialog')).to_be_hidden()
                page.locator('#open-import-dialog').click()
                page.locator('#source-file').set_input_files(str(backup_path))
                expect(page.locator('#source-upload-button')).to_have_text('恢复备份')
                page.locator('#source-name').fill('恢复质量数据')
                page.locator('#source-upload-button').click()
                expect(page.locator('#detail-title')).to_have_text('恢复质量数据')
                expect(page.locator('#profile-fields tbody tr').filter(has_text='segment').locator('.profile-status')).to_have_text('已确认')
                expect(page.locator('.source-item[title="质量数据"]')).to_have_count(1)
                page.locator('#source-analyze').click()
                expect(page.locator('#chat-source-name')).to_have_text('恢复质量数据')
                page.goto(url+'/evaluation')
                page.locator('#eval-new').click()
                page.locator('#eval-source-switch').click()
                expect(page.locator('#eval-source-menu')).to_contain_text('恢复质量数据')
                # E9: archive preserves access to existing test sets without enabling a run.
                recovered = next(item for item in page.request.get(url+'/api/sources').json()
                                 if item['name']=='恢复质量数据')
                recovered_id=recovered['id']
                created=page.request.post(url+'/api/evaluation/datasets',data={
                    'source_id':recovered_id,'name':'恢复数据测试'
                })
                assert created.ok,created.text()
                created_dataset_id=created.json()['dataset']['id']
                assert page.request.put(url+'/api/sources/'+recovered_id,data={'archived':True}).ok
                page.reload()
                page.locator('#eval-new').click()
                page.locator('#eval-source-switch').click()
                page.locator('#eval-source-menu button').filter(has_text='恢复质量数据（已归档）').click()
                expect(page.locator('#eval-dataset-meta')).to_contain_text('数据源已归档')
                expect(page.locator('#eval-start')).to_be_enabled()
                page.locator('#eval-start').click()
                create_toast = page.locator('#eval-create-selection-toast')
                expect(create_toast).to_contain_text('当前测试集不可用')
                expect(create_toast).to_be_hidden()
                expect(page.locator('#eval-manage-questions')).to_be_enabled()
                page.locator('#eval-manage-questions').click()
                expect(page.locator('#eval-manage-dialog')).to_be_visible()
                expect(page.locator('#eval-case-add')).to_be_enabled()
                page.locator('#eval-case-add').click()
                manage_toast = page.locator('#eval-manage-selection-toast')
                expect(manage_toast).to_contain_text('当前数据源版本不可用')
                expect(manage_toast).to_be_hidden()
                page.locator('#eval-manage-close').click()
                # Test-set maintenance belongs to the library, not the run-configuration card.
                expect(page.locator('#eval-create-dialog #eval-library-create')).to_have_count(0)
                expect(page.locator('#eval-create-dialog #eval-dataset-create, #eval-create-dialog #eval-dataset-rename, #eval-create-dialog #eval-dataset-duplicate, #eval-create-dialog #eval-dataset-delete')).to_have_count(0)
                page.locator('#eval-create-close').click()
                page.locator('#eval-view-datasets').click()
                expect(page.locator('#eval-datasets-library')).to_be_visible()
                page.locator('#eval-library-create').click()
                available_source_ids = page.locator('#eval-dataset-source-select option').evaluate_all("(options) => options.map(option => option.value)")
                assert recovered_id not in available_source_ids, available_source_ids
                page.locator('#eval-dataset-dialog [data-close="eval-dataset-dialog"]').first.click()
                assert page.request.put(url+'/api/sources/'+recovered_id,data={'archived':False}).ok
                page.reload()
                page.locator('#eval-new').click()
                page.locator('#eval-source-switch').click()
                page.locator('#eval-source-menu button').filter(has_text='恢复质量数据').click()
                expect(page.locator('#eval-source-switch')).to_have_text('恢复质量数据')
                expect(page.locator('#eval-dataset-select')).to_have_value(created_dataset_id)
                expect(page.locator('#eval-dataset-meta')).to_be_hidden()
                expect(page.locator('#eval-dataset-empty')).to_have_text('暂无测试题目。')
                expect(page.locator('#eval-case-add')).to_be_enabled()
                # E9.3: real Chromium keyboard, viewport and destructive-action checks.
                page.goto(url+'/sources')
                page.locator('.source-item[title="恢复质量数据"]').click()
                expect(page.locator('#detail-title')).to_have_text('恢复质量数据')
                expect(page.locator('#profile-fields tbody tr').filter(has_text='segment').locator('.profile-status')).to_have_text('已确认')

                def capture_dialog(marker):
                    if os.getenv('CI'):
                        encoded=base64.b64encode(page.screenshot(type='jpeg',quality=65)).decode()
                        for offset in range(0,len(encoded),6000):
                            print(marker+':'+encoded[offset:offset+6000])

                def check_dialog(selector, buttons):
                    dialog=page.locator(selector)
                    expect(dialog).to_be_visible()
                    assert dialog.evaluate('(d)=>d.scrollWidth<=d.clientWidth+1'), selector
                    assert dialog.evaluate('(d)=>{const r=d.getBoundingClientRect();return r.left>=-1&&r.top>=-1&&r.right<=innerWidth+1&&r.bottom<=innerHeight+1}'), selector
                    for button in buttons:
                        locator=page.locator(button)
                        expect(locator).to_be_enabled()
                        locator.scroll_into_view_if_needed()
                        expect(locator).to_be_in_viewport()
                    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth+1')

                for width,height in [(1440,900),(390,844),(320,568)]:
                    page.set_viewport_size({'width':width,'height':height})
                    open_source_menu()
                    page.locator('#source-delete').click()
                    assert page.locator('#source-actions-menu').get_attribute('open') is None
                    check_dialog('#source-delete-dialog',['#source-delete-confirm','#source-delete-cancel'])
                    expect(page.locator('#source-delete-cancel')).to_be_focused()
                    page.locator('#source-delete-dialog').evaluate('(d)=>d.scrollTop=0')
                    capture_dialog('E9_DELETE_'+str(width))
                    page.keyboard.press('Tab')
                    expect(page.locator('#source-delete-confirm')).to_be_focused()
                    page.keyboard.press('Escape')
                    expect(page.locator('#source-delete-dialog')).to_be_hidden()
                    expect(page.locator('#source-actions-menu > summary')).to_be_focused()
                    assert page.request.get(url+'/api/sources/'+recovered_id).ok

                    open_source_menu()

                    page.locator('#source-export').click()
                    assert page.locator('#source-actions-menu').get_attribute('open') is None
                    check_dialog('#source-export-dialog',['#source-export-db','#source-export-zip','#source-export-cancel'])
                    expect(page.locator('#source-export-db')).to_be_focused()
                    page.locator('#source-export-dialog').evaluate('(d)=>d.scrollTop=0')
                    capture_dialog('E9_EXPORT_'+str(width))
                    page.keyboard.press('Tab')
                    expect(page.locator('#source-export-zip')).to_be_focused()
                    page.keyboard.press('Escape')
                    expect(page.locator('#source-export-dialog')).to_be_hidden()
                    expect(page.locator('#source-actions-menu > summary')).to_be_focused()

                # A pending semantic edit must never silently enter a complete backup.
                page.set_viewport_size({'width':1440,'height':900})
                segment=page.locator('#profile-fields tbody tr').filter(has_text='segment')
                page.locator('#sources-tab-semantics').click()
                segment.locator('.field-open').click()
                page.locator('#field-inspector .profile-unit').fill('test-unit')
                page.locator('#field-inspector-close').click()
                expect(page.locator('#profile-save')).to_be_enabled()
                page.locator('#open-import-dialog').click()
                page.locator('#source-file').set_input_files({
                    'name':'focus-check.csv','mimeType':'text/csv','buffer':b'item,amount\nTea,4'
                })
                page.locator('#source-upload-button').click()
                expect(page.locator('#source-import-draft-cancel')).to_be_focused()
                page.keyboard.press('Enter')
                expect(page.locator('#source-import-draft-confirm')).to_be_hidden()
                expect(page.locator('#source-import-dialog')).to_be_visible()
                page.keyboard.press('Escape')
                expect(page.locator('#source-import-dialog')).to_be_hidden()
                expect(page.locator('#profile-pending')).to_contain_text('1 项待保存')
                open_source_menu()
                page.locator('#source-export').click()
                assert page.locator('#source-actions-menu').get_attribute('open') is None
                expect(page.locator('#source-export-dialog')).to_be_visible()
                export_error = page.locator('#source-export-error')

                def read_export_toast_diag(timings=None, *, timeout_ms=500):
                    diag = export_error.evaluate("""el => {
                        const card = el.closest('dialog');
                        const r = el.getBoundingClientRect();
                        const cr = card ? card.getBoundingClientRect() : null;
                        const cs = getComputedStyle(el);
                        const animInfo = (target) => target ? target.getAnimations().map(a => ({
                            name: a.animationName || a.id || 'anon',
                            playState: a.playState,
                            currentTime: a.currentTime === null ? null : Math.round(a.currentTime * 10) / 10,
                            duration: a.effect?.getComputedTiming?.().duration ?? null,
                        })) : [];
                        return {
                            dlToast: el.classList.contains('dl-toast'),
                            dlCardToast: el.classList.contains('dl-card-toast'),
                            isError: el.classList.contains('is-error'),
                            popoverOpen: el.matches(':popover-open'),
                            connected: el.isConnected,
                            hidden: el.hidden,
                            display: cs.display,
                            visibility: cs.visibility,
                            dialogOpen: card ? card.open : null,
                            toastRect: { left: r.left, top: r.top, right: r.right, bottom: r.bottom, width: r.width, height: r.height },
                            dialogRect: cr ? { left: cr.left, top: cr.top, right: cr.right, bottom: cr.bottom, width: cr.width, height: cr.height } : null,
                            centerDelta: cr ? Math.abs(r.left + r.width / 2 - cr.left - cr.width / 2) : null,
                            toastWidth: r.width,
                            dialogWidth: cr ? cr.width : null,
                            halfWidthLimit: cr ? cr.width / 2 + 1 : null,
                            verticalGap: cr ? r.top - cr.bottom : null,
                            cssVars: {
                                top: el.style.getPropertyValue('--feedback-top'),
                                center: el.style.getPropertyValue('--feedback-center'),
                                width: el.style.getPropertyValue('--feedback-width'),
                                height: el.style.getPropertyValue('--feedback-height'),
                            },
                            toastAnimations: animInfo(el),
                            dialogAnimations: animInfo(card),
                        };
                    }""", timeout=timeout_ms)
                    if timings is not None:
                        diag['timingsMs'] = timings
                    return diag

                # Conservative 1400ms total wait budget shared across click, text, visibility, and settle.
                # Playwright timeouts bound wait operations, not arbitrary browser main-thread stalls.
                total_budget_ms = 1400
                t_export_start = time.perf_counter()
                deadline = t_export_start + total_budget_ms / 1000

                def remaining_budget_ms(stage):
                    rem = int((deadline - time.perf_counter()) * 1000)
                    if rem <= 0:
                        raise TimeoutError(f'Export error toast wait budget ({total_budget_ms}ms) exhausted before {stage}')
                    return rem

                settle_stage = 'click'
                t_after_click = None
                t_export_visible = None
                settle_budget_ms = None
                try:
                    page.locator('#source-export-zip').click(timeout=remaining_budget_ms('click'))
                    t_after_click = time.perf_counter()
                    settle_stage = 'text'
                    expect(export_error).to_contain_text('请先保存字段语义修改', timeout=remaining_budget_ms('text'))
                    settle_stage = 'visible'
                    expect(export_error).to_be_visible(timeout=remaining_budget_ms('visible'))
                    t_export_visible = time.perf_counter()
                    settle_stage = 'settle_init'
                    page.evaluate("() => { window.__dlExportToastSettleFrames = 0; }")
                    settle_stage = 'settle'
                    settle_budget_ms = remaining_budget_ms('settle')
                    page.wait_for_function("""() => {
                        const el = document.querySelector('#source-export-error');
                        const card = el?.closest('dialog');
                        if (!el || !card || el.hidden || !el.isConnected) return false;
                        const running = [...el.getAnimations(), ...card.getAnimations()].some(a => a.playState === 'running');
                        if (running) {
                            window.__dlExportToastSettleFrames = 0;
                            return false;
                        }
                        window.__dlExportToastSettleFrames = (window.__dlExportToastSettleFrames || 0) + 1;
                        return window.__dlExportToastSettleFrames >= 2;
                    }""", timeout=settle_budget_ms)
                except Exception as exc:
                    t_fail = time.perf_counter()
                    timings = {
                        'failedStage': settle_stage,
                        'clickDur': round((t_after_click - t_export_start) * 1000, 2) if t_after_click is not None else None,
                        'startToVisible': round((t_export_visible - t_export_start) * 1000, 2) if t_export_visible is not None else None,
                        'settleWait': round((t_fail - t_export_visible) * 1000, 2) if t_export_visible is not None else None,
                        'totalElapsed': round((t_fail - t_export_start) * 1000, 2),
                        'totalBudgetMs': total_budget_ms,
                        'settleBudgetMs': settle_budget_ms,
                    }
                    try:
                        diag = read_export_toast_diag(timings, timeout_ms=500)
                    except Exception as diag_exc:
                        diag = {'diagError': f'{type(diag_exc).__name__}: {diag_exc}', 'timingsMs': timings}
                    cleanup_error = None
                    try:
                        page.evaluate("() => { delete window.__dlExportToastSettleFrames; }")
                    except Exception as cleanup_exc:
                        cleanup_error = f'{type(cleanup_exc).__name__}: {cleanup_exc}'
                    msg = f'Export error toast failed at stage={settle_stage} (budget={total_budget_ms}ms): {diag}'
                    if cleanup_error:
                        msg += f' (cleanupError={cleanup_error})'
                    raise AssertionError(msg) from exc
                else:
                    page.evaluate("() => { delete window.__dlExportToastSettleFrames; }")
                t_export_settled = time.perf_counter()
                export_toast = read_export_toast_diag({
                    'clickDur': round((t_after_click - t_export_start) * 1000, 2),
                    'startToVisible': round((t_export_visible - t_export_start) * 1000, 2),
                    'settleWait': round((t_export_settled - t_export_visible) * 1000, 2),
                    'totalElapsed': round((t_export_settled - t_export_start) * 1000, 2),
                    'totalBudgetMs': total_budget_ms,
                    'settleBudgetMs': settle_budget_ms,
                })
                assert export_toast['dlToast'] and export_toast['isError'] and export_toast['popoverOpen'], export_toast
                assert export_toast['centerDelta'] < 2, export_toast
                assert export_toast['toastWidth'] <= export_toast['dialogWidth'] / 2 + 1, export_toast
                assert 7 <= export_toast['verticalGap'] <= 9, export_toast
                expect(page.locator('#source-export-dialog')).to_be_visible()
                page.keyboard.press('Escape')
                expect(page.locator('#source-export-dialog')).to_be_hidden()
                expect(page.locator('#source-actions-menu > summary')).to_be_focused()
                assert page.locator('#source-actions-menu').get_attribute('open') is None
                expect(export_error).to_be_hidden()

                # Controlled deterministic regression: trigger #source-export-zip programmatically while
                # real dl-dialog-enter (210ms) is running (not masquerading as a manual pointer click),
                # and sample each rendered frame in a post-rAF MessageChannel task so feedback.js's own
                # same-frame rAF(place) callback has already executed before geometry is measured.
                open_source_menu()
                anim_report = page.evaluate("""async () => {
                    const exportBtn = document.getElementById('source-export');
                    const zipBtn = document.getElementById('source-export-zip');
                    const dlg = document.getElementById('source-export-dialog');
                    const el = document.getElementById('source-export-error');
                    exportBtn.click();
                    const initialAnims = dlg.getAnimations().map(a => ({
                        name: a.animationName || a.id || 'anon',
                        playState: a.playState,
                        currentTime: a.currentTime,
                        duration: a.effect?.getComputedTiming?.().duration ?? null,
                    }));
                    zipBtn.click();
                    const frames = [];
                    const t0 = performance.now();
                    const ch = new MessageChannel();
                    const timedOut = await new Promise((resolve) => {
                        let steady = 0;
                        let done = false;
                        let rafId = 0;
                        const finish = (isTimeout = false) => {
                            if (done) return;
                            done = true;
                            clearTimeout(guard);
                            if (rafId) {
                                cancelAnimationFrame(rafId);
                                rafId = 0;
                            }
                            ch.port1.onmessage = null;
                            ch.port1.close();
                            ch.port2.close();
                            resolve(isTimeout);
                        };
                        const guard = setTimeout(() => finish(true), 1200);
                        const onFrame = () => {
                            rafId = 0;
                            if (done) return;
                            const rafTs = performance.now();
                            const rafAnim = dlg.getAnimations().find(a => a.animationName === 'dl-dialog-enter') || null;
                            const rafCt = rafAnim ? rafAnim.currentTime : null;
                            ch.port1.onmessage = () => {
                                if (done) return;
                                const sampleTs = performance.now();
                                const anim = dlg.getAnimations().find(a => a.animationName === 'dl-dialog-enter') || null;
                                const ct = anim ? anim.currentTime : null;
                                const r = el.getBoundingClientRect();
                                const cr = dlg.getBoundingClientRect();
                                frames.push({
                                    frameIndex: frames.length,
                                    phase: 'post_raf_task',
                                    dtMs: Math.round((sampleTs - t0) * 10) / 10,
                                    rafToSampleMs: Math.round((sampleTs - rafTs) * 100) / 100,
                                    sameFrameAnim: rafCt === ct,
                                    animState: anim ? anim.playState : 'finished',
                                    ct: ct === null ? null : Math.round(ct * 10) / 10,
                                    dlToast: el.classList.contains('dl-toast'),
                                    isError: el.classList.contains('is-error'),
                                    popoverOpen: el.matches(':popover-open'),
                                    connected: el.isConnected,
                                    hidden: el.hidden,
                                    centerDelta: Math.round(Math.abs(r.left + r.width / 2 - cr.left - cr.width / 2) * 1000) / 1000,
                                    toastWidth: Math.round(r.width * 1000) / 1000,
                                    dialogWidth: Math.round(cr.width * 1000) / 1000,
                                    verticalGap: Math.round((r.top - cr.bottom) * 1000) / 1000,
                                    cssTop: el.style.getPropertyValue('--feedback-top'),
                                    dialogBottom: Math.round(cr.bottom * 1000) / 1000,
                                    toastTop: Math.round(r.top * 1000) / 1000,
                                });
                                if (!anim || anim.playState !== 'running') steady += 1;
                                if (steady >= 3) finish(false);
                                else if (sampleTs - t0 >= 1200) finish(true);
                                else rafId = requestAnimationFrame(onFrame);
                            };
                            ch.port2.postMessage(null);
                        };
                        rafId = requestAnimationFrame(onFrame);
                    });
                    return { initialAnims, timedOut, frames };
                }""")
                assert not anim_report['timedOut'], f'Animation-window regression timed out: {anim_report}'
                anim_frames = [
                    f for f in anim_report['frames']
                    if f['animState'] == 'running' and f['ct'] is not None and f['sameFrameAnim']
                ]
                steady_frames = [
                    f for f in anim_report['frames']
                    if f['animState'] == 'finished' and f['sameFrameAnim']
                ]
                assert len(anim_frames) >= 4, f'Insufficient running animation frames sampled: {anim_report}'
                anim_span_ms = anim_frames[-1]['ct'] - anim_frames[0]['ct']
                assert anim_span_ms >= 60, f'Animation time coverage too narrow ({anim_span_ms}ms): {anim_report}'
                assert len(steady_frames) >= 2, f'Insufficient post-animation steady frames sampled: {anim_report}'
                bad_frames = [
                    f for f in (anim_frames + steady_frames)
                    if not (
                        f['dlToast'] and f['isError'] and f['popoverOpen']
                        and f['connected'] and not f['hidden']
                        and f['centerDelta'] < 2
                        and f['toastWidth'] <= f['dialogWidth'] / 2 + 1
                        and 7 <= f['verticalGap'] <= 9
                    )
                ]
                assert not bad_frames, (
                    f'Export toast violated geometry contract during dl-dialog-enter '
                    f'(anim_frames={len(anim_frames)}, span={anim_frames[0]["ct"]}..{anim_frames[-1]["ct"]}ms, '
                    f'steady_frames={len(steady_frames)}, bad_count={len(bad_frames)}): {bad_frames[:5]}'
                )
                assert all(abs(f['verticalGap'] - 8) <= 0.5 for f in steady_frames), steady_frames
                print(
                    f'Export toast animation-window regression passed: '
                    f'anim_frames={len(anim_frames)} ({anim_frames[0]["ct"]}..{anim_frames[-1]["ct"]}ms), '
                    f'gap=[{min(f["verticalGap"] for f in anim_frames)}, {max(f["verticalGap"] for f in anim_frames)}], '
                    f'steady_frames={len(steady_frames)} (gap={steady_frames[-1]["verticalGap"]})'
                )
                page.keyboard.press('Escape')
                expect(page.locator('#source-export-dialog')).to_be_hidden()
                expect(page.locator('#source-actions-menu > summary')).to_be_focused()
                assert page.locator('#source-actions-menu').get_attribute('open') is None
                page.locator('#profile-save').click()
                expect(page.locator('#profile-save-feedback')).to_contain_text('字段语义已保存')
                expect(page.locator('#profile-save')).to_be_enabled()
                page.locator('#profile-save').click()
                expect(page.locator('#profile-save-feedback')).to_have_text('没有待保存的字段设置')

                # Invalid backup recovery keeps the current data and selection intact.
                count=len(page.request.get(url+'/api/sources').json())
                page.locator('#open-import-dialog').click()
                page.locator('#source-file').set_input_files({'name':'invalid.zip','mimeType':'application/zip','buffer':b'not a backup'})
                expect(page.locator('#source-upload-button')).to_have_text('恢复备份')
                expect(page.locator('#source-name')).to_have_attribute('placeholder','默认使用备份中的名称')
                page.locator('#source-upload-button').click()
                assert_import_toast('恢复失败')
                page.locator('#source-import-cancel').click()
                expect(page.locator('#detail-title')).to_have_text('恢复质量数据')
                assert len(page.request.get(url+'/api/sources').json())==count
                page.set_viewport_size({'width':390,'height':844})
                page.wait_for_timeout(220)
                page.locator('#open-import-dialog').click()
                page.locator('#source-file').set_input_files(str(backup_path))
                expect(page.locator('#source-upload-button')).to_have_text('恢复备份')
                expect(page.locator('#source-import-error')).to_be_hidden()
                expect(page.locator('#source-upload-button')).to_be_in_viewport()
                capture_dialog('E9_RESTORE_390')
                page.locator('#source-import-cancel').click()
                assert page.evaluate('document.documentElement.scrollWidth <= innerWidth+1')
                assert not errors,errors
                page.remove_listener('dialog',dismiss_native_dialog)
                print('Data source browser smoke: CSV/XLSX import, multi-sheet preview, field quality, semantic drafts and source binding passed')
        finally:
            server.should_exit=True
            thread.join(timeout=10)

if __name__=='__main__':run()
