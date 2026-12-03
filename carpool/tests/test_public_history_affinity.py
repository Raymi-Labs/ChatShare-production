"""Anonymous history continuity: persistent ownership, bounded affinity, safe UI."""
from concurrent.futures import ThreadPoolExecutor

from httpx import ASGITransport, AsyncClient

from carpool import clock
from carpool import public_benefit as pb
from tests.conftest import add_public_account as add_account


def visitor(db, at):
    return db.write_now(lambda c: pb.create_visitor_on(c, at))


def acquire(db, token, at, account=''):
    return db.write_now(lambda c: pb.acquire_on(c, token, 'plus', at,
        account_id=account, queue_enabled=False))


def used(db, token, at, account, content):
    lease = acquire(db, token, at, account)
    db.write_now(lambda c: pb.claim_on(c, account, lease.seat, content, lease.binding_id, at))
    db.write_now(lambda c: pb.release_on(c, token, lease.lease_id, at))
    return lease


def test_recent_history_beats_new_account_then_falls_back_to_earlier(db, at):
    with clock.frozen(at):
        for aid in ('a-new', 'b-earlier', 'c-recent'):
            add_account(db, aid, at=at)
        who = visitor(db, at)
        earlier = used(db, who, at, 'b-earlier', 'earlier')
        recent = used(db, who, at+10, 'c-recent', 'recent')
        lease = acquire(db, who, at+20)
        assert lease.account_id == 'c-recent'
        assert lease.owner_id == recent.owner_id
        db.write_now(lambda c: pb.release_on(c, who, lease.lease_id, at+20))
        for _ in range(pb.SEATS_PER_ACCOUNT):
            acquire(db, visitor(db, at), at+20, 'c-recent')
        lease = acquire(db, who, at+21)
        assert (lease.account_id, lease.owner_id) == ('b-earlier', earlier.owner_id)


def test_affinity_returns_home_with_any_free_seat_but_respects_processing_headroom(db, at):
    """T2: the old `minimum + 1` occupancy band sent 34 of 79 residual moves
    (10-31..11-02) away from a home account that still had a free seat. A
    familiar account with a free seat is now preferred regardless of how full
    the others are; processing headroom still comes first."""
    with clock.frozen(at):
        for aid in ('a-new', 'z-history'):
            add_account(db, aid, at=at)
        who = visitor(db, at)
        used(db, who, at, 'z-history', 'history')
        other = acquire(db, visitor(db, at), at, 'z-history')
        lease = acquire(db, who, at+1)
        assert lease.account_id == 'z-history'
        db.write_now(lambda c: pb.release_on(c, who, lease.lease_id, at+1))
        acquire(db, visitor(db, at), at, 'z-history')
        lease = acquire(db, who, at+2)
        assert lease.account_id == 'z-history'  # 2 vs 0 occupied: still home, one seat free
        assert lease.switched == ''
        db.write_now(lambda c: pb.release_on(c, who, lease.lease_id, at+2))
        db.write_now(lambda c: c.execute("UPDATE pb_leases SET released_at=? WHERE account_id='z-history' AND lease_id<>?", (at+2, other.lease_id)))
        for n in range(pb.DEFAULT_ACCOUNT_LIMIT):
            db.write_now(lambda c: pb.start_task_on(c, other.lease_id, f'busy-{n}', 'chat', at))
        moved = acquire(db, who, at+3)
        assert moved.account_id == 'a-new' and moved.switched == 'busy'


def test_unconsumed_entry_does_not_create_history_priority(db, at):
    with clock.frozen(at):
        add_account(db, 'z-unvisited', at=at)
        who = visitor(db, at)
        lease = acquire(db, who, at)
        db.write_now(lambda c: pb.issue_on(c, who, lease.lease_id, at))
        db.write_now(lambda c: pb.release_on(c, who, lease.lease_id, at))
        add_account(db, 'a-new', at=at)
        assert acquire(db, who, at+1).account_id == 'a-new'


