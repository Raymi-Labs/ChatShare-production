from fastapi.testclient import TestClient
from mirror_control import admins, csrf
from mirror_control.web import build


def test_admin_csrf_origin_token_and_form(db):
    db.write_now(lambda c:admins.create_on(c,'operator','synthetic-password'))
    with TestClient(build(db,origin='https://control.test',mirror_origin='https://mirror.test',entry_key='internal'),base_url='https://control.test') as c:
        assert c.post('/admin/login',headers={'origin':'https://control.test'},data={'username':'operator','password':'synthetic-password'},follow_redirects=False).status_code==303
        page=c.get('/admin');expected=csrf.token_for(c.cookies['admin_sid'])
        assert 'name="csrf_token"' in page.text and expected in page.text
        for headers,data in [({},{}),({'origin':'https://sibling.test'},{'csrf_token':expected}),({'origin':'https://control.test'},{}),({'origin':'https://control.test'},{'csrf_token':'wrong'})]:
            assert c.post('/admin/logout',headers=headers,data=data).status_code==403
            assert c.get('/admin').status_code==200
        assert c.post('/admin/logout',headers={'origin':'https://control.test'},data={'csrf_token':expected},follow_redirects=False).status_code==303


def test_admin_login_refuses_sibling_origin(db):
    with TestClient(build(db,origin='https://control.test',mirror_origin='https://mirror.test',entry_key='internal'),base_url='https://control.test') as c:
        r=c.post('/admin/login',headers={'origin':'https://sibling.test'},data={'username':'any','password':'any'})
        assert r.status_code==403 and 'set-cookie' not in r.headers
