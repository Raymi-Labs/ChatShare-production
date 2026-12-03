from urllib.parse import parse_qs, urlsplit

import pytest
from carpool.public_web import build
from httpx import ASGITransport, AsyncClient

from carpool import clock
from carpool import public_benefit as pb
from carpool import public_directory as directory
from tests.conftest import add_public_account as add_account


@pytest.fixture(autouse=True)
def fixed_clock(at):
    with clock.frozen(at):
        yield


async def test_explicit_account_entry_never_falls_back_and_old_routes_allocate_nothing(db, at):
    with clock.frozen(at):
        add_account(db, 'a'); add_account(db, 'b')
        db.write_now(directory.register_on)
        app=build(db, origin='https://public.test', mirror_origin='https://mirror.test', entry_key='test')
        headers={'origin':'https://public.test'}
        async with AsyncClient(transport=ASGITransport(app=app),base_url='https://public.test') as client:
            home=await client.get('/')
            assert '01 · 风清扬' in home.text and '02 · 令狐冲' in home.text
            assert '我的历史对话' not in home.text and 'queue-form' not in home.text
            assert (await client.post('/enter/account/2')).status_code==403
            await client.post('/identity',headers=headers)
            for path in ('/enter/plus','/resume/legacy-conversation'):
                response=await client.post(path,headers=headers)
                assert response.headers['location'].startswith('/?m=choose&rid=')
            assert db.read_now(lambda c:c.execute('select count(*) from pb_leases').fetchone()[0])==0
            response=await client.post('/enter/account/2',headers=headers)
            ticket=parse_qs(urlsplit(response.headers['location']).query)['t'][0]
            grant=db.write_now(lambda c:pb.consume_on(c,ticket,at))
            assert grant.account_id=='b'
            token=client.cookies[pb.COOKIE]
            state=db.read_now(lambda c:pb.activity_on(c,ticket,'b',grant.seat,grant.binding_id,at))
            assert state['account_name']=='02 · 令狐冲'
            page=await client.get('/')
            assert '继续使用' in page.text and '释放席位' in page.text
            # Switching never silently changes a current lease.
            assert (await client.post('/enter/account/1',headers=headers)).status_code in (400,403)
            assert db.read_now(lambda c:c.execute('select account_id from pb_leases where released_at is null').fetchone()[0])=='b'
            lease=db.read_now(lambda c:c.execute('select lease_id from pb_leases where released_at is null').fetchone()[0])
            await client.post('/release/'+lease,headers=headers)
            # Full chosen account must not choose A instead.
            for _ in range(pb.SEATS_PER_ACCOUNT):
                other=db.write_now(lambda c:pb.create_visitor_on(c,at))
                db.write_now(lambda c:directory.acquire_on(c,other,2,at,8))
            page=await client.get('/')
            assert 'id="account-2"' in page.text and f'{pb.SEATS_PER_ACCOUNT} / {pb.SEATS_PER_ACCOUNT}' in page.text
            assert '<span class="account-state">已满</span>' in page.text
            assert (await client.get('/accounts/2')).headers['location']=='/#account-2'
            full=await client.post('/enter/account/2',headers=headers)
            assert full.headers['location'].startswith('/?m=full&rid=') and full.headers['location'].endswith('#account-2')
            assert not db.read_now(lambda c:c.execute('select 1 from pb_leases where visitor_hash=? and released_at is null',(pb._digest(token),)).fetchone())


def test_names_persist_through_pause_tier_and_slot_changes_and_numbers_never_reuse(db, at):
    add_account(db,'original')
    db.write_now(directory.register_on)
    before=db.read_now(lambda c:directory.name_on(c,'original'))
    db.write_now(lambda c:c.execute("update accounts set status='off',purpose='off',tier='pro' where account_id='original'"))
    add_account(db,'replacement')
    rows, hidden, _=db.write_now(lambda c:directory.list_on(c,'',at))
    assert [row['name'] for row in rows]==['02 · 令狐冲'] and not hidden
    assert db.read_now(lambda c:directory.name_on(c,'original'))==before
    db.write_now(lambda c:c.execute("update accounts set status='active',purpose='paid' where account_id='original'"))
    rows, _, _=db.write_now(lambda c:directory.list_on(c,'',at))
    assert [row['name'] for row in rows]==[before,'02 · 令狐冲']


