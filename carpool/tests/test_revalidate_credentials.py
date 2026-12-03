"""Recovery appends a fenced credential version, never moves an account."""
import importlib.util
import json
from pathlib import Path

import pytest

from carpool import accounts
from tests.conftest import add_account

spec = importlib.util.spec_from_file_location('revalidate', Path(__file__).parents[1] / 'deploy/public-slots/revalidate_credentials.py')
recovery = importlib.util.module_from_spec(spec)
spec.loader.exec_module(recovery)


@pytest.fixture
def captured(db):
    add_account(db, 'pro-recovery', tier='pro')
    db.write_now(lambda c: c.execute("UPDATE accounts SET client_egress_id=egress_id WHERE account_id='pro-recovery'"))
    return db.read_now(lambda c: recovery.snapshot(c, 'pro-recovery'))


def proof_for(captured):
    return {'identity': {'account_id': 'pro-recovery', 'plan': 'pro', 'email': 'test@example.com'},
            'profile': json.loads(captured['account']['client_profile']),
            'exit_ip': captured['route']['exit_ip'],
            'jar': {'__Secure-next-auth.session-token': 'synthetic-refreshed'}, 'cookie_expires': {}}


def apply(db, captured, proof):
    return db.write_now(lambda c: recovery.commit_on(c, captured, proof,
        captured['credential']['version'], captured['account']['binding_revision'], 1900000000))


def test_append_preserves_account_old_credentials_and_history(db, captured):
    before = db.read_now(lambda c: {t: [tuple(r) for r in c.execute('SELECT * FROM '+t)]
                                  for t in ('accounts', 'pb_leases', 'pb_tasks', 'account_credentials')})
    assert apply(db, captured, proof_for(captured)) == 2
    after = db.read_now(lambda c: {t: [tuple(r) for r in c.execute('SELECT * FROM '+t)] for t in before})
    for table in ('accounts', 'pb_leases', 'pb_tasks'):
        assert before[table] == after[table]
    assert after['account_credentials'][:-1] == before['account_credentials']
    assert db.read_now(lambda c: c.execute("SELECT COUNT(*) FROM audit_events WHERE action='public.credentials.revalidate'").fetchone()[0]) == 1


@pytest.mark.parametrize('mutation', [
    "UPDATE accounts SET binding_revision=binding_revision+1 WHERE account_id='pro-recovery'",
    "UPDATE accounts SET serving_revision=serving_revision+1 WHERE account_id='pro-recovery'",
    "UPDATE egress SET url='socks5h://changed.test:1080'",
    "UPDATE accounts SET status='paused' WHERE account_id='pro-recovery'",
])
def test_rejects_concurrent_changes(db, captured, mutation):
    db.write_now(lambda c: c.execute(mutation))
    with pytest.raises(recovery.Refused):
        apply(db, captured, proof_for(captured))
    assert db.read_now(lambda c: c.execute('SELECT COUNT(*) FROM account_credentials').fetchone()[0]) == 1


def test_rejects_new_credential_version(db, captured):
    db.write_now(lambda c: accounts.put_credentials_on(c, 'pro-recovery', session_token='synthetic-newer'))
    with pytest.raises(recovery.Refused, match='facts_changed'):
        apply(db, captured, proof_for(captured))


@pytest.mark.parametrize('key,value', [('account_id', 'other'), ('plan', 'plus')])
def test_rejects_wrong_identity(db, captured, key, value):
    proof = proof_for(captured)
    proof['identity'][key] = value
    with pytest.raises(recovery.Refused, match='proof_mismatch'):
        apply(db, captured, proof)


def test_operator_version_fence(db, captured):
    with pytest.raises(recovery.Refused, match='reviewed_fence_mismatch'):
        db.write_now(lambda c: recovery.commit_on(c, captured, proof_for(captured), 0, 0, 1))


def test_backup_exclusive_private(db, captured, tmp_path):
    dest = tmp_path / 'before.sqlite3'
    db.read_now(lambda c: recovery.backup(c, dest))
    assert dest.stat().st_mode & 0o777 == 0o600
    with pytest.raises(FileExistsError):
        db.read_now(lambda c: recovery.backup(c, dest))


async def test_verification_uses_same_identity_route_profile_and_source_chunks(db, captured, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / 'mirror-mvp'))
    captured['credential']['session_token'] = ''
    captured['credential']['jar'] = json.dumps({'__Secure-next-auth.session-token.0': 'synthetic-a',
                                              '__Secure-next-auth.session-token.1': 'synthetic-b'})
    captured['credential']['cookie_expires'] = '{"__Secure-next-auth.session-token.0": 2000000000}'
    async def validator(bundle, profile, jar, proxy, aid, tier, exit_ip, **kwargs):
        assert bundle == {}
        assert aid == 'pro-recovery' and tier == 'pro'
        assert proxy == captured['route']['url'] and exit_ip == captured['route']['exit_ip']
        assert profile == json.loads(captured['account']['client_profile'])
        assert jar['__Secure-next-auth.session-token.1'] == 'synthetic-b'
        assert jar.expires['__Secure-next-auth.session-token.0'] == 2000000000
        assert kwargs == {'expected_email': captured['account']['upstream_email']}
        raise ValueError('synthetic validation failure')
    with pytest.raises(ValueError):
        await recovery.verify(captured, validator)
    assert db.read_now(lambda c: c.execute('SELECT COUNT(*) FROM account_credentials').fetchone()[0]) == 1
