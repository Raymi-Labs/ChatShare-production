"""Rendered admin controls must remain within the authentication cookie path."""
import re
from pathlib import Path
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from jinja2 import FileSystemLoader
from app import templates
from gateway import admin, admin_nodes

@pytest.mark.parametrize('suffix,handler', [('nodes', admin_nodes.page), ('logs', admin.routing_admin_logs_page)])
def test_admin_actions_and_polling_keep_prefix(db, monkeypatch, suffix, handler):
    monkeypatch.setattr(admin, 'api_prefix', 'ops-test')
    monkeypatch.setattr(admin_nodes, 'api_prefix', 'ops-test')
    monkeypatch.setattr(admin, 'is_admin_authorized', lambda request: True)
    monkeypatch.setattr(admin, 'require_ip_whitelist', lambda request: None)
    monkeypatch.setattr(admin, 'check_rate_limit', lambda *args: None)
    monkeypatch.setattr(templates.env, 'loader', FileSystemLoader(str(Path(__file__).resolve().parents[1] / 'templates')))
    app = FastAPI()
    app.add_api_route('/ops-test/admin/' + suffix, handler)
    response = TestClient(app).get('/ops-test/admin/' + suffix)
    assert response.status_code == 200
    assert not re.search(r'(?:action|href)="/admin/', response.text)
    assert not re.search(r'fetch\([\'"]/admin/', response.text)
    expected = '/ops-test/admin/tasks/' if suffix == 'nodes' else '/ops-test/admin/logs/tail?'
    assert expected in response.text