async def test_hidden_account_leaves_only_its_holders_release_control(db, at):
    add_account(db,'retired')
    db.write_now(directory.register_on)
    add_account(db,'healthy')
    token=db.write_now(lambda c:pb.create_visitor_on(c,at))
    lease=db.write_now(lambda c:directory.acquire_on(c,token,1,at,8))
    db.write_now(lambda c:pb.claim_on(c,'retired',lease.seat,'synthetic-conversation',lease.binding_id,at))
    db.write_now(lambda c:c.execute('INSERT INTO pb_directory_transition(visitor_hash) VALUES (?)',(pb._digest(token),)))
    db.write_now(lambda c:c.execute("UPDATE accounts SET purpose='off' WHERE account_id='retired'"))
    app=build(db, origin='https://public.test', mirror_origin='https://mirror.test', entry_key='test')
    headers={'origin':'https://public.test'}
    async with AsyncClient(transport=ASGITransport(app=app),base_url='https://public.test') as client:
        for number in (1,999):
            assert (await client.get(f'/accounts/{number}')).headers['location']=='/?m=unavailable#accounts'
        guest=await client.get('/')
        assert '风清扬' not in guest.text and '/release/' not in guest.text
        assert (await client.get('/accounts/2')).headers['location']=='/#account-2'
        client.cookies.set(pb.COOKIE,token)
        holder=await client.get('/')
        assert '风清扬' not in holder.text and '/enter/account/1' not in holder.text
        assert '你以前使用过这些账号' not in holder.text
        assert '/release/'+lease.lease_id in holder.text
        assert (await client.post('/enter/account/1',headers=headers)).status_code==403
        assert (await client.post('/release/'+lease.lease_id,headers=headers)).status_code==303
        assert '/release/' not in (await client.get('/')).text
        assert (await client.post('/enter/account/2',headers=headers)).status_code==303
    assert db.read_now(lambda c:c.execute('SELECT count(*) FROM pb_content WHERE account_id=?',('retired',)).fetchone()[0])==1


async def test_migration_prompt_is_once_only_and_does_not_collect_new_history(db,at,monkeypatch):
    with clock.frozen(at):
        add_account(db,'a');db.write_now(directory.register_on)
        token=db.write_now(lambda c:pb.create_visitor_on(c,at))
        lease=db.write_now(lambda c:pb.acquire_on(c,token,'plus',at,account_id='a',queue_enabled=False))
        ticket=db.write_now(lambda c:pb.issue_on(c,token,lease.lease_id,at))
        db.write_now(lambda c:pb.consume_on(c,ticket,at))
        db.write_now(lambda c:c.execute('insert into pb_directory_transition(visitor_hash) values (?)',(pb._digest(token),)))
        app=build(db,origin='https://public.test',mirror_origin='https://mirror.test',entry_key='test')
        async with AsyncClient(transport=ASGITransport(app=app),base_url='https://public.test') as client:
            client.cookies.set(pb.COOKIE,token)
            first=await client.get('/')
            assert '你以前使用过这些账号' in first.text
            # All subsequent visits must avoid affinity/history lookups.
            from carpool import public_history
            def forbidden(*args):raise AssertionError('history tracking is retired')
            monkeypatch.setattr(public_history,'affinity_on',forbidden)
            assert '你以前使用过这些账号' not in (await client.get('/')).text
            response=await client.post('/enter/account/1',headers={'origin':'https://public.test'})
            assert response.status_code==303


async def test_no_queue_even_when_mail_is_configured(db):
    app=build(db,origin='https://public.test',mirror_origin='https://mirror.test',entry_key='test',queue_enabled=True)
    async with AsyncClient(transport=ASGITransport(app=app),base_url='https://public.test') as client:
        headers={'origin':'https://public.test'}
        for path,body in [('/queue/join',{'email':'synthetic@example.test','tier':'plus'}),('/queue/confirm',{'token':'old'}),('/queue/claim',{'token':'old'})]:
            assert (await client.post(path,json=body,headers=headers)).status_code in (400,403)
        assert '预约已停用' in (await client.get('/queue')).text


