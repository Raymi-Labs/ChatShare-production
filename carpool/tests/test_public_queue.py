"""Real SQLite queue protocol; synthetic mailboxes and injectable server clock."""
import asyncio

import pytest
from carpool.errors import Denied, SoldOut

from carpool import clock
from carpool import public_benefit as pb
from carpool import public_queue as q
from tests.conftest import add_public_account as add_account

KEY='synthetic-key'


def join(db,at,email='a@example.test',tier='plus',confirm=True):
    db.write_now(lambda c:q.request_on(c,email,tier,'source-'+email,KEY,at))
    id=db.read_now(lambda c:c.execute('SELECT id FROM pb_queue WHERE email=? AND tier=? ORDER BY rowid DESC',(email.lower(),tier)).fetchone()[0])
    if confirm: db.write_now(lambda c:q.confirm_on(c,id,at))
    return id


def visitor(db,at):
    return db.write_now(lambda c:pb.create_visitor_on(c,at))


def test_confirmation_dedup_scope_and_cancel(db,at):
    id=join(db,at,confirm=False)
    db.write_now(lambda c:q.reserve_on(c,at))
    assert db.read_now(lambda c:c.execute('SELECT state FROM pb_queue').fetchone()[0])=='pending'
    assert join(db,at,'A@EXAMPLE.TEST',confirm=False)==id
    token=q.capability(KEY,id,'confirm')
    assert q.verify(KEY,token,'confirm')==id
    for action in ('claim','cancel'):
        with pytest.raises(Denied): q.verify(KEY,token,action)
    db.write_now(lambda c:q.confirm_on(c,id,at))
    db.write_now(lambda c:q.confirm_on(c,id,at+1))
    db.write_now(lambda c:q.cancel_on(c,id,at))
    with pytest.raises(Denied):db.write_now(lambda c:q.confirm_on(c,id,at))


def test_fifo_holds_expire_through_real_reaper_without_overselling(db,at):
    with clock.frozen(at):
        add_account(db)
        people=[visitor(db,at) for _ in range(pb.SEATS_PER_ACCOUNT-1)]
        for token in people:db.write_now(lambda c:pb.acquire_on(c,token,'plus',at))
        first=join(db,at); second=join(db,at+1,'b@example.test')
        db.write_now(lambda c:q.reserve_on(c,at+1))
        assert db.read_now(lambda c:pb.capacity_on(c,at+1))['plus']['free']==0
        states=db.read_now(lambda c:dict(c.execute('SELECT id,state FROM pb_queue')))
        assert states=={first:'reserved',second:'waiting'}
        # This case tests expiration of a delivered notification, not unsent mail.
        db.write_now(lambda c:c.execute('UPDATE pb_queue SET mail_sent=?,expires_at=? WHERE id=?',(at+1,at+601,first)))
        new=visitor(db,at)
        with pytest.raises(SoldOut):db.write_now(lambda c:pb.acquire_on(c,new,'plus',at+600))
        db.write_now(lambda c:q.reserve_on(c,at+601))
        assert db.read_now(lambda c:dict(c.execute('SELECT id,state FROM pb_queue')))=={first:'expired',second:'reserved'}
        with pytest.raises(Denied):db.write_now(lambda c:q.claim_on(c,first,new,at+601))
        ticket=db.write_now(lambda c:q.claim_on(c,second,new,at+601))
        assert ticket
        assert db.read_now(lambda c:c.execute('SELECT count(*) FROM pb_leases WHERE released_at IS NULL').fetchone()[0])==pb.SEATS_PER_ACCOUNT
        with pytest.raises(Denied):db.write_now(lambda c:q.claim_on(c,second,new,at+601))


