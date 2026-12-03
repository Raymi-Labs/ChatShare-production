import json

import pytest

from carpool import accounts, import_account
from carpool import chrome_imports as imports
from tests.conftest import add_account
from tests.test_slot_onboarding import seed_slot, verified


def test_legacy_entry_never_writes_or_activates(db, at):
    add_account(db, 'ce0373ce-fixture')
    db.write_now(lambda c: c.execute("UPDATE accounts SET status='paused'"))
    before = db.read_now(lambda c: dict(accounts.get_on(c, 'ce0373ce-fixture')))
    with pytest.raises(import_account.CredentialRejected, match='验证'):
        db.write_now(lambda c: import_account.put_record(c, {'account_id': 'ce0373ce-fixture', 'user_agent': 'synthetic'}, tier='pro', purpose='paid'))
    assert db.read_now(lambda c: dict(accounts.get_on(c, 'ce0373ce-fixture'))) == before
    assert db.read_now(lambda c: c.execute('SELECT MAX(version) FROM account_credentials').fetchone()[0]) == 1


def draft(db, at):
    slot = seed_slot(db, at)
    aid = 'ce0373ce-fixture'
    add_account(db, aid)
    db.write_now(lambda c: c.execute("UPDATE accounts SET status='paused',slot_id='',egress_id=NULL WHERE account_id=?", (aid,)))
    d = db.write_now(lambda c: imports.create_on(c, 'admin', 'sid', aid, 'plus', slot, True, at))
    verified(db, d, at, aid)
    return d, aid


def test_verified_import_preserves_pause_expiry_and_revisions(db, at):
    d, aid = draft(db, at)
    before = db.read_now(lambda c: dict(accounts.get_on(c, aid)))
    def expires(c):
        proof = json.loads(c.execute('SELECT verified_json FROM chrome_imports WHERE id=?', (d['id'],)).fetchone()[0])
        proof['cookie_expires'] = {'__Secure-next-auth.session-token': at + 1200, 'oai-did': at + 3600}
        c.execute('UPDATE chrome_imports SET verified_json=? WHERE id=?', (json.dumps(proof), d['id']))
    db.write_now(expires)
    db.write_now(lambda c: imports.commit_on(c, d['id'], 'admin', 'sid', True, at))
    after = db.read_now(lambda c: dict(accounts.get_on(c, aid)))
    assert after['status'] == 'paused'
    for key in ('revision', 'serving_revision', 'binding_revision'): assert after[key] == before[key] + 1
    credential = db.read_now(lambda c: dict(c.execute('SELECT * FROM account_credentials ORDER BY version DESC').fetchone()))
    assert credential['version'] == 2 and credential['binding_revision'] == after['binding_revision']
    assert json.loads(credential['cookie_expires']) == {'__Secure-next-auth.session-token': at + 1200, 'oai-did': at + 3600}
    assert after['slot_state'] == 'ready' and after['upstream_email'] and after['client_profile_source'] == 'linux-chrome'


@pytest.mark.parametrize('kind', ['expired', 'rebound', 'concurrent'])
def test_old_proof_fails_without_mutating_account(db, at, kind):
    d, aid = draft(db, at)
    def change(c):
        if kind == 'expired':
            proof = json.loads(c.execute('SELECT verified_json FROM chrome_imports').fetchone()[0])
            proof['cookie_expires'] = {'__Secure-next-auth.session-token': at}
            c.execute('UPDATE chrome_imports SET verified_json=?', (json.dumps(proof),))
        elif kind == 'rebound': c.execute('UPDATE accounts SET binding_revision=binding_revision+1')
        else: accounts.put_credentials_on(c, aid, session_token='synthetic-new')
    db.write_now(change)
    before = db.read_now(lambda c: dict(accounts.get_on(c, aid)))
    with pytest.raises(ValueError): db.write_now(lambda c: imports.commit_on(c, d['id'], 'admin', 'sid', True, at))
    assert db.read_now(lambda c: dict(accounts.get_on(c, aid))) == before


def test_profile_omission_cannot_create_unlisted_member(db, at):
    slot = seed_slot(db, at)
    db.write_now(lambda c: c.execute("UPDATE slot_snapshots SET pool_members='[]'"))
    with pytest.raises(ValueError, match='profile_member_required'):
        db.write_now(lambda c: imports.create_on(c, 'admin', 'sid', '', 'plus', slot, True, at))


def test_concurrent_commit_only_one_wins(db,at):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    d,aid=draft(db,at)
    barrier=Barrier(2)
    def submit():
        barrier.wait(timeout=5)
        try:
            db.write_now(lambda c:imports.commit_on(c,d['id'],'admin','sid',True,at))
            return True
        except ValueError:return False
    with ThreadPoolExecutor(max_workers=2) as pool:
        winners=list(pool.map(lambda _:submit(),range(2)))
    assert sorted(winners)==[False,True]
    assert db.read_now(lambda c:c.execute('SELECT MAX(version) FROM account_credentials WHERE account_id=?',(aid,)).fetchone()[0])==2
