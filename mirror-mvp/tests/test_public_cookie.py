"""Credential renewal is not lease activity or a fixed visitor usage limit."""
from mirror import seats


def test_public_credential_renews_only_after_authority_and_near_expiry():
    key = b'synthetic-key'
    now = 1_800_000_000
    cookie, _ = seats.issue_pass(key, 'account', 'pb-1', now + 30*86400,
                               now=now, binding_id='b-1', grant_id='test-grant')
    who = seats.read_pass(key, cookie, now=now)
    assert seats.renew_public_pass(key, cookie, who, now=now) is None
    renewed, age = seats.renew_public_pass(key, cookie, who, now=now + 29*86400)
    assert age == 30*86400
    assert seats.read_pass(key, renewed, now=now + 31*86400) == who
    assert seats.renew_public_pass(key, cookie, None, now=now + 29*86400) is None
    assert seats.renew_public_pass(key, cookie + 'x', who, now=now + 29*86400) is None
    assert seats.renew_public_pass(key, cookie, who, now=now + 30*86400) is None
    other = seats.Pass(account_id='account', seat='pb-2', binding_id='b-2', grant_id='other')
    assert seats.renew_public_pass(key, cookie, other, now=now + 29*86400) is None