def test_claim_preserves_existing_browser_lease_and_never_recovers_email_history(db,at):
    with clock.frozen(at):
        add_account(db)
        old=visitor(db,at); held=db.write_now(lambda c:pb.acquire_on(c,old,'plus',at))
        db.write_now(lambda c:pb.claim_on(c,held.account_id,held.seat,'private-conv',held.binding_id,at))
        id=join(db,at);db.write_now(lambda c:q.reserve_on(c,at))
        db.write_now(lambda c:q.claim_on(c,id,old,at))
        assert db.read_now(lambda c:c.execute('SELECT count(*) FROM pb_leases').fetchone()[0])==1
        id=join(db,at+1);db.write_now(lambda c:q.reserve_on(c,at+1))
        other=visitor(db,at);db.write_now(lambda c:q.claim_on(c,id,other,at+1))
        # Same-account content is shared by an active seat, not recovered by email.
        assert db.read_now(lambda c:pb.resume_target_on(c,other,'private-conv'))['account_id']==held.account_id
        other_lease=db.read_now(lambda c:c.execute('SELECT lease_id FROM pb_leases WHERE visitor_hash=? AND released_at IS NULL',(pb._digest(other),)).fetchone()[0])
        db.write_now(lambda c:pb.release_on(c,other,other_lease,at+1))
        assert db.read_now(lambda c:pb.resume_target_on(c,other,'private-conv')) is None


async def test_claim_and_ordinary_entry_race_cannot_steal_hold(db,at):
    with clock.frozen(at):
        add_account(db)
        for _ in range(pb.SEATS_PER_ACCOUNT-1):
            who=visitor(db,at);db.write_now(lambda c:pb.acquire_on(c,who,'plus',at))
        id=join(db,at);db.write_now(lambda c:q.reserve_on(c,at))
        claimant,outsider=visitor(db,at),visitor(db,at)
        results=await asyncio.gather(db.run(lambda c:q.claim_on(c,id,claimant,at)),
            db.run(lambda c:pb.acquire_on(c,outsider,'plus',at)),return_exceptions=True)
        assert isinstance(results[0],str) and isinstance(results[1],SoldOut)
        assert db.read_now(lambda c:c.execute('SELECT count(*) FROM pb_leases WHERE released_at IS NULL').fetchone()[0])==pb.SEATS_PER_ACCOUNT


async def test_mail_retry_restart_dedup_tier_and_expiry(db,at):
    sent=[]
    async def send(*args,**kwargs):sent.append((args,kwargs))
    with clock.frozen(at):
        add_account(db,'plus');add_account(db,'pro','pro')
        id=join(db,at,confirm=False)
        async def failed(*args,**kwargs):raise OSError('synthetic')
        await q.tick(db,'https://public.test',KEY,failed)
        await q.tick(db,'https://public.test',KEY,send)
        assert sent==[]
    with clock.frozen(at+60):
        await q.tick(db,'https://public.test',KEY,send)
        await q.tick(db,'https://public.test',KEY,send)
        assert len(sent)==1 and '/queue#confirm/' in sent[0][0][2]
        assert sent[0][1]['message_id']
        db.write_now(lambda c:q.confirm_on(c,id,at+60))
        join(db,at+60,'p@example.test','pro')
        await q.tick(db,'https://public.test',KEY,send)
        await q.tick(db,'https://public.test',KEY,send)
        assert len(sent)==3
        cap = pb.SEATS_PER_ACCOUNT
        assert db.read_now(lambda c:pb.capacity_on(c,at+60))=={
            'free':{'total':0,'free':0},
            'plus':{'total':cap,'free':cap-1},
            'pro':{'total':cap,'free':cap-1}}
    with clock.frozen(at+660):
        await q.tick(db,'https://public.test',KEY,send)
        assert db.read_now(lambda c:pb.capacity_on(c,at+660))['pro']['free']==pb.SEATS_PER_ACCOUNT
        assert len(sent)==3


