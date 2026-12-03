import asyncio
import hashlib
import sys
from pathlib import Path

import pytest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from chatshare_site.db import Database
from chatshare_site.migration import import_verified
from chatshare_site.security import password_matches


class Mirror:
    def __init__(self):self.expiry=2000000000
    async def get_grant(self,gid):return dict(grant_id=gid,account_alias='original',tier='plus',pool_policy='shared_3',expires_at=self.expiry,retain_until=2000259200,released_at=None)
def row():
    salt=b'0123456789012345';hashed=hashlib.pbkdf2_hmac('sha256',b'legacy-password',salt,260000).hex()
    return dict(source_id='old-1',user_id='u1',email='a@example.test',password_hash=f'pbkdf2_sha256$260000${salt.hex()}${hashed}',verified_at=100,order_id='order1',price_cents=5900,paid_at=1997408000,tier='plus',pool_policy='shared_3',seat_limit=3,expires_at=2000000000,retain_until=2000259200,grant_id='g1',original_account_ref='original',bound_account_ref='original',ownership_verified=True,handoff_verified=True)
def test_dry_run_then_idempotent_apply_preserves_original_rights(tmp_path):
    db=Database(tmp_path/'db');mirror=Mirror();r=row()
    assert asyncio.run(import_verified(db,mirror,[r]))=={'checked':1,'new':1,'applied':False}
    assert db.query('SELECT * FROM users')==[]
    assert asyncio.run(import_verified(db,mirror,[r],apply=True))['new']==1
    assert asyncio.run(import_verified(db,mirror,[r],apply=True))['new']==0
    e=db.one('SELECT * FROM entitlements');assert e['pool_policy']=='shared_3' and e['expires_at']==r['expires_at']
    assert password_matches('legacy-password',db.one('SELECT * FROM users')['password_hash'])
    review=db.one('SELECT * FROM migration_rows WHERE source_id=?',('old-1',))
    assert review and review['account_ref']=='original' and review['state']=='verified'
    assert len(db.query('SELECT * FROM migration_rows'))==1
@pytest.mark.parametrize('change',[{'ownership_verified':False},{'handoff_verified':False},{'seat_limit':5},{'bound_account_ref':'new-account'}])
def test_unverified_or_changed_promises_rejected(tmp_path,change):
    r=row();r.update(change)
    with pytest.raises(ValueError):asyncio.run(import_verified(Database(tmp_path/'db'),Mirror(),[r],apply=True))
def test_shortened_mirror_rights_rejected(tmp_path):
    m=Mirror();m.expiry=1999999999
    with pytest.raises(ValueError):asyncio.run(import_verified(Database(tmp_path/'db'),m,[row()],apply=True))
