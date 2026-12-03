import pytest

from carpool import accounts
from carpool import export_validation as validation
from tests.test_slot_worker import CONFIG, _egress, _job, _payload, worker


@pytest.mark.parametrize('change',['missing','wrong','live_mismatch','missing_live'])
def test_unverified_export_never_writes_credentials_or_ready(db,monkeypatch,change):
    job=_job(db); payload=_payload(); egress=_egress(db)
    # The fixture seeds a verified slot; start from unverified so the assertion
    # below measures what a rejected export does, not what the fixture pre-set.
    db.write_now(lambda c:c.execute("UPDATE accounts SET slot_state='unverified' WHERE account_id='acc-1'"))
    actual={'account_id':'acc-1','user_id':'user-fixture'}
    if change=='missing': payload.pop('upstream_identity')
    if change=='wrong': payload['account_id']='other'
    if change=='live_mismatch': actual['account_id']='other'
    if change=='missing_live': actual={}
    monkeypatch.setattr(validation,'session_identity',lambda *args:actual)
    with pytest.raises(RuntimeError): worker.apply_export(db,CONFIG,job,payload,egress,'UTC')
    assert db.read_now(lambda c:c.execute('SELECT count(*) FROM account_credentials').fetchone()[0])==0
    assert db.read_now(lambda c:accounts.get_on(c,'acc-1'))['slot_state']!='ready'


@pytest.mark.parametrize('extra',[{'path':'/private'},{'domain':'foreign.test'}, {'expires':1},
    {'partitionKey':'https://chatgpt.com'}, {'partitioned':False}, {'expires':float('nan')}])
def test_unsupported_cookie_scopes_are_rejected_before_flattening(extra):
    payload=_payload(); payload['cookies'][0].update(extra)
    with pytest.raises(RuntimeError): validation.validate_cookies(payload)


@pytest.mark.parametrize('reverse',[True,False])
def test_duplicate_cookie_identity_is_order_independent(reverse):
    payload=_payload(); payload['cookies'].append({**payload['cookies'][0],'domain':'chatgpt.com'})
    if reverse: payload['cookies'].reverse()
    with pytest.raises(RuntimeError): validation.validate_cookies(payload)


def test_legacy_schema_quarantined():
    payload=_payload(); payload.pop('schema_version')
    with pytest.raises(RuntimeError): validation.validate_cookies(payload)


def test_identity_probe_does_not_put_cookies_in_arguments(monkeypatch):
    from types import SimpleNamespace
    def run(args,**kw):
        assert 'synthetic-secret' not in repr(args)
        assert 'synthetic-secret' in kw['input']
        return SimpleNamespace(returncode=0,stdout='{"account":{"id":"a"},"user":{"id":"u"}}')
    monkeypatch.setattr(validation.subprocess,'run',run)
    assert validation.session_identity({'cookie':'synthetic-secret'},'ua','socks5h://local')=={'account_id':'a','user_id':'u'}


def test_google_ui_state_is_not_forwarded_as_authentication_cookie():
    payload = _payload()
    baseline = validation.validate_cookies(payload)
    payload['cookies'].append(dict(name='g_state', value='{"i_l":0}',
        domain='.chatgpt.com', path='/', expires=-1))
    actual = validation.validate_cookies(payload)
    assert actual == baseline
    assert actual.expires == baseline.expires
    assert 'g_state' not in actual
    assert payload['cookies'][-1]['value'] == '{"i_l":0}'


@pytest.mark.parametrize('name', [validation.SESSION, 'oai-did', 'other'])
def test_ui_cookie_exclusion_does_not_relax_other_cookie_syntax(name):
    payload = _payload()
    payload['cookies'].append(dict(name=name, value='{"invalid":true}',
        domain='.chatgpt.com', path='/', expires=-1))
    with pytest.raises(RuntimeError, match='invalid cookie syntax'):
        validation.validate_cookies(payload)