def test_unconfirmed_expiry_and_rate_limits(db,at):
    id=join(db,at,confirm=False)
    db.write_now(lambda c:q.reap_on(c,at+q.CONFIRM_TTL))
    with pytest.raises(Denied):db.write_now(lambda c:q.confirm_on(c,id,at+q.CONFIRM_TTL))
    for n in range(10):db.write_now(lambda c:q.request_on(c,f'x{n}@example.test','plus','shared',KEY,at))
    with pytest.raises(SoldOut):db.write_now(lambda c:q.request_on(c,'last@example.test','plus','shared',KEY,at))
    for email in ('a\r\nb@example.test','bad','a@localhost'):
        with pytest.raises(Denied):db.write_now(lambda c:q.request_on(c,email,'plus','x',KEY,at))


async def test_http_origin_no_get_mutation_no_mailbox_leak(db,at):
    from carpool.public_web import build
    from httpx import ASGITransport, AsyncClient
    app=build(db,origin='https://public.test',mirror_origin='https://mirror.test',entry_key=KEY,queue_enabled=True)
    async with AsyncClient(transport=ASGITransport(app=app),base_url='https://public.test') as client:
        assert (await client.post('/queue/join',json={'email':'a@example.test','tier':'plus'})).status_code==403
        response=await client.post('/queue/join',headers={'origin':'https://public.test'},json={'email':'a@example.test','tier':'plus'})
        assert response.status_code==403 and 'a@example.test' not in response.text
        assert '满员不排队' in (await client.get('/')).text
        assert (await client.get('/queue')).status_code==200
        assert db.read_now(lambda c:c.execute('SELECT count(*) FROM pb_queue').fetchone()[0])==0
        assert (await client.post('/queue/confirm',headers={'origin':'https://public.test'},json={'token':'bad'})).status_code==403

async def test_disabled_mail_cannot_claim_it_sent_a_message(db):
    from carpool.public_web import build
    from httpx import ASGITransport, AsyncClient
    app=build(db,origin='https://public.test',mirror_origin='https://mirror.test',entry_key=KEY,queue_enabled=False)
    async with AsyncClient(transport=ASGITransport(app=app),base_url='https://public.test') as client:
        assert '满员不排队' in (await client.get('/')).text
        r=await client.post('/queue/join',headers={'origin':'https://public.test'},json={'email':'a@example.test','tier':'plus'})
        assert r.status_code==403
        assert db.read_now(lambda c:c.execute('SELECT count(*) FROM pb_queue').fetchone()[0])==0


def test_mail_lock_and_retry_limit(db,at):
    join(db,at,confirm=False)
    for attempt in range(5):
        now=at+attempt*180
        assert db.write_now(lambda c:q.take_mail_on(c,now))
        assert db.write_now(lambda c:q.take_mail_on(c,now)) is None
    assert db.write_now(lambda c:q.take_mail_on(c,at+900)) is None

async def test_complete_http_mail_confirm_notify_claim_and_replay(db,at):
    from carpool.public_web import build
    from httpx import ASGITransport, AsyncClient
    letters=[]
    async def send(to,subject,body,**kw):letters.append(body)
    with clock.frozen(at):
        add_account(db)
        app=build(db,origin='https://public.test',mirror_origin='https://mirror.test',entry_key=KEY,queue_enabled=True)
        async with AsyncClient(transport=ASGITransport(app=app),base_url='https://public.test') as client:
            headers={'origin':'https://public.test'}
            # Previously issued valid capabilities cannot revive the retired queue.
            join(db,at,confirm=False)
            row=db.read_now(lambda c:c.execute('SELECT id FROM pb_queue').fetchone()[0])
            confirm=q.capability(KEY,row,'confirm')
            claim=q.capability(KEY,row,'claim')
            assert (await client.post('/queue/join',headers=headers,json={'email':'a@example.test','tier':'plus'})).status_code==403
            assert (await client.post('/queue/confirm',headers=headers,json={'token':confirm})).status_code==403
            await client.post('/identity',headers=headers)
            result=await client.post('/queue/claim',headers=headers,json={'token':claim})
            assert result.status_code==403 and 'redirect' not in result.json()
            assert (await client.post('/queue/claim',headers=headers,json={'token':claim})).status_code==403
            assert db.read_now(lambda c:c.execute('SELECT count(*) FROM users').fetchone()[0])==0
            assert db.read_now(lambda c:c.execute('SELECT count(*) FROM pb_leases WHERE released_at IS NULL').fetchone()[0])==0
            assert not letters

