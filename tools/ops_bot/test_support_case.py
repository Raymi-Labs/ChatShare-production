import sqlite3
import hashlib
import json
from pathlib import Path

import pytest
import database_reader
from database_reader import Reader, Failure


@pytest.fixture
def case(tmp_path, monkeypatch):
    now = 1_800_000_000
    monkeypatch.setattr(database_reader.time, 'time', lambda: now)
    root = tmp_path
    paths = {k: str(root / (k + '.db')) for k in
             ('commercial_business', 'commercial_pool', 'public', 'commercial_logs', 'public_logs')}
    account = 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa'
    rid = '1' * 32
    with sqlite3.connect(paths['commercial_business']) as db:
        db.executescript("""
            CREATE TABLE users(id TEXT PRIMARY KEY,email TEXT,password_hash TEXT);
            CREATE TABLE orders(id TEXT PRIMARY KEY,user_id,product_id,tier,pool_policy,price_cents,
                status,paid_at,activated_at,expires_at,grant_id,error_code,created_at,reservation_id);
            CREATE TABLE payment_events(provider_txn TEXT PRIMARY KEY,order_id,received_at,price_cents);
            CREATE TABLE entitlements(id TEXT PRIMARY KEY,user_id,grant_id,tier,pool_policy,
                account_alias,status,expires_at,updated_at);
            INSERT INTO users VALUES ('subject','buyer@example.test','do-not-return');
        """)
        db.execute("INSERT INTO orders VALUES ('order-123','subject','plus-shared_5-day','plus','shared_5',390,"
                   "'active',?,?,?,'grant-123',NULL,?,'reservation-123')",(now-3600,now-3599,now+82800,now-3610))
        db.execute("INSERT INTO payment_events VALUES ('provider-123','order-123',?,390)", (now-3600,))
        db.execute("INSERT INTO entitlements VALUES ('entitlement-123','subject','grant-123','plus',"
                   "'shared_5','alias','active',?,?)",(now+82800,now-3599))
    lease_schema = """
        CREATE TABLE pb_leases(lease_id TEXT PRIMARY KEY,account_id,tier,created_at,activity_at,
            released_at,release_reason,owner_id,visitor_hash);
        CREATE TABLE pb_tasks(task_id TEXT PRIMARY KEY,lease_id,kind,state,started_at,finished_at);
    """
    with sqlite3.connect(paths['commercial_pool']) as db:
        db.executescript(lease_schema + """
            CREATE TABLE commerce_grants(grant_id TEXT PRIMARY KEY);
            CREATE TABLE access_grants(grant_id TEXT PRIMARY KEY);
            CREATE TABLE audit_events(id INTEGER PRIMARY KEY,action,target,detail,created_at);
            ALTER TABLE pb_leases ADD expires_at INTEGER;
            INSERT INTO commerce_grants VALUES ('grant-123');
        """)
        ledger = (Path(__file__).resolve().parents[2]
                  / 'mirror/control/mirror_control/migrations/0008_pool_leases.sql')
        db.executescript(ledger.read_text())
        db.execute("INSERT INTO pool_leases VALUES ('public','borrow-123','borrow-request',?,'public-4',?,?,?,'released')",
                   (account,now-4700,now-2000,now-4000))
        db.execute("INSERT INTO pb_leases VALUES ('grant-123',?,'plus',?,?,NULL,'',7,'private',?)",
                   (account,now-3599,now-500,now-50))
        db.execute("INSERT INTO audit_events VALUES (NULL,'commerce.selection.reserve','reservation-123',?,?)",
                   (json.dumps({'account':account,'reason':'selected','commercial_or_retained':2}),now-3610))
    with sqlite3.connect(paths['public']) as db:
        db.executescript(lease_schema + """
            CREATE TABLE pb_signin_accounts(subject TEXT PRIMARY KEY,visitor_hash,visitor_token);
            CREATE TABLE pb_feedback(id TEXT PRIMARY KEY,visitor_hash,status,created_at,updated_at,description);
            INSERT INTO pb_signin_accounts VALUES ('subject','public-visitor','do-not-return');
        """)
        db.execute("INSERT INTO pb_leases VALUES ('public-123',?,'plus',?,?,?,'released',4,'public-visitor')",
                   (account,now-4700,now-4200,now-4000))
        db.execute("INSERT INTO pb_tasks VALUES ('task-1','public-123','chat','completed',?,?)",(now-4250,now-4200))
        db.execute("INSERT INTO pb_feedback VALUES ('FB-123456','public-visitor','new',?,?,'do-not-return')",
                   (now-4000,now-4000))
    for alias in ('commercial_logs','public_logs'):
        with sqlite3.connect(paths[alias]) as db:
            db.execute("""CREATE TABLE log_events(id INTEGER PRIMARY KEY,at,request_id,trace_id,source,category,event,
                ok,status,upstream_status,duration_ms,error_class,account_id,seat,slot_id,method,path,detail)""")
            db.execute("""CREATE TABLE log_spans(at,trace_id,seq,hop,phase,status,duration_ms,error_class,detail)""")
            def event(at, seat, path, request_id=rid, event_name='http.response', detail='do-not-return'):
                db.execute('INSERT INTO log_events VALUES(NULL,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                           (at,request_id,request_id[:16],'mirror','ingress',event_name,0,429,429,
                            42,'rate_limit',account,seat,'slot-1','GET',path,detail))
            if alias == 'commercial_logs':
                event(now-300, 'pb-7', '/backend-api/conversation/private-body?token=do-not-return')
                db.execute("INSERT INTO log_spans VALUES (?,?,1,'upstream','headers',429,42,'rate_limit','do-not-return')",
                           (now-300,rid[:16]))
                event(now-100, 'pb-8', '/backend-api/conversation/another-user', '2'*32)
                ref=hashlib.sha256(account.encode()).hexdigest()[:24]
                event(now-250, 'pb-7', '/c/{segment}', '7'*32, detail='; route conversation_page; conversation_ref '+ref)
                event(now-249, 'pb-7', '/c/{segment}', '8'*32, detail='; conversation_ref '+ref+'; do-not-return')
                event(now-5000, 'pb-7', '/backend-api/conversation/old-grant', '3'*32)
                event(now-20, 'pb-7', '/backend-api/conversation/after-expiry', '6'*32)
                event(now-120, 'pb-7', '/backend-api/wham/usage', '4'*32, 'work.quota_snapshot',
                      'primary used_percent=100 reset_at=1800020000')
                event(now-119, 'pb-7', '/backend-api/wham/usage', '5'*32, 'work.quota_snapshot','do-not-return')
    return Reader(paths), account, rid


