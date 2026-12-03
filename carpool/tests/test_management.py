"""Management contract against real isolated SQLite, never production accounts."""
import json
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient

from carpool import management
from tests.conftest import add_account


def operation(db, at, **overrides):
    row = db.read_now(lambda c: management.row_on(c, 'accounts', 'acc-1'))
    return dict(operation_id='operation-00000000001', resource='accounts', target='acc-1', action='note',
                reason='synthetic acceptance', version=management.digest(row), values={'note': 'updated'}, **overrides)


def test_account_change_is_atomic_and_replay_is_bound(db, at):
    add_account(db, at=at)
    data = operation(db, at)
    def change():
        return db.write_now(lambda c: management.mutate_on(c, 'admin:test', data, at))
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: change(), range(2)))
    assert results[0] == results[1]
    row = db.read_now(lambda c: management.row_on(c, 'accounts', 'acc-1'))
    assert row['note'] == 'updated'
    assert row['revision'] == 1
    assert db.read_now(lambda c: c.execute('SELECT COUNT(*) FROM management_operations').fetchone()[0]) == 1
    for modified in ({**data, 'values': {'note': 'other'}}, {**data, 'operation_id': 'operation-00000000002'}):
        with pytest.raises(HTTPException) as error:
            db.write_now(lambda c: management.mutate_on(c, 'admin:test', modified, at))
        assert error.value.status_code == 409
    with pytest.raises(HTTPException):
        db.write_now(lambda c: management.mutate_on(c, 'admin:other', data, at))


def test_reads_allow_only_explicit_non_secret_columns(db, at):
    add_account(db, at=at)
    db.write_now(lambda c: c.execute("UPDATE accounts SET codex_rt='SYNTHETIC_PRIVATE_REFRESH'"))
    for name in management.RESOURCES:
        result = db.read_now(lambda c: management.list_on(c, name, '', 1))
        assert 'SYNTHETIC_PRIVATE_REFRESH' not in json.dumps(result)
        assert 'synthetic-fixture' not in json.dumps(result)
    with pytest.raises(HTTPException):
        db.read_now(lambda c: management.list_on(c, 'account_credentials', '', 1))
    result = db.read_now(lambda c: management.list_on(c, 'accounts', "%' OR 1=1 --", 1))
    assert result['total'] == 0
    assert db.read_now(lambda c: management.list_on(c, 'accounts', 'acc-1', 1))['total'] == 1


async def test_connector_default_closed_and_bounded(db, at):
    add_account(db, at=at)
    app = FastAPI()
    management.install(app, db, key='', owner='test')
    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://owner.test') as c:
        assert (await c.get('/internal/manage/v1/catalog')).status_code == 403
    app = FastAPI()
    management.install(app, db, key='synthetic-' * 5, owner='test')
    headers = {'x-management-key': 'synthetic-' * 5, 'x-management-actor': 'admin:test', 'x-management-owner': 'test'}
    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://owner.test', headers=headers) as c:
        assert (await c.get('/internal/manage/v1/data/accounts')).status_code == 200
        account_data = (await c.get('/internal/manage/v1/data/accounts')).json()
        assert account_data['create_actions'] == []
        assert 'repair' not in account_data['actions']
        assert (await c.post('/internal/manage/v1/operations', json={'resource':'accounts','action':'import'})).status_code == 409
        assert (await c.get('/internal/manage/v1/data/accounts', headers={'x-management-owner': 'wrong'})).status_code == 409
        assert (await c.get('/internal/manage/v1/data/accounts?page=0')).status_code == 422
        assert (await c.post('/internal/manage/v1/operations', content=b'x' * 75001)).status_code == 413
        assert (await c.post('/internal/manage/v1/operations', json=operation(db, at))).status_code == 200
        assert (await c.post('/internal/manage/v1/operations', json=[])).status_code == 422


async def test_public_account_probe_uses_manual_cadence_and_audits(db, at, monkeypatch):
    from carpool import public_health
    aid = add_account(db, at=at)
    calls = []
    async def probe(owner_db, account_id, *, on_cadence, guard):
        assert owner_db is db and on_cadence is False
        assert db.read_now(guard)
        calls.append(account_id)
        return 'ok'
    monkeypatch.setattr(public_health,'probe_once',probe)
    app = FastAPI()
    management.install(app,db,key='synthetic-'*5,owner='public')
    headers={'x-management-key':'synthetic-'*5,'x-management-actor':'admin:test','x-management-owner':'public'}
    path=f'/internal/manage/v1/accounts/{aid}/health-probe'
    async with AsyncClient(transport=ASGITransport(app=app),base_url='http://owner.test') as c:
        assert (await c.post(path)).status_code == 403
        assert (await c.post(path,headers=headers)).json()['state'] == 'ok'
        assert (await c.post(path,headers=headers)).status_code == 429
    assert calls == [aid]


