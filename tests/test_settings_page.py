"""Standalone system settings page and cross-workspace navigation."""
from fastapi.testclient import TestClient

from sql_agent.web import create_app


def test_settings_page_is_standalone_and_contains_existing_model_controls(tmp_path):
    with TestClient(create_app(tmp_path/'sales.db', tmp_path/'history.db'),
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
        assert '/static/settings-page.js?v=1.9.2' in html
        assert '/static/settings.js?v=1.9.3' in html


def test_all_workspaces_link_to_the_standalone_settings_page(tmp_path):
    with TestClient(create_app(tmp_path/'sales.db', tmp_path/'history.db'),
                    base_url='http://localhost') as client:
        for path in ('/', '/sources', '/evaluation'):
            response = client.get(path)
            assert response.status_code == 200
            assert 'href="/settings"' in response.text