def test_support_email_connects_payment_lease_and_request_without_other_riders(case):
    reader, _, rid = case
    sources = reader.dispatch({'op':'support_case','key':'Buyer@example.test'})['sources']
    assert sources['orders']['rows'][0]['payment_cents'] == 390
    assert sources['commercial_selections']['rows'][0]['reason'] == 'selected'
    assert sources['commercial_pool_leases']['rows'][0]['lease_source'] == 'commercial'
    events=sources['commercial_pool_events']['rows']
    assert [e['request_id'] for e in events] == ['5'*32,'4'*32,'8'*32,'7'*32,rid]
    assert (events[-1]['route_family'],events[-1]['upstream_status']) == ('conversation_detail',429)
    assert events[1]['quota_snapshot'] == 'primary used_percent=100 reset_at=1800020000'
    assert events[0]['quota_snapshot'] is None
    assert sources['commercial_pool_spans']['rows'][0]['hop'] == 'upstream'
    assert sources['commercial_pool_retention']['rows'][0]['oldest_at'] < events[-1]['at']
    assert sources['public_events']['status'] == 'no_match_in_scope'
    assert 'do-not-return' not in json.dumps(sources)


def test_support_exact_ids_and_cross_pool_occupancy(case):
    reader, account, rid = case
    assert reader.support_case('provider-123')['sources']['orders']['rows'][0]['order_id']=='order-123'
    assert reader.support_case(rid,1)['sources']['commercial_pool_events']['rows'][0]['request_id']==rid
    result = reader.support_case(account)['sources']
    assert result['public_leases']['rows'][0]['lease_source']=='public'
    assert result['public_tasks']['rows'][0]['kind']=='chat'
    assert result['commercial_pool_leases']['rows'][0]['lease_source']=='commercial'
    assert result['commercial_conversation_requests']['rows'][0]['route_family']=='conversation_page'
    assert 'do-not-return' not in json.dumps(result)
    assert result['public_borrowed_leases']['rows'][0]['lease_id']=='borrow-123'
    assert reader.support_case('borrow-request')['sources']['public_borrowed_leases']['rows'][0]['released_at'] is not None
    assert any(row['snapshot']=='primary used_percent=100 reset_at=1800020000'
               for row in result['account_work_quota']['rows'])
    assert reader.support_case('FB-123456')['sources']['public_feedback']['rows'][0]['status']=='new'


def test_unavailable_is_not_no_match_and_queries_are_read_only(case):
    reader,_,_ = case
    result=reader.support_case('absent@example.test')['sources']
    assert result['customer']['status']=='no_match_in_scope'
    assert result['public_leases']['status']=='no_join_key'
    del reader.paths['public_logs']
    assert reader.support_case('buyer@example.test')['sources']['public_events']['status']=='unavailable'
    with pytest.raises(Failure):
        reader.support_case("';DROP TABLE users")
    with pytest.raises(Failure):
        reader.support_case('buyer@example.test',337)


def test_ops_tool_uses_existing_readonly_broker(case,monkeypatch):
    import query_mcp
    reader,_,rid=case
    monkeypatch.setattr(database_reader,'remote',reader.dispatch)
    tool=next(t for t in query_mcp.TOOLS if t['name']=='support_case')
    assert tool['annotations']['readOnlyHint']
    result=query_mcp.call(None,'support_case',{'key':rid})
    assert result['sources']['commercial_pool_events']['rows'][0]['request_id']==rid


def test_missing_borrow_ledger_is_not_evidence_of_no_borrow(case):
    reader,account,_=case
    with sqlite3.connect(reader.paths['commercial_pool']) as db:
        db.execute('DROP TABLE pool_leases')
    sources=reader.support_case(account)['sources']
    assert sources['public_borrowed_leases']['status']=='unavailable'
    assert sources['commercial_pool_leases']['status']=='matched'