def test_consumed_entry_without_chat_is_a_valid_affinity(db, at):
    with clock.frozen(at):
        add_account(db, 'z-used', at=at)
        who = visitor(db, at)
        lease = acquire(db, who, at)
        ticket = db.write_now(lambda c: pb.issue_on(c, who, lease.lease_id, at))
        db.write_now(lambda c: pb.consume_on(c, ticket, at))
        db.write_now(lambda c: pb.release_on(c, who, lease.lease_id, at))
        add_account(db, 'a-new', at=at)
        assert acquire(db, who, at+1).account_id == 'z-used'


async def test_owned_history_survives_release_and_titles_are_scoped(db, at):
    from carpool.public_web import build
    with clock.frozen(at):
        for aid in ('old', 'new'):
            add_account(db, aid, at=at)
        app = build(db, origin='https://public.test', mirror_origin='https://mirror.test',
                    entry_key='test-key', queue_enabled=False)
        async with AsyncClient(transport=ASGITransport(app=app), base_url='https://public.test') as client:
            headers = {'origin': 'https://public.test'}
            await client.post('/identity', headers=headers)
            token = client.cookies[pb.COOKIE]
            old = used(db, token, at, 'old', 'old-chat')
            new = used(db, token, at+10, 'new', 'new-chat')
            used(db, visitor(db, at), at, 'old', 'foreign-chat')
            # Ownership alone also tracks files; title messages must not claim content.
            lease = acquire(db, token, at+20, 'new')
            db.write_now(lambda c: pb.claim_on(c, 'new', lease.seat, 'file-upload', lease.binding_id, at))
            for item in (old, new):
                payload = dict(account_id=item.account_id, seat=item.seat,
                               binding_id=item.binding_id,
                               titles={f'{item.account_id}-chat': '<script>test</script>'})
                assert (await client.post('/internal/conversations/titles', json=payload)).status_code == 403
                r = await client.post('/internal/conversations/titles', json=payload,
                                      headers={'x-carpool-key':'test-key'})
                assert r.json() == {'updated':0}
            r = await client.post('/internal/conversations/titles', json=dict(
                account_id='old', seat=old.seat, binding_id=old.binding_id,
                titles={'foreign-chat':'SHARED ACCOUNT TITLE', 'not-owned':'FORGED'}),
                headers={'x-carpool-key':'test-key'})
            assert r.json() == {'updated':0}
            page = (await client.get('/')).text
            assert '/resume/old-chat' not in page and '/resume/new-chat' not in page
            assert '/resume/foreign-chat' not in page and '/resume/file-upload' not in page
            assert '<script>test</script>' not in page and '&lt;script&gt;test&lt;/script&gt;' not in page
            response = await client.post('/resume/old-chat', headers=headers)
            assert 'm=choose' in response.headers['location']
            assert db.read_now(lambda c:c.execute('SELECT count(*) FROM pb_conversation_titles').fetchone()[0]) == 0
        async with AsyncClient(transport=ASGITransport(app=app), base_url='https://public.test') as other:
            assert '/resume/old-chat' not in (await other.get('/')).text


def test_task_reference_lists_conversation_not_file_without_title(db, at):
    with clock.frozen(at):
        add_account(db, 'a', at=at)
        who = visitor(db, at)
        lease = acquire(db, who, at)
        for cid in ('actual-chat', 'file-upload'):
            db.write_now(lambda c: pb.claim_on(c, 'a', lease.seat, cid, lease.binding_id, at))
        db.write_now(lambda c: pb.start_task_on(c, lease.lease_id, 'chat-task', 'chat', at))
        db.write_now(lambda c: pb.observe_chat_on(c, lease.lease_id, 'chat-task', 'actual-chat', 'msg'))
        history = db.read_now(lambda c: pb.history_on(c, who))
        assert history['items'] == [] and history['total'] == 0
        task = db.read_now(lambda c:dict(c.execute('SELECT * FROM pb_tasks WHERE task_id=?',('chat-task',)).fetchone()))
        assert task['conversation_id'] == 'actual-chat' and task['message_id'] == 'msg'


