"""Regression checks for unambiguous operator lookup and non-secret user links."""
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
import re

from fastapi import FastAPI
from fastapi.testclient import TestClient
from jinja2 import FileSystemLoader
import pytest

from app import templates
from gateway import admin, admin_users
from test_admin_entitlement_ops import paid
from utils import admin_entitlement_ops as ops
from utils import store, usage_details


def other_user(email='other@example.test'):
    store.create_user_with_trial(email, password_hash='synthetic', seed='synthetic-other-seed',
                                 status='active', trial_tier='plus', trial_total=3)
    return store.get_user_auth(email)['user_id']


def test_request_and_order_owned_by_different_users_are_ambiguous(paid):
    owner = store.get_user_auth('ops@example.test')['user_id']
    other_user()
    store.create_order('request-collision', 'other@example.test', 'plus-shared-1d', '1')
    usage_details.start(user_id=owner, entitlement_id=paid['entitlement_id'], request_id='request-collision')
    with pytest.raises(ops.OperationError) as caught:
        ops.lookup('request-collision')
    assert caught.value.status == 409


def test_email_cannot_shadow_another_stable_user_id(paid):
    uid = store.get_user_auth('ops@example.test')['user_id']
    other_user(email=uid)
    with pytest.raises(ops.OperationError) as caught:
        ops.lookup(uid)
    assert caught.value.status == 409


def test_corrupt_paid_request_does_not_identify_a_foreign_entitlement(paid):
    uid = other_user()
    with store._connect() as conn:
        conn.execute('INSERT INTO usage_details(request_id,user_id,entitlement_id,generation_kind,occurred_at) '
                     'VALUES (?,?,?,?,?)', ('corrupt-request', uid, paid['entitlement_id'], 'chat', 1))
    with pytest.raises(ops.OperationError) as caught:
        ops.lookup('corrupt-request')
    assert caught.value.status == 404


def test_user_links_resolve_with_stable_id_and_keep_email_out_of_url(paid, monkeypatch):
    monkeypatch.setattr(admin_users, '_page_gate', lambda _: None)
    monkeypatch.setattr(admin, 'api_prefix', 'staff')
    monkeypatch.setattr(templates.env, 'loader', FileSystemLoader(str(Path(__file__).resolve().parents[1] / 'templates')))
    local = FastAPI()
    local.add_api_route('/staff/admin/users', admin_users.users_page)
    page = TestClient(local).get('/staff/admin/users')
    assert page.status_code == 200
    links = re.findall(r'href="([^"]*entitlement-ops\?query=[^"]*)"', page.text)
    assert len(links) == 1
    target = urlsplit(links[0])
    uid = store.get_user_auth('ops@example.test')['user_id']
    assert target.path == '/staff/admin/entitlement-ops'
    assert parse_qs(target.query) == {'query': [uid]}
    assert ops.lookup(uid)['entitlements'][0]['entitlement_id'] == paid['entitlement_id']
    assert 'ops@example.test' not in page.text
