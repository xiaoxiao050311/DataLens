"""Browser coverage of the shared native scrollbar styles, without opening user data."""
import os
import shutil
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

from playwright.sync_api import sync_playwright

STATIC = Path(__file__).resolve().parents[1] / "src/datalens/static"
FIXTURE = """<!doctype html><html><head>
<meta name="viewport" content="width=device-width,initial-scale=1">
<link rel="stylesheet" href="/layers.css">
<link rel="stylesheet" href="/tokens.css">
<link rel="stylesheet" href="/base.css">
<style>
#app-shell { display: flex; gap: 20px; padding: 24px; align-items: start; }
.fixture { width: 120px; height: 120px; overflow: auto; border: 1px solid grey; }
.tall { height: 480px; }
.wide { width: 480px; height: 32px; }
</style></head><body><div id="app-shell">
<div id="sidebar" class="fixture sidebar-groups" tabindex="0"><div class="tall">Sidebar</div></div>
<div id="menu" class="fixture dl-select-menu"><div class="tall">Menu</div></div>
<div id="report" class="fixture eval-attack-navigation"><div class="tall">Report</div></div>
<div id="table" class="fixture data-table-wrap" tabindex="0"><div class="wide">Wide table</div></div>
</div><script src="/navigation-init.js"></script></body></html>"""


class FixtureHandler(SimpleHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        if self.path == "/":
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(FIXTURE.encode("utf-8"))
            return
        if self.path in ("/layers.css", "/tokens.css", "/base.css"):
            self.path = "/styles" + self.path
        elif self.path == "/navigation-init.js":
            self.path = "/js/core/navigation-init.js"
        super().do_GET()


def color(locator):
    return locator.evaluate("el => getComputedStyle(el, '::-webkit-scrollbar-thumb').backgroundColor")


def run():
    server = ThreadingHTTPServer(("127.0.0.1", 0), partial(FixtureHandler, directory=STATIC))
    Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_port}/"
    try:
        with sync_playwright() as playwright:
            executable = os.getenv("DATALENS_CHROMIUM_EXECUTABLE") or shutil.which("google-chrome")
            browser = playwright.chromium.launch(ignore_default_args=["--hide-scrollbars"], **({"executable_path": executable} if executable else {}))
            page = browser.new_page(viewport={"width": 850, "height": 520})
            page.set_default_timeout(5000)
            page.goto(url)
            sidebar, menu, report, table = [page.locator("#" + name) for name in ("sidebar", "menu", "report", "table")]
            transparent = "rgba(0, 0, 0, 0)"
            assert color(report) != transparent, "long report scrollbar should remain visible"
            assert color(table) != transparent, "wide table scrollbar should remain visible"
            assert color(sidebar) == color(menu) == transparent
            assert report.evaluate("el => getComputedStyle(el, '::-webkit-scrollbar-button').display") == "none"
            width = sidebar.evaluate("el => el.clientWidth")
            sidebar.hover()
            assert color(sidebar) != transparent
            assert width == sidebar.evaluate("el => el.clientWidth")
            page.mouse.wheel(0, 65)
            page.wait_for_function("document.querySelector('#sidebar').scrollTop > 0")
            page.mouse.move(810, 480)
            page.wait_for_function("""getComputedStyle(document.querySelector('#sidebar'), '::-webkit-scrollbar-thumb')
                .backgroundColor === 'rgba(0, 0, 0, 0)'""")
            assert width == sidebar.evaluate("el => el.clientWidth")
            page.keyboard.press("Tab")
            assert sidebar.evaluate("el => el.matches(':focus-visible')")
            assert color(sidebar) != transparent
            page.keyboard.press("ArrowDown")
            page.wait_for_function("document.querySelector('#sidebar').scrollTop > 65")
            table.focus()
            assert not menu.evaluate("el => el.matches(':focus-within')")
            box = table.bounding_box()
            assert box is not None
            x, y = box["x"] + 10, box["y"] + box["height"] - 6
            page.mouse.move(x, y)
            page.mouse.down()
            page.mouse.move(x + 50, y, steps=5)
            page.mouse.up()
            assert table.evaluate("el => el.scrollLeft") > 80
            page.mouse.move(810, 480)
            menu.evaluate("el => {el.scrollTop = 60;}")
            page.wait_for_function("""getComputedStyle(document.querySelector('#menu'), '::-webkit-scrollbar-thumb')
                .backgroundColor !== 'rgba(0, 0, 0, 0)'""")
            page.wait_for_function("""getComputedStyle(document.querySelector('#menu'), '::-webkit-scrollbar-thumb')
                .backgroundColor === 'rgba(0, 0, 0, 0)'""")
            page.emulate_media(reduced_motion="reduce")
            assert color(sidebar) != transparent
            page.emulate_media(forced_colors="active")
            assert sidebar.evaluate("el => getComputedStyle(el).scrollbarColor") == "auto"
            touch = browser.new_page(viewport={"width": 480, "height": 600}, has_touch=True, is_mobile=True)
            touch.goto(url)
            assert touch.locator("#sidebar").evaluate("el => getComputedStyle(el).scrollbarWidth") == "auto"
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
    print("Scrollbar smoke passed: persistent and reveal-on-use styles, keyboard and wheel, horizontal scrolling, reduced motion, forced colors and touch fallback.")


if __name__ == "__main__":
    run()
