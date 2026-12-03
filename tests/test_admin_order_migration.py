"""Legacy migration URLs preserve exact order IDs and reject malformed CSRF."""
import asyncio
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import HTTPException

from test_admin_orders import audit_db, authorized, make_order, refund_request
from gateway import admin
from utils import audit, store


@pytest.mark.parametrize('prefix', ['', 'ops-test'])
def test_refund_migration_query_encodes_the_order_id_without_extra_parameters(db, audit_db, authorized, monkeypatch, prefix):
    monkeypatch.setattr(admin, 'api_prefix', prefix)
    order_id = 'order & ? / " <x> # 中文'
    before = make_order(order_id, status='paid')
    with pytest.raises(HTTPException) as caught:
        asyncio.run(admin.routing_admin_order_refund(refund_request({'order_id':order_id})))
    assert caught.value.status_code == 409
    target = caught.value.detail.split('请前往 ', 1)[1].split('，', 1)[0]
    parsed = urlsplit(target)
    assert parsed.path == ('/' + prefix if prefix else '') + '/admin/entitlement-ops'
    assert parse_qs(parsed.query) == {'query':[order_id]}
    assert store.get_order(order_id, strict=True) == before
    assert audit.recent()[0]['ok'] is False


@pytest.mark.parametrize('csrf', [1, ['synthetic-csrf'], {'value':'synthetic-csrf'}])
def test_refund_migration_rejects_non_string_csrf_before_order_lookup(authorized, monkeypatch, csrf):
    def unexpected_lookup(*args, **kwargs):
        pytest.fail('CSRF rejection must precede order lookup')
    monkeypatch.setattr(store, 'get_order', unexpected_lookup)
    with pytest.raises(HTTPException) as caught:
        asyncio.run(admin.routing_admin_order_refund(refund_request({'order_id':'unknown','csrf_token':csrf})))
    assert caught.value.status_code == 403
