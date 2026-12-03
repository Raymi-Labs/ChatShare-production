"""T6 / FB-B42A: each history entry shows its Beijing date.

Kept apart from the T1/T2 tests so this change can merge on its own.
"""
from carpool.public_web import build
from httpx import ASGITransport, AsyncClient

from carpool import clock
from carpool import public_benefit as pb
from tests.conftest import add_public_account as add_account


def used(db, token, at, account, content):
    lease = db.write_now(lambda c: pb.acquire_on(c, token, 'plus', at, account_id=account, queue_enabled=False))
    db.write_now(lambda c: pb.claim_on(c, account, lease.seat, content, lease.binding_id, at))
    db.write_now(lambda c: pb.release_on(c, token, lease.lease_id, at))
    return lease


async def test_history_entries_show_beijing_date(db, at):
    """'能否将历史聊天对话的内容记录附带上具体的时间（年月日即可）'."""
    with clock.frozen(at):
        add_account(db, 'a', at=at)
        app = build(db, origin='https://public.test', mirror_origin='https://mirror.test', entry_key='synthetic-key')
        async with AsyncClient(transport=ASGITransport(app=app), base_url='https://public.test') as c:
            await c.post('/identity', headers={'origin': 'https://public.test'})
            token = c.cookies[pb.COOKIE]
            used(db, token, at, 'a', 'conv-dated')
            db.write_now(lambda conn: conn.execute(
                "INSERT INTO pb_conversation_titles(account_id,content_id,title,activity_at) VALUES ('a','conv-dated','论文提纲',?)",
                (at + 16 * 3600,)))
            page = (await c.get('/')).text
            # at = 2026-01-01 00:00 UTC; +16h is 2026-01-02 00:00 in Beijing.
            # The local directory no longer publishes titles or dates. Upstream
            # conversation data remains intact for in-account history.
            assert '论文提纲' not in page and '继续对话' not in page
            assert '01 · 风清扬' in page
            assert db.read_now(lambda conn:conn.execute('SELECT title FROM pb_conversation_titles').fetchone()[0]) == '论文提纲'