def test_history_cannot_bypass_health_or_tier(db, at):
    with clock.frozen(at):
        for aid in ('a-new', 'b-older', 'z-recent'):
            add_account(db, aid, at=at)
        who = visitor(db, at)
        used(db, who, at, 'b-older', 'old')
        used(db, who, at+1, 'z-recent', 'recent')
        db.write_now(lambda c: c.execute("UPDATE accounts SET status='paused' WHERE account_id='z-recent'"))
        assert acquire(db, who, at+2).account_id == 'b-older'
        lease = acquire(db, who, at+2)
        db.write_now(lambda c: pb.release_on(c, who, lease.lease_id, at+2))
        db.write_now(lambda c: c.execute("UPDATE accounts SET tier='pro' WHERE account_id='b-older'"))
        assert acquire(db, who, at+3).account_id == 'a-new'


def test_concurrent_returning_entries_reuse_one_lease_without_overselling(db, at):
    with clock.frozen(at):
        add_account(db, 'a-new', at=at)
        add_account(db, 'z-familiar', at=at)
        who = visitor(db, at)
        used(db, who, at, 'z-familiar', 'chat')
        with ThreadPoolExecutor(max_workers=8) as workers:
            leases = list(workers.map(lambda _: acquire(db, who, at+1), range(24)))
        assert len(set(l.lease_id for l in leases)) == 1
        assert all(l.account_id == 'z-familiar' for l in leases)
        assert db.read_now(lambda c: c.execute('SELECT COUNT(*) FROM pb_leases WHERE released_at IS NULL').fetchone()[0]) == 1


def test_history_pagination_is_complete_and_deterministic(db, at):
    from carpool.public_history import titles_on
    with clock.frozen(at):
        add_account(db, 'a', at=at)
        who = visitor(db, at)
        lease = acquire(db, who, at)
        for n in range(65):
            db.write_now(lambda c: pb.claim_on(c, 'a', lease.seat, f'chat-{n:02}', lease.binding_id, at+n))
        db.write_now(lambda c: titles_on(c, 'a', lease.seat, lease.binding_id,
                                       {f'chat-{n:02}':f'Chat {n}' for n in range(65)}, at))
        pages = [db.read_now(lambda c: pb.history_on(c, who, page)) for page in range(1,4)]
        ids = [r['content_id'] for page in pages for r in page['items']]
        assert len(ids) == len(set(ids)) == 65
        assert ids[0] == 'chat-64' and ids[-1] == 'chat-00'
        assert all(page['total']==65 and page['pages']==3 for page in pages)


def test_migration_backfills_only_owned_conversations_and_old_reader_still_works(db, at):
    with clock.frozen(at):
        add_account(db, 'a', at=at)
        who = visitor(db, at)
        lease = acquire(db, who, at)
        for cid in ('chat', 'file'):
            db.write_now(lambda c: pb.claim_on(c, 'a', lease.seat, cid, lease.binding_id, at))
        db.write_now(lambda c: pb.start_task_on(c, lease.lease_id, 't', 'chat', at))
        db.write_now(lambda c: pb.observe_chat_on(c, lease.lease_id, 't', 'chat', 'msg'))
        def old_state(c):
            c.execute('DROP TABLE pb_conversation_titles')
            for index in ('pb_content_owner','pb_leases_visitor_history','pb_tickets_lease_history'):
                c.execute('DROP INDEX '+index)
            c.execute('DELETE FROM schema_migrations WHERE version=35')
        db.write_now(old_state)
        db.migrate()
        assert [r['content_id'] for r in db.read_now(lambda c: pb.history_on(c, who))['items']] == ['chat']
        before = db.read_now(lambda c: pb.snapshot_on(c, 'a'))
        assert before['owned']['chat'] == f'{lease.seat}@{lease.binding_id}'
        db.migrate()
        assert db.read_now(lambda c: pb.snapshot_on(c, 'a')) == before