def test_existing_holder_can_continue_full_account_but_not_unhealthy_one(db,at):
    from carpool.errors import Denied
    add_account(db,'a');db.write_now(directory.register_on)
    tokens=[db.write_now(lambda c:pb.create_visitor_on(c,at)) for _ in range(pb.SEATS_PER_ACCOUNT)]
    leases=[db.write_now(lambda c:directory.acquire_on(c,t,1,at,8)) for t in tokens]
    assert db.write_now(lambda c:directory.acquire_on(c,tokens[0],1,at,8))==leases[0]
    db.write_now(lambda c:c.execute("UPDATE accounts SET status='paused' WHERE account_id='a'"))
    with pytest.raises(Denied,match='暂不可用'):
        db.write_now(lambda c:directory.acquire_on(c,tokens[0],1,at,8))
    assert db.write_now(lambda c:pb.release_on(c,tokens[0],leases[0].lease_id,at))
    with pytest.raises(Denied,match='不存在'):
        db.write_now(lambda c:directory.acquire_on(c,tokens[0],999,at,8))


async def test_last_seat_is_atomic_without_fallback(db,at):
    import asyncio

    from carpool.errors import SoldOut
    add_account(db,'a');add_account(db,'b');db.write_now(directory.register_on)
    for _ in range(pb.SEATS_PER_ACCOUNT-1):
        token=db.write_now(lambda c:pb.create_visitor_on(c,at))
        db.write_now(lambda c:directory.acquire_on(c,token,1,at,8))
    tokens=[db.write_now(lambda c:pb.create_visitor_on(c,at)) for _ in range(4)]
    async def attempt(token):
        try:return await db.run(lambda c:directory.acquire_on(c,token,1,at,8))
        except SoldOut:return None
    answers=await asyncio.gather(*(attempt(t) for t in tokens))
    assert sum(a is not None for a in answers)==1
    assert db.read_now(lambda c:dict(c.execute('SELECT account_id,count(*) FROM pb_leases WHERE released_at IS NULL GROUP BY account_id')))=={'a':pb.SEATS_PER_ACCOUNT}


def test_upgrade_preserves_live_records_and_only_seeds_existing_visitors(tmp_path,monkeypatch,at):
    import shutil

    from carpool import db as database
    migrations=database._MIGRATIONS
    old=tmp_path/'old';old.mkdir()
    for path in migrations.glob('*.sql'):
        if int(path.name.split('_')[0])<39:shutil.copy(path,old/path.name)
    monkeypatch.setattr(database,'_MIGRATIONS',old)
    store=database.Db(tmp_path/'upgrade.sqlite3');store.migrate()
    try:
        add_account(store,'a')
        token=store.write_now(lambda c:pb.create_visitor_on(c,at))
        lease=store.write_now(lambda c:pb.acquire_on(c,token,'plus',at,account_id='a',queue_enabled=False))
        ticket=store.write_now(lambda c:pb.issue_on(c,token,lease.lease_id,at))
        store.write_now(lambda c:pb.consume_on(c,ticket,at))
        store.write_now(lambda c:pb.start_task_on(c,lease.lease_id,'live-task','chat',at))
        store.write_now(lambda c:pb.claim_on(c,'a',lease.seat,'synthetic-conversation',lease.binding_id,at))
        store.write_now(lambda c:c.execute("INSERT INTO pb_queue(id,email,tier,state,created_at,expires_at,account_id,mail_next) VALUES ('old-hold','synthetic@example.test','plus','reserved',?,?,'a',?)",(at,at+600,at)))
        tables=('accounts','pb_leases','pb_tickets','pb_tasks','pb_content','pb_owners')
        # 加列会改变 `SELECT *` 的宽度；比较的是迁移前那几列的内容。
        store.read_now(lambda c:{t:len(c.execute('SELECT * FROM '+t+' LIMIT 1').description or []) for t in tables})
        columns=store.read_now(lambda c:{t:[r[1] for r in c.execute('PRAGMA table_info('+t+')')] for t in tables})
        before=store.read_now(lambda c:{t:[tuple(r)[:len(columns[t])] for r in c.execute('SELECT * FROM '+t)] for t in tables})
        monkeypatch.setattr(database,'_MIGRATIONS',migrations);store.migrate();store.migrate()
        assert before==store.read_now(lambda c:{t:[tuple(r)[:len(columns[t])] for r in c.execute('SELECT * FROM '+t)] for t in tables})
        assert store.read_now(lambda c:tuple(c.execute("SELECT state,account_id,mail_kind,mail_locked FROM pb_queue WHERE id='old-hold'").fetchone()))==('cancelled',None,'',0)
        assert store.read_now(lambda c:directory.name_on(c,'a'))=='01 · 风清扬'
        assert store.write_now(lambda c:directory.transition_on(c,token,at,{1}))==[{'number':1,'name':'01 · 风清扬'}]
        assert store.write_now(lambda c:directory.transition_on(c,token,at,{1}))==[]
        new=store.write_now(lambda c:pb.create_visitor_on(c,at))
        assert not store.read_now(lambda c:c.execute('SELECT 1 FROM pb_directory_transition WHERE visitor_hash=?',(pb._digest(new),)).fetchone())
        assert store.read_now(lambda c:c.execute('PRAGMA foreign_key_check').fetchall())==[]
    finally:store.close()


