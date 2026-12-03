import hashlib
import hmac
import re
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from fastapi.testclient import TestClient
sys.path.insert(0,str(Path(__file__).resolve().parents[2]/'tests/commercial_acceptance'))
from test_site_http import env, register


def test_public_signin_uses_existing_verified_account_without_subscription(env):
    make,settings,clock,_,mail=env
    assert not settings.get('public_signin_key')
    with TestClient(make()) as client:
        assert client.get('/public-signin?state='+'A'*43).status_code==404
    settings.update(public_signin_origin='https://public.test', public_signin_key='synthetic-public-signin-key-only-00000')
    state='A'*43
    next_path='/public-signin?state='+state
    with TestClient(make()) as client:
        r=client.get(next_path,follow_redirects=False)
        assert r.status_code==303
        assert parse_qs(urlsplit(r.headers['location']).query)=={'next':[next_path]}
        user=register(client,mail)
        r=client.get(next_path+'&redirect_uri=https://other.test/')
        assert r.status_code==200 and r.headers['cache-control']=='no-store'
        assert r.headers['referrer-policy']=='strict-origin'
        assert 'form-action \'self\' https://public.test' in r.headers['content-security-policy']
        assert 'action="https://public.test/auth/callback"' in r.text
        values=dict(re.findall(r'<input type="hidden" name="(state|subject|expires|signature)" value="([^"]+)">',r.text))
        expiry=str(clock()+120)
        expected=hmac.new(settings['public_signin_key'].encode(),
                          f'chatshare-public-signin:v1\nhttps://public.test\n{state}\n{user["id"]}\n{expiry}'.encode(),
                          hashlib.sha256).hexdigest()
        assert values==dict(state=state,subject=user['id'],expires=expiry,signature=expected)
        assert client.get('/api/entitlements').json()['entitlements']==[]
        assert client.get('/public-signin?state=bad').status_code==404
