from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from chatshare_site import qa_bridge
from chatshare_site.config import Settings
from chatshare_site.web import create_app
from test_business_edges import env, post, register

PATH = '/api/acceptance/runtime-seat/enter'
TICKET = 'p'*43


def write_offer(path, **fields):
    path.write_text(json.dumps({'subject':'fixture','ticket':TICKET,'expires_at':130,**fields}))
    path.chmod(0o600)


def test_offer_one_use_with_concurrent_claims(tmp_path):
    path = tmp_path/'offer'
    write_offer(path)
    assert qa_bridge.consume_offer(path,'other',100) is None
    with ThreadPoolExecutor(8) as pool:
        replies = list(pool.map(lambda _: qa_bridge.consume_offer(path,'fixture',100),range(8)))
    assert replies.count(TICKET)==1
    assert not path.read_bytes()


@pytest.mark.parametrize('fields',[{'expires_at':100},{'expires_at':161},{'ticket':'wrong'},
                                 {'expires_at':True},{'origin':'https://wrong.test'}])
def test_offer_rejects_expired_bad_or_unexpected_fields(tmp_path,fields):
    path = tmp_path/'offer'
    write_offer(path,**fields)
    assert qa_bridge.consume_offer(path,'fixture',100) is None
    assert path.stat().st_size>0


def test_offer_fails_closed_for_symlink_and_permissive_file(tmp_path):
    path = tmp_path/'offer'
    write_offer(path)
    link = tmp_path/'link'
    link.symlink_to(path)
    assert qa_bridge.consume_offer(link,'fixture',100) is None
    path.chmod(0o644)
    assert qa_bridge.consume_offer(path,'fixture',100) is None


def test_cannot_configure_qa_offer_on_production():
    with pytest.raises(ValueError,match='only available'):
        Settings.load(dict(base_url='https://chatshare.tv',qa_seat_subject='fixture',
                           qa_seat_offer_file='/run/chatshare-qa/offer.json'))


def test_routes_disabled_by_default(env):
    c, mail, _ = env
    register(c,mail)
    token = c.get('/api/session').json()['csrf_token']
    assert c.post(PATH,headers={'x-csrf-token':token}).status_code==404


def test_authenticated_staging_http_claim_requires_session_csrf_origin_and_user(env,tmp_path,monkeypatch):
    _, mail, old_app = env
    from dataclasses import asdict
    settings = dict(asdict(old_app.state.settings),base_url=qa_bridge.STAGING,
                    qa_seat_subject='fixture',qa_seat_offer_file='/run/chatshare-qa/offer.json')
    app = create_app(settings,mirror=old_app.state.service.mirror,mailer=mail,clock=lambda:100)
    assert app is not None
    offer = tmp_path/'offer'
    monkeypatch.setattr(qa_bridge,'consume_offer',lambda path,uid,at:
                        consume(offer,uid,at))
    with TestClient(app,base_url=qa_bridge.STAGING) as client:
        def go(headers):
            return client.post(PATH,headers=headers,follow_redirects=False)
        def headers():
            return {'Origin':qa_bridge.STAGING,
                    'x-csrf-token':client.get('/api/session').json()['csrf_token']}
        assert go(headers()).status_code==401
        email = 'wy-fixture@example.test'
        post(client,'/api/auth/code',dict(email=email,purpose='register'))
        assert post(client,'/api/auth/register',dict(
            email=email,password='password123',code=mail.values[email,'register'])).status_code==200
        uid = client.get('/api/session').json()['user']['id']
        write_offer(offer,subject=uid)
        assert go(headers()).status_code==403
        object.__setattr__(app.state.settings,'qa_seat_subject',uid)
        assert client.get(PATH.replace('enter','status')).json()['wy_subject_confirmed']
        assert go({'Origin':qa_bridge.STAGING}).status_code==403
        assert go({**headers(),'Origin':'https://chatshare.tv'}).status_code==403
        reply = go(headers())
        assert reply.status_code==303
        assert reply.headers['location']==qa_bridge.RUNTIME+'/enter?t='+TICKET
        assert reply.headers['cache-control']=='no-store'
        assert reply.headers['referrer-policy']=='no-referrer'
        assert go(headers()).status_code==404


consume = qa_bridge.consume_offer