def test_free_account_with_absent_or_stale_health_is_not_offered(db, at):
    """A Free row is only inventory if the public loop has actually seen it lately."""
    from tests.conftest import add_account as add_raw
    add_raw(db, 'free-unchecked', tier='free', purpose='free', at=at)
    def offered():
        return [r['account_id'] for r in db.read_now(lambda c: pb._eligible_on(c, at))]
    assert offered() == []  # no health row at all
    db.write_now(lambda c: c.execute(
        "INSERT INTO account_health(account_id,state,checked_at,next_due_at) VALUES ('free-unchecked','ok',?,?)",
        (at - 24 * 3600, at)))
    assert offered() == []  # last probe was a day ago, past the 4 h window
    rows, _, _ = db.write_now(lambda c: directory.list_on(c, '', at))
    assert [r['account_id'] for r in rows] == []


def test_fresh_healthy_free_account_is_offered(db, at):
    add_account(db, 'free-fresh', tier='free', purpose='free', at=at)
    assert [r['account_id'] for r in db.read_now(lambda c: pb._eligible_on(c, at))] == ['free-fresh']
    rows, _, _ = db.write_now(lambda c: directory.list_on(c, '', at))
    assert [r['account_id'] for r in rows] == ['free-fresh']
    assert rows[0]['available'] is True


# --- helpers for faces tests ---

def _add_faces(db, account_id, n=3, display_seats=3, real_seats=2):
    """Insert n face rows for account_id into pb_account_faces."""
    for _ in range(n):
        db.write_now(lambda c, aid=account_id, ds=display_seats, rs=real_seats: c.execute(
            'INSERT INTO pb_account_faces(account_id,display_seats,real_seats) VALUES (?,?,?)',
            (aid, ds, rs)))


def _occupy_face(db, at, face_number, account_id, tier='plus'):
    """Create a visitor and acquire the given face number, return token."""
    token = db.write_now(lambda c: pb.create_visitor_on(c, at))
    db.write_now(lambda c: directory.acquire_on(c, token, face_number, at, 8))
    return token


# --- faces tests ---

def test_faces_expand_to_three_rows(db, at):
    add_account(db, 'face-acc', at=at)
    _add_faces(db, 'face-acc', n=3, display_seats=3, real_seats=2)
    rows, _, usage = db.write_now(lambda c: directory.list_on(c, '', at))
    face_rows = [r for r in rows if r['account_id'] == 'face-acc']
    assert len(face_rows) == 3
    assert all(r['share'] == 3 for r in face_rows)
    assert usage['plus']['quota'] == 9