async def test_probe_key_does_not_open_other_management_routes(db, monkeypatch):
    key = 'synthetic-probe-key-' * 3
    monkeypatch.setenv('CHATSHARE_ACCOUNT_HEALTH_PROBE_KEY',key)
    app = FastAPI()
    management.install(app,db,key='',owner='public')
    headers={'x-management-key':key,'x-management-actor':'admin:test','x-management-owner':'public'}
    async with AsyncClient(transport=ASGITransport(app=app),base_url='http://owner.test') as c:
        assert (await c.post('/internal/manage/v1/accounts/nonexistent/health-probe',headers=headers)).status_code == 404
        assert (await c.get('/internal/manage/v1/catalog',headers=headers)).status_code == 403
        assert (await c.post('/internal/manage/v1/operations',headers=headers,json={})).status_code == 403


async def test_read_key_has_no_mutation_or_probe_capability(db, monkeypatch):
    read_key='read-only-fixture-'*3
    monkeypatch.setenv('CHATSHARE_MANAGEMENT_READ_KEY',read_key)
    monkeypatch.setenv('CHATSHARE_ACCOUNT_HEALTH_PROBE_KEY','probe-fixture-'*3)
    app=FastAPI()
    management.install(app,db,key='',owner='public',runtime_actions={'browser','slots'})
    headers={'x-management-key':read_key,'x-management-actor':'admin:test','x-management-owner':'public'}
    async with AsyncClient(transport=ASGITransport(app=app),base_url='http://owner.test',headers=headers) as client:
        assert (await client.get('/internal/manage/v1/catalog')).status_code==200
        result=await client.get('/internal/manage/v1/data/accounts')
        assert result.status_code==200
        assert result.json()['actions']==result.json()['create_actions']==[]
        assert (await client.get('/internal/manage/v1/data/accounts',headers={'x-management-owner':'wrong'})).status_code==409
        assert (await client.post('/internal/manage/v1/operations',json={})).status_code==403
        assert (await client.post('/internal/manage/v1/accounts/nonexistent/health-probe')).status_code==403
        assert (await client.post('/internal/manage/v1/users/user-fixture/ban',json={})).status_code==403


def test_slot_operation_is_queued_not_reported_complete(db, at):
    data = dict(operation_id='create-slot-00000000001', resource='slots', target='', action='create', reason='synthetic', version='',
                values={'name': 'Synthetic', 'tiers': ['plus'], 'exclusive': True, 'proxy_url': 'socks5h://synthetic:secret@proxy.example.test:1080'})
    result = db.write_now(lambda c: management.mutate_on(c, 'admin:test', data, at))
    assert result['state'] == 'queued'
    rows = db.read_now(lambda c: management.list_on(c, 'slots', '', 1))['rows']
    assert rows[0]['state'] == 'provisioning'
    assert 'secret' not in json.dumps(rows)
    assert 'secret' not in json.dumps(db.read_now(lambda c: management.list_on(c, 'audit', '', 1)))
    with pytest.raises(HTTPException) as error:
        db.write_now(lambda c: management.mutate_on(c, 'admin:test', {**data, 'operation_id': 'create-slot-00000000002'}, at))
    assert error.value.detail == 'proxy_already_bound'
    assert len(db.read_now(lambda c: management.list_on(c, 'slots', '', 1))['rows']) == 1


def test_inventory_policy_respects_occupancy_and_version(db, at):
    add_account(db, at=at)
    if 'inventory' not in db.read_now(management.catalog):
        return  # This contract also runs in the public owner's repository.
    row = db.read_now(lambda c: management.list_on(c, 'inventory', '', 1))['rows'][0]
    data = dict(operation_id='inventory-operation-01', resource='inventory', target='acc-1', action='policy', reason='synthetic', version=row['_version'], values={'pool_policy': 'shared_5'})
    db.write_now(lambda c: management.mutate_on(c, 'admin:test', data, at))
    assert db.read_now(lambda c: c.execute('SELECT pool_policy FROM commerce_policies').fetchone()[0]) == 'shared_5'
    with pytest.raises(HTTPException):
        db.write_now(lambda c: management.mutate_on(c, 'admin:test', {**data, 'operation_id':'inventory-operation-02'}, at))


def test_log_listing_has_bounded_recent_window():
    import sqlite3
    c = sqlite3.connect(':memory:')
    c.row_factory = sqlite3.Row
    c.execute('CREATE TABLE log_events(id INTEGER PRIMARY KEY,at INTEGER,request_id TEXT,trace_id TEXT,event TEXT,status INTEGER,duration_ms INTEGER,error_class TEXT,account_id TEXT,slot_id TEXT)')
    c.executemany('INSERT INTO log_events VALUES (?,?,?,?,?,?,?,?,?,?)', [(i,i,'old-only' if i == 1 else 'recent','','event',200,1,'','','') for i in range(1,10003)])
    result = management.list_on(c,'logs','',1)
    assert result['total'] == 10000
    assert len(result['rows']) == 50
    assert result['rows'][0]['id'] == 10002
    assert management.list_on(c,'logs','old-only',1)['total'] == 0
    assert '10000' in result['label']
