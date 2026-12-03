import json
import runpy
import sqlite3
from pathlib import Path

import live_pool_patrol as p

AT = 20_000
SQL = runpy.run_path(str(Path(__file__).parents[2]/'mirror/control/mirror_control/live_pool.py'))['ACCOUNTS']


def account(n, **changes):
    return p.sanitize({**dict(account_id=f'account-{n}', upstream_email=f'a{n}@example.test', slot_id=f'slot-{n}',
                egress_id=f'exit-{n}', slot_name=f'槽位 {n}', egress_name=f'出口 {n}',
                slot_egress_id=f'exit-{n}', health='ok', signed_in=1, checked_at=AT-3,
                updated_at=AT-4, last_synced_at=AT-3, sync_interval=300, schedulable=1,
                has_credential=1, identity_state='verified', tier_state='verified',
                tier='plus', plan_seen='plus'), **changes})


def test_roster_hides_off_and_archived_even_if_enabled_and_follows_new_bindings(tmp_path):
    db=tmp_path/'pool.sqlite3'
    with sqlite3.connect(db) as c:
        c.executescript("""
          CREATE TABLE accounts(account_id,upstream_email,tier,slot_id,egress_id,binding_revision,updated_at,status,purpose);
          CREATE TABLE public_slots(slot_id,name,state);
          CREATE TABLE egress(egress_id,label);
          CREATE TABLE pool_archive(resource,target);
          CREATE TABLE account_health(account_id,state,checked_at,last_ok_at,page_status,api_status,signed_in,
            identity_state,tier_state,plan_seen);
          CREATE TABLE account_credentials(account_id);
          CREATE TABLE slot_snapshots(slot_id,last_synced_at,sync_interval,schedulable,egress_id);
          INSERT INTO accounts VALUES ('first','a@example.test','plus','s1','e1',1,0,'active','paid'),
            ('off','b@example.test','plus','s1','e1',1,0,'off','paid'),
            ('archived','c@example.test','plus','s1','e1',1,0,'active','paid');
          INSERT INTO pool_archive VALUES ('accounts','archived');
          INSERT INTO public_slots VALUES ('s1','Slot one','ready');
          INSERT INTO egress VALUES ('e1','Exit one');
        """)
    assert [(r['account_id'],r['slot_name'],r['egress_name']) for r in p.roster(db,SQL)]==[
        ('first','Slot one','Exit one')]
    with sqlite3.connect(db) as c:
        c.executescript("""
          INSERT INTO public_slots VALUES ('s2','Slot two','ready');
          INSERT INTO egress VALUES ('e2','Exit two');
          INSERT INTO accounts VALUES ('new','d@example.test','plus','s2','e2',2,0,'active','paid');
          INSERT INTO pool_archive VALUES ('accounts','first');
        """)
    assert [(r['account_id'],r['slot_id'],r['egress_id']) for r in p.roster(db,SQL)]==[('new','s2','e2')]


def test_batched_probes_cover_every_id_even_if_one_batch_fails():
    ids=[f'x{i:02}' for i in range(37)]
    calls=[]
    def invoke(batch):
        calls.append(batch)
        return {} if len(calls)==2 else dict.fromkeys(batch,'ok')
    outs=p.probe_batches(ids,12,{'ok'},invoke,clock=lambda:AT)
    assert list(outs)==ids and list(map(len,calls))==[12,12,12,1]
    assert [k for k,v in outs.items() if v[0]=='unconfirmed']==ids[12:24]
    assert outs[ids[-1]]==('ok',AT)


def test_fresh_account_probes_follow_ready_routes_without_fixed_pool_size():
    rows=[account(i,binding_revision=i) for i in range(11)]
    routes={f'exit-{i}':('target_reached',AT) for i in range(11)}
    slots={f'slot-{i}':('ready_idle',AT) for i in range(11)}
    routes['exit-2']=('exit_probe_failed',AT)
    del slots['slot-6']
    calls=[]
    def invoke(batch):
        calls.extend(batch)
        return {aid:{'state':'ok','checked_at':AT} for aid,_ in batch}
    r=p.account_results(rows,routes,slots,invoke)
    assert calls==[(f'account-{i}',i) for i in range(11) if i not in (2,6)]
    assert set(r)=={aid for aid,_ in calls}


def test_healthy_is_brief_and_a_stale_result_is_not_a_false_green():
    r,s={'exit-1':('target_reached',AT)},{'slot-1':('ready_idle',AT)}
    clean=p.assemble('CHK-patrol-1',AT,[account(1)],r,s)
    assert clean['good']==dict(accounts=1,slots=1,routes=1)
    assert '本轮无待处理事项' in p.render(clean) and '@' not in p.render(clean)
    gaps=p.assemble('CHK-patrol-1',AT,[account(1,checked_at=1)],r,s)
    assert [x['layer'] for x in gaps['problems']]==['patrol']
    assert '本轮无待处理事项' not in p.render(gaps) and '未确认' not in p.render(gaps)


