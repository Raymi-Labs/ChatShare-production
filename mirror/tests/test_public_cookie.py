"""A managed grant is never extended by browser activity."""
from mirror import seats


def test_signed_credential_keeps_expiry_even_when_read_repeatedly():
    key=b'synthetic-key'
    now=1_800_000_000
    cookie, age=seats.issue_pass(key,'account','pb-1',now+60,now=now,binding_id='b-1',grant_id='grant')
    assert age==60
    who=seats.read_pass(key,cookie,now=now)
    assert who is not None
    for elapsed in (1,30,59):
        assert seats.read_pass(key,cookie,now=now+elapsed)==who
    assert seats.read_pass(key,cookie,now=now+60) is None
    assert seats.read_pass(key,cookie,now=now+61) is None
    assert seats.read_pass(key,cookie+'x',now=now) is None
