"""Direct settings entry, unified SPA bootstrap and cross-workspace navigation."""
from html.parser import HTMLParser
from urllib.parse import urlsplit

from fastapi.testclient import TestClient

from sql_agent.web import create_app


class ScriptReferences(HTMLParser):
    def __init__(self):
        super().__init__()
        self.sources = []

    def handle_starttag(self, tag, attrs):
        if tag == "script":
            src = dict(attrs).get("src")
            if src:
                self.sources.append(src)


def test_settings_page_is_standalone_and_contains_existing_model_controls(tmp_path):
    with TestClient(create_app(tmp_path/'history.db'),
                    base_url='http://localhost') as client:
        response = client.get('/settings')
        assert response.status_code == 200
        html = response.text
        assert '<title>设置 · DataLens</title>' in html
        assert '查询结果可能发送至所选模型服务' in html
        logo = client.get('/static/icons/datalens-logo.svg?v=1')
        assert logo.status_code == 200
        assert 'image/svg+xml' in logo.headers['content-type']
        assert 'datalens-ring-mask' in logo.text
        assert 'datalens-star-grad' in logo.text
        assert 'id="model-settings-form"' in html
        assert 'id="provider-list"' in html
        assert 'id="add-provider" class="btn-primary"' in html
        assert 'class="settings-model-actions"' in html
        assert 'class="form-hint settings-privacy-note"' in html
        assert 'id="test-model-settings"' not in html
        assert 'id="test-discovered"' in html
        assert 'id="clear-discovered"' in html
        assert 'id="discovery-selected-only"' in html
        assert 'id="discovery-only-available"' in html
        assert 'id="cancel-discovery"' not in html
        assert 'class="discovery-list-head"' not in html
        assert 'id="discovery-change-count"' in html
        assert 'id="discovery-test-notice"' in html
        assert '全选可见' not in html
        assert 'id="discover-models"' in html
        for retired in ('default-provider-select', 'default-model-select',
                        'activate-default-model', 'settings-runtime-status',
                        'defaults-runtime-panel', 'settings-tab-defaults',
                        'provider-active-badge'):
            assert f'id="{retired}"' not in html
        assert 'id="settings-nav-status"' not in html
        assert 'model-settings-dialog' not in html
        assert '<dialog id="provider-create-dialog"' in html
        assert '<dialog id="discovery-panel"' in html
        assert 'id="discovery-provider-label"' not in html
        assert '点击模型选中或取消。' not in html
        assert '<dialog id="batch-model-editor"' in html
        assert 'id="batch-model-input"' in html
        parser = ScriptReferences()
        parser.feed(html)
        for path in ('/static/js/core/spa-app.js',):
            references = [src for src in parser.sources if urlsplit(src).path == path]
            assert len(references) == 1
            assert urlsplit(references[0]).query.startswith('v=')
            asset = client.get(references[0])
            assert asset.status_code == 200
            assert 'javascript' in asset.headers['content-type']
            assert asset.content.strip()
            assert 'prepareSecondaryController' in asset.text
        # The settings controller is loaded through the common SPA adapter, not a second bootstrap.
        assert not any(urlsplit(src).path.startswith('/static/js/pages/') for src in parser.sources)
        adapter = client.get('/static/js/core/spa-secondary.js')
        assert adapter.status_code == 200
        assert 'mountSettingsPage' in adapter.text
        assert '../pages/settings-page.js' in adapter.text
        controller = client.get('/static/js/pages/settings-page.js')
        assert controller.status_code == 200
        assert 'export function mountSettingsPage' in controller.text
        assert '/api/model-catalog/test' in controller.text
        assert '/api/model-catalog/active' not in controller.text
        assert 'renderDefaultModelControls' not in controller.text


class NavStructureParser(HTMLParser):
    def __init__(self, expected_aside_class="app-rail"):
        super().__init__()
        self.expected_aside_class = expected_aside_class
        self.rail_depth = 0
        self.current_link = None
        self.links = []

    def handle_starttag(self, tag, attrs):
        attr_map = dict(attrs)
        classes = (attr_map.get("class") or "").split()
        if tag == "aside":
            if self.rail_depth > 0:
                self.rail_depth += 1
            elif self.expected_aside_class in classes:
                self.rail_depth = 1
            return
        if self.rail_depth > 0:
            if tag == "a":
                self.current_link = {
                    "href": attr_map.get("href"),
                    "title": attr_map.get("title"),
                    "aria-label": attr_map.get("aria-label"),
                    "aria-current": attr_map.get("aria-current"),
                    "has_status_dot": False,
                }
            elif tag == "span" and self.current_link is not None and attr_map.get("id") == "settings-nav-status":
                self.current_link["has_status_dot"] = True

    def handle_endtag(self, tag):
        if self.rail_depth > 0:
            if tag == "a" and self.current_link is not None:
                self.links.append(self.current_link)
                self.current_link = None
            # Track aside boundaries only: HTML void elements (img, input, etc.)
            # never emit end tags and must not keep the navigation scope open.
            if tag == "aside":
                self.rail_depth -= 1


def test_nav_parser_excludes_links_outside_sidebar_with_void_elements():
    nav = NavStructureParser("app-sidebar")
    nav.feed(
        '<aside class="app-sidebar"><img src="logo.png"><input>'
        '<a href="/settings"><span id="settings-nav-status"></span></a>'
        '</aside><main><a href="/settings">Manage models</a></main>'
    )
    assert [link["href"] for link in nav.links] == ["/settings"]
    assert nav.links[0]["has_status_dot"] is True
    assert nav.rail_depth == 0


def test_all_workspaces_link_to_the_standalone_settings_page(tmp_path):
    expected_pages = {
        '/': ('<title>AI 数据分析 · DataLens</title>', '#analysis', 'app-sidebar'),
        '/sources': ('<title>数据源管理 · DataLens</title>', '/sources', 'app-sidebar'),
        '/evaluation': ('<title>模型评估 · DataLens</title>', '/evaluation', 'app-sidebar'),
        '/settings': ('<title>设置 · DataLens</title>', '/settings', 'app-sidebar'),
    }
    with TestClient(create_app(tmp_path/'history.db'),
                    base_url='http://localhost') as client:
        for path, (title_tag, current_href, aside_class) in expected_pages.items():
            response = client.get(path)
            assert response.status_code == 200
            html = response.text
            assert title_tag in html
            assert 'type="image/svg+xml" href="/static/icons/datalens-logo.svg?v=1"' in html
            assert '/static/icons/datalens-logo.png' not in html
            assert 'fill="white"' not in html
            scripts = ScriptReferences()
            scripts.feed(html)
            entries = [src for src in scripts.sources if urlsplit(src).path == '/static/js/core/spa-app.js']
            assert len(entries) == 1, (path, scripts.sources)
            assert urlsplit(entries[0]).query.startswith('v=')
            assert not any(urlsplit(src).path.startswith('/static/js/pages/') for src in scripts.sources)
            nav = NavStructureParser(aside_class)
            nav.feed(html)
            settings_links = [link for link in nav.links if link['href'] == '/settings']
            assert len(settings_links) == 1, (path, nav.links)
            settings_link = settings_links[0]
            assert settings_link['title'] == '设置'
            assert settings_link['aria-label'] == '设置'
            assert settings_link['has_status_dot'] is False
            current_links = [link for link in nav.links if link['aria-current'] == 'page']
            assert [link['href'] for link in current_links] == [current_href], (path, nav.links)