def test_faces_display_numerator(db, at):
    add_account(db, 'face-acc', at=at)
    _add_faces(db, 'face-acc', n=3, display_seats=3, real_seats=2)
    rows, _, _ = db.write_now(lambda c: directory.list_on(c, '', at))
    face_rows = sorted([r for r in rows if r['account_id'] == 'face-acc'], key=lambda r: r['number'])
    # 0 real occupants -> displayed = min(3, 0+1) = 1
    assert face_rows[0]['occupied'] == 1
    # occupy face[0] with 1 person -> displayed = min(3, 1+1) = 2
    _occupy_face(db, at, face_rows[0]['number'], 'face-acc')
    rows2, _, _ = db.write_now(lambda c: directory.list_on(c, '', at))
    fr2 = {r['number']: r for r in rows2 if r['account_id'] == 'face-acc'}
    assert fr2[face_rows[0]['number']]['occupied'] == 2
    # occupy face[1] with 2 people -> displayed = min(3, 2+1) = 3
    _occupy_face(db, at, face_rows[1]['number'], 'face-acc')
    _occupy_face(db, at, face_rows[1]['number'], 'face-acc')
    rows3, _, _ = db.write_now(lambda c: directory.list_on(c, '', at))
    fr3 = {r['number']: r for r in rows3 if r['account_id'] == 'face-acc'}
    assert fr3[face_rows[1]['number']]['occupied'] == 3


def test_faces_full_at_real_seats(db, at):
    from carpool.errors import Denied
    add_account(db, 'face-acc', at=at)
    _add_faces(db, 'face-acc', n=3, display_seats=3, real_seats=2)
    rows, _, _ = db.write_now(lambda c: directory.list_on(c, '', at))
    face_rows = sorted([r for r in rows if r['account_id'] == 'face-acc'], key=lambda r: r['number'])
    fn = face_rows[0]['number']
    # fill up real_seats=2
    _occupy_face(db, at, fn, 'face-acc')
    _occupy_face(db, at, fn, 'face-acc')
    rows2, _, _ = db.write_now(lambda c: directory.list_on(c, '', at))
    fr2 = {r['number']: r for r in rows2 if r['account_id'] == 'face-acc'}
    assert fr2[fn]['state'] == '已满'
    # third acquire must be denied
    token3 = db.write_now(lambda c: pb.create_visitor_on(c, at))
    with pytest.raises(Denied, match='已满'):
        db.write_now(lambda c: directory.acquire_on(c, token3, fn, at, 8))


def test_faces_independent(db, at):
    """Face A 满不影响 face B 能进入。"""
    add_account(db, 'face-acc', at=at)
    _add_faces(db, 'face-acc', n=2, display_seats=3, real_seats=2)
    rows, _, _ = db.write_now(lambda c: directory.list_on(c, '', at))
    face_rows = sorted([r for r in rows if r['account_id'] == 'face-acc'], key=lambda r: r['number'])
    fn_a, fn_b = face_rows[0]['number'], face_rows[1]['number']
    # fill face A
    _occupy_face(db, at, fn_a, 'face-acc')
    _occupy_face(db, at, fn_a, 'face-acc')
    # face B should still be available
    token = db.write_now(lambda c: pb.create_visitor_on(c, at))
    lease = db.write_now(lambda c: directory.acquire_on(c, token, fn_b, at, 8))
    assert lease is not None
    assert lease.account_id == 'face-acc'


def test_no_faces_account_unchanged(db, at):
    """没有 faces 行的账号，行为与原来一致。"""
    add_account(db, 'plain-acc', at=at)
    db.write_now(directory.register_on)
    rows, _, usage = db.write_now(lambda c: directory.list_on(c, '', at))
    plain = [r for r in rows if r['account_id'] == 'plain-acc']
    assert len(plain) == 1
    r = plain[0]
    assert r['share'] == pb.SEATS_PER_ACCOUNT
    assert r['capacity'] == pb.SEATS_PER_ACCOUNT
    assert r['state'] == '可进入'
    assert usage['plus']['quota'] == pb.SEATS_PER_ACCOUNT