def test_route_and_slot_incidents_explain_missing_account_checks_once():
    rows=[account(1,health='unreachable'),account(2,health='session_dead',signed_in=0),
          account(3,checked_at=1),account(4,health='unreachable',egress_id='exit-1',slot_egress_id='exit-1')]
    routes={f'exit-{i}':('target_reached',AT) for i in range(1,4)}
    routes['exit-1']=('exit_probe_failed',AT)
    slots={f'slot-{i}':('ready_idle',AT) for i in range(1,5)}
    slots['slot-3']=('runtime_not_ready',AT)
    snap=p.assemble('CHK-patrol-1',AT,rows,routes,slots)
    assert not snap['gaps']
    assert {x['layer'] for x in snap['problems']}=={'route','slot','account'}
    msg=p.render(snap)
    assert msg.count('代理出口异常')==1
    assert all(msg.count(f'a{i}@example.test')==1 for i in range(1,5))
    assert '根因' not in msg and '出错' not in msg


def test_account_pass_requires_identity_and_matching_plan_not_only_a_login():
    routes={'exit-1':('target_reached',AT)}
    slots={'slot-1':('ready_idle',AT)}
    for changes in ({'identity_state':''}, {'tier_state':'unverified'}, {'plan_seen':'free'}):
        snap=p.assemble('CHK-patrol-1',AT,[account(1,**changes)],routes,slots)
        assert snap['good']['accounts']==0
        assert snap['gaps']=={'账号身份或套餐证据不全':['a1@example.test']}
    missing=p.assemble('CHK-patrol-1',AT,[account(1,has_credential=0)],routes,slots)
    assert missing['problems'][0]['title']=='缺少凭据'
    free=p.assemble('CHK-patrol-1',AT,[account(1,tier='free',plan_seen='free',tier_state='not_paid')],routes,slots)
    assert free['good']['accounts']==1


def test_group_delivery_receipt_and_private_drilldown(tmp_path):
    state,admin=tmp_path/'state',tmp_path/'admin'
    state.mkdir();admin.mkdir()
    key='MAN-patrol-1'
    routes={'exit-1':('target_reached',AT)}
    slots={'slot-1':('ready_idle',AT)}
    def observe(k):
        return p.assemble(k,AT,[account(1,health='session_dead',stage='identity')],routes,slots)
    messages=[]
    def receive(msg):
        messages.append(msg)
        return {'id':'receipt-fixture'}
    assert p.deliver(state,key,'a'*40,observe,receive,admin=admin)=='accepted'
    assert p.deliver(state,key,'a'*40,observe,receive,admin=admin)=='accepted'
    assert len(messages)==1 and 'a1@example.test' in messages[0] and '核对身份' in messages[0]
    assert json.loads((state/(key+'.json')).read_text())['receipt']=='receipt-fixture'
    assert json.loads((admin/(key+'.json')).read_text())['report_id']==key


def test_lost_receipt_is_not_retried(tmp_path):
    key='CHK-patrol-1'
    attempts=[]
    def fail(message):
        attempts.append(message)
        raise TimeoutError()
    def collect(k):
        return p.assemble(k,AT,[],{},{},roster_error='测试')
    assert p.deliver(tmp_path,key,'a'*40,collect,fail)=='unknown'
    assert p.deliver(tmp_path,key,'a'*40,collect,fail)=='unknown'
    assert len(attempts)==1
    assert json.loads((tmp_path/(key+'.snapshot.json')).read_text())['report_revision']=='a'*40


def test_collect_public_reads_health_distribution(tmp_path):
    db = tmp_path / 'public.sqlite3'
    with sqlite3.connect(db) as c:
        c.executescript("""
          CREATE TABLE accounts(account_id TEXT PRIMARY KEY, tier TEXT, status TEXT, purpose TEXT);
          CREATE TABLE account_health(account_id TEXT PRIMARY KEY, state TEXT, checked_at INTEGER);
          INSERT INTO accounts VALUES ('a1','plus','active','paid'),
                                      ('a2','pro','active','paid'),
                                      ('a3','plus','active','paid'),
                                      ('a4','pro','active','paid'),
                                      ('a5','plus','active','off');
          INSERT INTO account_health VALUES ('a1','ok',1000),
                                            ('a2','session_dead',900),
                                            ('a3','unchecked',NULL);
        """)
    rows, error = p._read_public_accounts(str(db))
    assert error is None
    # a5 is excluded (purpose='off'), a4 has no health row -> 'unchecked' via coalesce
    assert len(rows) == 4
    health_map = {r['account_id']: r['health'] for r in rows}
    assert health_map['a1'] == 'ok'
    assert health_map['a2'] == 'session_dead'
    assert health_map['a3'] == 'unchecked'
    assert health_map['a4'] == 'unchecked'
    # verify assemble/render propagates the counts correctly
    data = p.assemble('CHK-test-1', AT, [], {}, {}, public_rows=rows, public_error=None)
    assert data['public_rows'] is rows
    assert data['public_error'] is None
    rendered = p.render(data)
    assert '公益号' in rendered
    assert '健康 1' in rendered
    assert '未探测 2' in rendered
    assert '失效 1' in rendered


def test_collect_public_error_surfaces_in_render():
    data = p.assemble('CHK-test-2', AT, [], {}, {}, public_rows=[], public_error='no such file')
    rendered = p.render(data)
    assert '公益号状态读取失败' in rendered
    assert 'no such file' not in rendered  # error detail not leaked into message
