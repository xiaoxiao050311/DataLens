"""Isolated real-browser regression for the SPA infrastructure, not business pages."""
import os
import shutil
import tempfile
import threading
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from playwright.sync_api import sync_playwright

CORE = Path(__file__).resolve().parents[1] / 'src/datalens/static/js/core'
PAGES = {'workspace': 'index', 'sources': 'sources', 'evaluation': 'evaluation', 'settings': 'settings'}


def markup(page, script=''):
    return f'''<!doctype html><html><head><title>{page}</title>
<link id="page-style" rel="stylesheet" href="/static/styles/{page}.css"></head>
<body class="page-{page}"><div id="app-shell"><aside id="sidebar">
<a href="/">Workspace</a><a href="/sources">Sources</a>
<a href="/evaluation">Evaluation</a><a href="/settings">Settings</a>
<input id="persistent-search"></aside><main><h1>{page}</h1></main></div>
<dialog id="dialog-{page}">Dialog</dialog>{script}</body></html>'''


BOOT = '''<script type="module">
import { createSpaRouter } from '/static/js/core/spa-router.js';
import { createSpaOutlet, loadRouteView } from '/static/js/core/spa-outlet.js';
window.originalSidebar = document.getElementById('sidebar');
window.originalDocument = document;
window.allowLeave = true;
window.failPage = '';
window.failActivation = '';
window.errors = [];
window.outlet = createSpaOutlet({sidebar: originalSidebar,
 initialStyle: document.getElementById('page-style'), initialDialogs: [...document.querySelectorAll('body > dialog')],
 load: async (doc, page, options) => {
   if (page === failPage) throw new Error('mock unavailable');
   return loadRouteView(doc, page, options);
 },
 prepareController: async route => ({activate() {if(route.page===failActivation) throw new Error('mock activation failure');}}),
 onRouteChange: route => { originalSidebar.dataset.route = route.page; }
});
window.router = createSpaRouter({prepare: outlet.prepare, canLeave: () => allowLeave,
 onError: e => errors.push(e.message)});
</script>'''


class QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, *_):
        pass


def run():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        core = root / 'static/js/core'
        core.mkdir(parents=True)
        styles = root / 'static/styles'
        styles.mkdir(parents=True)
        for name in ('spa-route.js', 'spa-router.js', 'spa-outlet.js'):
            shutil.copyfile(CORE / name, core / name)
        for page, filename in PAGES.items():
            (styles / f'{page}.css').write_text(f'main {{ --active-page: {page}; }}', encoding='utf-8')
            (root / 'static' / f'{filename}.html').write_text(markup(page, '<script>window.templateScriptRan=true</script>'), encoding='utf-8')
        (root / 'index.html').write_text(markup('workspace', BOOT), encoding='utf-8')
        server = ThreadingHTTPServer(('127.0.0.1', 0), partial(QuietHandler, directory=directory))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with sync_playwright() as p:
                executable = os.environ.get('DATALENS_CHROMIUM_EXECUTABLE') or os.environ.get('DATALENS_CHROMIUM')
                browser = p.chromium.launch(**({'executable_path': executable} if executable else {}))
                page = browser.new_page()
                documents, uncaught = [], []
                page.on('request', lambda req: documents.append(req.url) if req.resource_type == 'document' else None)
                page.on('pageerror', lambda error: uncaught.append(str(error)))
                page.goto(f'http://127.0.0.1:{server.server_port}/')
                page.wait_for_function('window.router !== undefined')
                page.locator('#persistent-search').fill('keep')

                def verify(expected):
                    page.wait_for_function('(name) => !router.busy && router.current.page===name', arg=expected)
                    assert page.locator('main h1').inner_text() == expected
                    assert page.title() == expected
                    assert page.locator('main').evaluate("el=>getComputedStyle(el).getPropertyValue('--active-page').trim()") == expected
                    assert page.evaluate('document===originalDocument && document.getElementById("sidebar")===originalSidebar')
                    assert page.locator('#persistent-search').input_value() == 'keep'
                    assert page.locator('body > dialog').count() == 1
                    assert page.locator(f'#dialog-{expected}').count() == 1
                    assert page.evaluate('!window.templateScriptRan')
                    assert len(documents) == 1, documents

                for target in ('sources', 'evaluation', 'settings', 'workspace'):
                    href = '/' if target == 'workspace' else '/' + target
                    page.locator(f'#sidebar a[href="{href}"]').click()
                    verify(target)
                page.go_back()
                verify('settings')
                page.go_forward()
                verify('workspace')
                page.evaluate("window.failPage='sources'")
                page.locator('#sidebar a[href="/sources"]').click()
                page.wait_for_function('errors.includes("mock unavailable")')
                verify('workspace')
                page.evaluate("window.failActivation='evaluation'")
                page.locator('#sidebar a[href="/evaluation"]').click()
                page.wait_for_function('errors.includes("mock activation failure")')
                verify('workspace')
                page.evaluate('window.allowLeave=false')
                page.go_back()
                verify('workspace')
                assert page.url.endswith('/'), page.url
                assert not uncaught, uncaught
                browser.close()
            print('SPA infrastructure browser smoke passed: four views, same document/sidebar, history, failure rollback, denied back')
        finally:
            server.shutdown()
            server.server_close()
            thread.join(5)


if __name__ == '__main__':
    run()