async def test_disabled_smtp_entry_does_not_allocate_unnotifiable_waiting_hold(db,at):
    from carpool.public_web import build
    from httpx import ASGITransport, AsyncClient
    with clock.frozen(at):
        add_account(db)
        join(db,at)
        app=build(db,origin='https://public.test',mirror_origin='https://mirror.test',entry_key=KEY,queue_enabled=False)
        async with AsyncClient(transport=ASGITransport(app=app),base_url='https://public.test') as client:
            h={'origin':'https://public.test'}
            await client.post('/identity',headers=h)
            await client.get('/')
            assert (await client.post('/enter/account/1',headers=h)).status_code==303
        assert db.read_now(lambda c:c.execute('SELECT state FROM pb_queue').fetchone()[0])=='waiting'
        assert db.read_now(lambda c:pb.capacity_on(c,at))['plus']['free']==pb.SEATS_PER_ACCOUNT-1


def test_release_images_declare_queue_schema_support():
    from pathlib import Path
    root=Path(__file__).resolve().parents[1]
    import re
    latest=max(int(path.name.split('_',1)[0]) for path in (root/'carpool/migrations').glob('*.sql'))
    assert latest >= 33  # Queue and feedback migrations must remain available.
    for path in (root/'Dockerfile',root/'deploy/chatshare-slot-worker/Dockerfile'):
        labels=dict(re.findall(r'chatshare\.(schema_min|schema_max)="(\d+)"',path.read_text()))
        assert int(labels['schema_min']) <= 29 <= latest <= int(labels['schema_max'])
        assert int(labels['schema_max']) == latest


@pytest.mark.parametrize('tier', ['plus', 'pro'])
def test_queue_waits_while_old_leases_drain(db, at, monkeypatch, tier):
    with clock.frozen(at):
        add_account(db, tier=tier)
        with monkeypatch.context() as old:
            old.setattr(pb, 'SEATS_PER_ACCOUNT', 10)
            people = [visitor(db, at) for _ in range(6)]
            leases = [db.write_now(lambda c: pb.acquire_on(c, t, tier, at)) for t in people]
        queued = join(db, at, tier=tier)
        # 6 个旧租约、当前上限 5：要一直等到占用低于上限，队列才拿得到座位。
        for i in range(6 - pb.SEATS_PER_ACCOUNT + 1):
            db.write_now(lambda c: q.reserve_on(c, at))
            assert db.read_now(lambda c: c.execute('SELECT state FROM pb_queue WHERE id=?', (queued,)).fetchone()[0]) == 'waiting'
            assert db.write_now(lambda c: pb.release_on(c, people[i], leases[i].lease_id, at))
        db.write_now(lambda c: q.reserve_on(c, at))
        assert db.read_now(lambda c: c.execute('SELECT state FROM pb_queue WHERE id=?', (queued,)).fetchone()[0]) == 'reserved'
        assert db.read_now(pb.capacity_on)[tier] == {'total': pb.SEATS_PER_ACCOUNT, 'free': 0}


async def test_exhausted_mail_retry_is_explicit_bounded_and_preserves_queue_id(db,at):
    id=join(db,at,confirm=False)
    async def failed(*args,**kwargs):raise OSError('synthetic')
    for i in range(5):
        with clock.frozen(at+60*i):await q.tick(db,'https://public.test',KEY,failed)
    assert db.read_now(lambda c:q.take_mail_on(c,at+400)) is None
    assert join(db,at+400,confirm=False)==id
    row=db.read_now(lambda c:dict(c.execute('SELECT * FROM pb_queue WHERE id=?',(id,)).fetchone()))
    assert row['mail_attempts']==0 and row['created_at']==at
    # Ordinary duplicate does not reset a healthy pending delivery or its lock.
    db.write_now(lambda c:q.take_mail_on(c,at+400))
    join(db,at+401,confirm=False)
    assert db.read_now(lambda c:c.execute('SELECT mail_attempts FROM pb_queue').fetchone()[0])==1
    # Even exhausted retries consume the existing daily email/global budgets.
    db.write_now(lambda c:c.execute('UPDATE pb_queue SET mail_attempts=5,mail_locked=0'))
    join(db,at+800,confirm=False)
    db.write_now(lambda c:c.execute('UPDATE pb_queue SET mail_attempts=5,mail_locked=0'))
    with pytest.raises(SoldOut):join(db,at+1200,confirm=False)


