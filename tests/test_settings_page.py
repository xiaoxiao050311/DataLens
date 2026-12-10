"""Standalone system settings page and cross-workspace navigation."""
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
        assert '<title>系统设置 · DataLens</title>' in html
        assert 'id="model-settings-form"' in html
        assert 'id="provider-list"' in html
        assert 'id="default-provider-select"' in html
        assert 'id="default-model-select"' in html
        assert 'id="activate-default-model"' in html
        assert 'id="settings-runtime-status"' in html
        assert 'id="settings-nav-status"' in html
        assert 'model-settings-dialog' not in html
        assert '<dialog id="provider-create-dialog"' in html
        assert '<dialog id="discovery-panel"' in html
        assert '<dialog id="batch-model-editor"' in html
        assert 'id="batch-model-input"' in html
        parser = ScriptReferences()
        parser.feed(html)
        for path in ('/static/js/pages/settings.js',):
            references = [src for src in parser.sources if urlsplit(src).path == path]
            assert len(references) == 1
            assert urlsplit(references[0]).query.startswith('v=')
            asset = client.get(references[0])
            assert asset.status_code == 200
            assert 'javascript' in asset.headers['content-type']
            assert asset.content.strip()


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
        if tag == "aside" and self.expected_aside_class in classes:
            self.rail_depth = 1
            return
        if self.rail_depth > 0:
            self.rail_depth += 1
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
            self.rail_depth -= 1


def test_all_workspaces_link_to_the_standalone_settings_page(tmp_path):
    expected_pages = {
        '/': ('<title>AI 数据分析 · DataLens</title>', '#analysis', 'app-sidebar'),
        '/sources': ('<title>数据源管理 · DataLens</title>', '/sources', 'app-sidebar'),
        '/evaluation': ('<title>模型评估 · DataLens</title>', '/evaluation', 'app-sidebar'),
        '/settings': ('<title>系统设置 · DataLens</title>', '/settings', 'app-sidebar'),
    }
    with TestClient(create_app(tmp_path/'history.db'),
                    base_url='http://localhost') as client:
        for path, (title_tag, current_href, aside_class) in expected_pages.items():
            response = client.get(path)
            assert response.status_code == 200
            html = response.text
            assert title_tag in html
            assert 'fill="white"' not in html
            nav = NavStructureParser(aside_class)
            nav.feed(html)
            settings_links = [link for link in nav.links if link['href'] == '/settings']
            assert len(settings_links) == 1, (path, nav.links)
            settings_link = settings_links[0]
            assert settings_link['title'] == '系统设置'
            assert settings_link['aria-label'] == '系统设置'
            assert settings_link['has_status_dot'] is True
            current_links = [link for link in nav.links if link['aria-current'] == 'page']
            assert [link['href'] for link in current_links] == [current_href], (path, nav.links)
