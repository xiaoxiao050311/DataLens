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
        assert '<title>系统设置 · SQL Analyst Agent</title>' in html
        assert 'id="model-settings-form"' in html
        assert 'id="provider-list"' in html
        assert 'id="default-provider-select"' in html
        assert 'id="default-model-select"' in html
        assert 'id="activate-default-model"' in html
        assert 'id="settings-runtime-status"' in html
        assert 'id="settings-nav-status"' in html
        assert 'model-settings-dialog' not in html
        parser = ScriptReferences()
        parser.feed(html)
        for path in ('/static/settings-page.js', '/static/settings.js'):
            references = [src for src in parser.sources if urlsplit(src).path == path]
            assert len(references) == 1
            assert urlsplit(references[0]).query.startswith('v=')
            asset = client.get(references[0])
            assert asset.status_code == 200
            assert 'javascript' in asset.headers['content-type']
            assert asset.content.strip()


def test_all_workspaces_link_to_the_standalone_settings_page(tmp_path):
    with TestClient(create_app(tmp_path/'history.db'),
                    base_url='http://localhost') as client:
        for path in ('/', '/sources', '/evaluation'):
            response = client.get(path)
            assert response.status_code == 200
            assert 'href="/settings"' in response.text