async def test_delayed_mail_starts_hold_after_acceptance(db,at):
    with clock.frozen(at):
        add_account(db)
        id=join(db,at)
        async def delayed(*args,**kwargs):clock.advance(700)
        await q.tick(db,'https://public.test',KEY,delayed)
        row=db.read_now(lambda c:dict(c.execute('SELECT * FROM pb_queue WHERE id=?',(id,)).fetchone()))
        assert row['mail_sent']==at+700 and row['expires_at']==at+1300
        db.write_now(lambda c:q.reap_on(c,at+1299))
        assert db.read_now(lambda c:c.execute('SELECT state FROM pb_queue').fetchone()[0])=='reserved'
        db.write_now(lambda c:q.reap_on(c,at+1300))
        assert db.read_now(lambda c:c.execute('SELECT state FROM pb_queue').fetchone()[0])=='expired'


async def test_undelivered_ready_mail_releases_capacity_without_losing_order(db,at):
    with clock.frozen(at):
        add_account(db)
        id=join(db,at)
        async def fail(*args,**kwargs):raise OSError('synthetic')
        for _ in range(5):
            await q.tick(db,'https://public.test',KEY,fail);clock.advance(60)
        row=db.read_now(lambda c:dict(c.execute('SELECT * FROM pb_queue WHERE id=?',(id,)).fetchone()))
        assert row['state']=='waiting' and row['account_id'] is None and row['mail_attempts']==5
        assert row['confirmed_at']==at and row['expires_at']==at+q.WAIT_TTL
        db.write_now(lambda c:q.reserve_on(c,clock.now()))
        assert db.read_now(lambda c:pb.capacity_on(c))['plus']['free']==pb.SEATS_PER_ACCOUNT
        join(db,clock.now(),confirm=False)
        async def delivered(*args,**kwargs):pass
        await q.tick(db,'https://public.test',KEY,delivered)
        assert db.read_now(lambda c:c.execute('SELECT state FROM pb_queue').fetchone()[0])=='reserved'


async def test_cancel_during_delivery_cannot_resurrect_reservation(db,at):
    with clock.frozen(at):
        add_account(db);id=join(db,at)
        async def cancel(*args,**kwargs):db.write_now(lambda c:q.cancel_on(c,id,at))
        await q.tick(db,'https://public.test',KEY,cancel)
        assert db.read_now(lambda c:c.execute('SELECT state FROM pb_queue').fetchone()[0])=='cancelled'


def test_failed_ready_retry_waits_for_capacity_before_sending(db,at):
    with clock.frozen(at):
        add_account(db);id=join(db,at)
        db.write_now(lambda c:q.reserve_on(c,at))
        db.write_now(lambda c:c.execute("UPDATE pb_queue SET state='waiting',account_id=NULL,mail_attempts=5 WHERE id=?",(id,)))
        for _ in range(pb.SEATS_PER_ACCOUNT):
            who=visitor(db,at);db.write_now(lambda c:pb.acquire_on(c,who,'plus',at))
        join(db,at+1,confirm=False)
        db.write_now(lambda c:q.reserve_on(c,at+1))
        assert db.read_now(lambda c:q.take_mail_on(c,at+1)) is None
        assert db.read_now(lambda c:c.execute('SELECT state FROM pb_queue').fetchone()[0])=='waiting'
