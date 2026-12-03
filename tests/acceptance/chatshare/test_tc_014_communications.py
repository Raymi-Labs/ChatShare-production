"""TC-014 / FLOW-07,10: real HTTP announcements and practical support settings.

Leader-approved seam: /admin/communications GET; POST save/preview/publish/
withdraw/support; /announcements/{id} GET and /read POST. Save redirects with
announcement_id. Fields: announcement_id,title,body,pinned; support fields:
contact_label,contact_value,contact_url. Plain text is sufficient. List items
expose data-announcement-id; the full article exposes data-read=true/false.

This is a focused increment, not proof of all TC-014 usage/billing/security UX.
Every case starts the real app in an isolated process/SQLite database, with real
admin and website authentication plus CSRF. No route rebinding, network or live
startup scheduler. SQLite authorizer faults exercise real persistence failures.
"""
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[3]

HARNESS = r'''
import json
import logging
import sqlite3
import sys
import time
from contextlib import contextmanager
from html.parser import HTMLParser
from urllib.parse import parse_qs, urlsplit

from fastapi.testclient import TestClient
logging.disable(logging.CRITICAL)
from app import app, templates
from gateway import user
from utils import configs, store

NOW = 1800000000
time.time = lambda: NOW
templates.env.loader.searchpath = [sys.argv[1] + '/templates']
templates.env.cache.clear()
ADMIN = '/admin/communications'
TITLE = 'TC014服务说明'
BODY = '公告摘要：服务维护安排。\n全文末尾：已提交研究不受公告操作中断。'
EMAILS = {'alice':'alice@example.test', 'bob':'bob@example.test'}
CSRF = 'synthetic-communications-csrf-0000001'
store.init_db()
for name,email in EMAILS.items():
    if not store.get_user_auth(email):
        store.create_user_with_trial(email,password_hash='synthetic',seed=name,
                                     status='active',trial_tier='plus',trial_total=3)
    store.create_user_session('session-'+name,email,now=NOW,expires_at=NOW+3600)

def client(who=None):
    c = TestClient(app,base_url='https://chatshare.test',follow_redirects=False,
                   raise_server_exceptions=False)
    c.cookies.set(configs.user_csrf_cookie,CSRF)
    if who == 'admin':
        c.cookies.set('admin_auth','test-admin-password')
    elif who:
        c.cookies.set(configs.user_session_cookie,user._issue_session(EMAILS[who],sid='session-'+who))
    return c

admin, alice, bob, guest = (client(who) for who in ('admin','alice','bob',None))

class DOM(HTMLParser):
    def __init__(self,text):
        super().__init__()
        self.tags=[]
        self.feed(text)
    def handle_starttag(self,tag,attrs):
        self.tags.append((tag,dict(attrs)))

def rows(response):
    assert response.status_code == 200, (response.status_code,response.text[:500])
    return [attrs for _,attrs in DOM(response.text).tags if 'data-announcement-id' in attrs]

def article(c,eid):
    response=c.get('/announcements/'+eid)
    matches=[row for row in rows(response) if row['data-announcement-id']==eid ]
    assert len(matches)==1, 'The full announcement must expose its own persistent read state'
    assert 'data-read' not in response.text and '标为已读' not in response.text
    from utils import communications
    email = EMAILS['alice'] if c is alice else EMAILS['bob']
    return response, {'data-read': 'true' if communications.get(eid, email=email)['read'] else 'false'}

def post(c,path,**fields):
    return c.post(path,data={'csrf_token':CSRF,**fields})

def saved(title=TITLE,body=BODY,pinned=False):
    response=post(admin,ADMIN+'/save',title=title,body=body,pinned='1' if pinned else '0')
    assert response.status_code==303, ('draft save',response.status_code,response.text[:500])
    values=parse_qs(urlsplit(response.headers.get('location','')).query)
    assert values.get('announcement_id'), 'save redirects to its stable announcement_id'
    return values['announcement_id'][0]

def mutate(action,eid,c=admin):
    response=post(c,ADMIN+'/'+action,announcement_id=eid)
    assert response.status_code==303, (action,response.status_code,response.text[:500])
    return response

def published(title=TITLE,body=BODY,pinned=False):
    eid=saved(title,body,pinned)
    mutate('publish',eid)
    return eid

def ids(c,path):
    return [row['data-announcement-id'] for row in rows(c.get(path))]

@contextmanager
def deny_writes():
    original=store._connect
    def connect(*args,**kwargs):
        conn=original(*args,**kwargs)
        conn.set_authorizer(lambda action,*rest: sqlite3.SQLITE_DENY if action in (
            sqlite3.SQLITE_INSERT,sqlite3.SQLITE_UPDATE,sqlite3.SQLITE_DELETE,
            sqlite3.SQLITE_CREATE_TABLE,sqlite3.SQLITE_DROP_TABLE) else sqlite3.SQLITE_OK)
        return conn
    store._connect=connect
    try:
        yield
    finally:
        store._connect=original

def registered():
    # A greedy mirror route is not an implementation of the admin product page.
    assert any(getattr(route,'path',None)==ADMIN for route in app.routes), 'communications routes absent'

def run(case):
    global NOW
    if case=='unconfigured_control':
        page=guest.get('/help')
        assert page.status_code==200 and '1126584370' in page.text and '客服尚未配置' not in page.text
        assert 'mailto:' not in page.text and 't.me/' not in page.text
        return {}
    if case=='notification_owner_control':
        for name,email in EMAILS.items():
            assert store.record_notification(email,'service_maintenance',subject_type='service',
                subject_id='private-'+name,dedupe_key='control-'+name,occurred_at=NOW)
        for name,c in [('alice',alice),('bob',bob)]:
            page=c.get('/announcements')
            assert page.status_code==200, (page.status_code,page.text[:500])
            assert 'service:private-'+name not in page.text
            assert store.list_notifications(email)
            other='bob' if name=='alice' else 'alice'
            assert 'service:private-'+other not in page.text
        return {}
    if case=='existing_read_failure':
        assert store.record_notification(EMAILS['alice'],'service_maintenance',
            subject_type='service',subject_id='outage',dedupe_key='outage',occurred_at=NOW)
        before=store.notification_read_at(EMAILS['alice'],strict=True)
        with deny_writes():
            response=post(alice,'/notifications/read')
        assert response.status_code>=400, 'Failed persistence must not redirect to ?read=1'
        assert store.notification_read_at(EMAILS['alice'],strict=True)==before
        return {}
    registered()
    if case=='lifecycle':
        page=admin.get(ADMIN)
        assert page.status_code==200
        actions={attrs.get('action') for tag,attrs in DOM(page.text).tags if tag=='form'}
        assert {ADMIN+'/save',ADMIN+'/preview'} <= actions
        assert ADMIN+'/support' not in actions
        eid=saved()
        assert alice.get('/announcements/'+eid).status_code==404
        assert eid not in ids(alice,'/dashboard') and eid not in ids(alice,'/announcements')
        preview=post(admin,ADMIN+'/preview',announcement_id=eid,title=TITLE,body=BODY,pinned='0')
        assert preview.status_code==200 and TITLE in preview.text and '全文末尾' in preview.text
        assert alice.get('/announcements/'+eid).status_code==404, 'preview is not publication'
        mutate('publish',eid)
        for path in ('/dashboard','/announcements'):
            page=alice.get(path)
            assert ids(alice,path).count(eid)==1 and TITLE in page.text
            assert any(attrs.get('href')=='/announcements/'+eid for _,attrs in DOM(page.text).tags)
        detail,state=article(alice,eid)
        assert TITLE in detail.text and '全文末尾' in detail.text and state['data-read']=='false'
        mutate('withdraw',eid)
        for c in (alice,bob):
            assert eid not in ids(c,'/dashboard') and eid not in ids(c,'/announcements')
            assert c.get('/announcements/'+eid).status_code==404
            assert post(c,'/announcements/'+eid+'/read').status_code==404
        return {}
    if case=='preview_cancel':
        response=post(admin,ADMIN+'/preview',title='TC014未保存预览',body=BODY,pinned='1')
        assert response.status_code==200 and 'TC014未保存预览' in response.text
        assert 'TC014未保存预览' not in admin.get(ADMIN).text
        assert 'TC014未保存预览' not in alice.get('/dashboard').text
        assert 'TC014未保存预览' not in alice.get('/announcements').text
        return {}
    if case=='board':
        first=published('置顶公告',pinned=True)
        for i in range(5):
            NOW+=10
            published('公告'+str(i))
        assert len(ids(alice,'/dashboard'))==3
        assert first not in ids(alice,'/dashboard'), 'latest three take priority over legacy pinning'
        assert len(ids(alice,'/announcements'))==6
        for path in ('/dashboard','/announcements'):
            page=alice.get(path)
            for text in ('消息中心','消息偏好','全部标为已读','data-unread-marker','data-notification-category'):
                assert text not in page.text
            if path == '/dashboard':
                assert '<details>' in page.text
            else:
                assert '全文末尾' in page.text
        legacy=alice.get('/notifications')
        assert legacy.status_code==303 and legacy.headers['location']=='/announcements'
        assert guest.get('/announcements').status_code==303
        return {}
    if case=='pinned_order':
        first=published('TC014置顶在前',pinned=True)
        NOW+=10
        second=published('TC014普通在后')
        order=ids(alice,'/dashboard')
        assert order.index(second)<order.index(first), 'newer publication precedes legacy pinned items'
        return {}
    if case=='reads':
        first,second=published(),published('TC014第二条未读')
        assert article(alice,first)[1]['data-read']=='false'
        response=post(alice,'/announcements/'+first+'/read',email=EMAILS['bob'])
        assert response.status_code==303
        assert article(alice,first)[1]['data-read']=='true'
        assert article(alice,second)[1]['data-read']=='false', 'single read must not mark unrelated announcements'
        assert article(bob,first)[1]['data-read']=='false', 'client email cannot change another user read state'
        return {'first':first,'second':second}
    if case=='restart_reads':
        prior=json.loads(sys.argv[3])
        assert article(alice,prior['first'])[1]['data-read']=='true'
        assert article(alice,prior['second'])[1]['data-read']=='false'
        assert article(bob,prior['first'])[1]['data-read']=='false'
        return {}
    if case=='dedupe':
        eid=published()
        response=post(alice,'/announcements/'+eid+'/read')
        assert response.status_code==303
        for _ in range(3):
            NOW+=10
            mutate('publish',eid)
            assert ids(alice,'/announcements').count(eid)==1
            assert article(alice,eid)[1]['data-read']=='true', 'repeated publish must not send a new unread event'
        return {}
    if case=='auth_csrf':
        eid=published()
        page=guest.get(ADMIN)
        assert page.status_code in (302,303,401,403)
        for c in (guest,alice):
            for action in ('save','preview','publish','withdraw','support'):
                response=post(c,ADMIN+'/'+action,announcement_id=eid,title='unauthorized',body=BODY)
                assert response.status_code in (302,303,401,403)
                if response.is_redirect:
                    assert 'login' in response.headers['location'] or 'signin' in response.headers['location']
        for action in ('save','preview','publish','withdraw','support'):
            response=admin.post(ADMIN+'/'+action,data={'csrf_token':'wrong','announcement_id':eid,'title':'csrf-failed','body':BODY})
            assert response.status_code==403
        assert alice.post('/announcements/'+eid+'/read',data={'csrf_token':'wrong'}).status_code==403
        assert article(alice,eid)[1]['data-read']=='false'
        detail=guest.get('/announcements/'+eid)
        assert detail.status_code in (302,303,401,403)
        response=post(guest,'/announcements/'+eid+'/read')
        assert response.status_code in (302,303,401,403)
        assert TITLE in article(alice,eid)[0].text
        return {}
    if case=='html_safety':
        attack='<script>window.TC014_XSS=1</script><img src=x onerror="TC014_XSS()">'
        preview=post(admin,ADMIN+'/preview',title=attack,body=attack,pinned='0')
        assert preview.status_code==200
        eid=published(attack,attack)
        pages=[preview,admin.get(ADMIN),article(alice,eid)[0],alice.get('/dashboard'),alice.get('/announcements')]
        for page in pages:
            assert page.status_code==200
            assert '<script>window.TC014_XSS' not in page.text
            assert not any('TC014_XSS' in value for _,attrs in DOM(page.text).tags
                           for key,value in attrs.items() if key.startswith('on') and value)
        return {}
    if case=='support':
        data={'contact_label':'客服邮箱','contact_value':'support@example.test','contact_url':'mailto:support@example.test'}
        assert post(admin,ADMIN+'/support',**data).status_code==303
        for c,path in ((guest,'/help'),(alice,'/help')):
            page=c.get(path)
            assert page.status_code==200 and data['contact_value'] not in page.text
            assert '1126584370' in page.text
            assert not any(attrs.get('href')==data['contact_url'] for _,attrs in DOM(page.text).tags)
            assert '客服尚未配置' not in page.text
        for path in ('/dashboard','/announcements','/settings'):
            page=alice.get(path)
            assert page.status_code==200
            assert any(attrs.get('href') in ('/help',data['contact_url']) for _,attrs in DOM(page.text).tags)
        return data
    if case=='restart_support':
        assert 'support@example.test' not in guest.get('/help').text
        assert post(admin,ADMIN+'/support',contact_label='',contact_value='',contact_url='').status_code==303
        page=guest.get('/help')
        assert page.status_code==200 and '1126584370' in page.text and '客服尚未配置' not in page.text
        assert 'support@example.test' not in page.text
        return {}
    if case.startswith('unsafe_support:'):
        bad=case.split(':',1)[1]
        response=post(admin,ADMIN+'/support',contact_label='客服',contact_value='TC014_bad',contact_url=bad)
        assert response.status_code in (400,422)
        assert 'TC014_bad' not in guest.get('/help').text
        return {}
    if case.startswith('write_failure:'):
        action=case.split(':',1)[1]
        eid=saved() if action in ('publish','read') else None
        if action=='read':
            mutate('publish',eid)
        with deny_writes():
            if action=='save':
                response=post(admin,ADMIN+'/save',title='TC014保存失败',body=BODY,pinned='0')
            elif action=='support':
                response=post(admin,ADMIN+'/support',contact_label='客服',contact_value='TC014保存失败',contact_url='https://support.example.test/')
            elif action=='read':
                response=post(alice,'/announcements/'+eid+'/read')
            else:
                response=post(admin,ADMIN+'/publish',announcement_id=eid)
        assert response.status_code>=400, (action,'must not claim success',response.status_code)
        if action=='publish':
            assert alice.get('/announcements/'+eid).status_code==404
        elif action=='read':
            assert article(alice,eid)[1]['data-read']=='false'
        else:
            assert 'TC014保存失败' not in admin.get(ADMIN).text
            assert 'TC014保存失败' not in guest.get('/help').text
        return {}
    raise AssertionError('unknown case '+case)

print('TC014_RESULT='+json.dumps(run(sys.argv[2]),ensure_ascii=False))
'''


def run(tmp_path, case, prior=None):
    (tmp_path / 'version.txt').write_text('1.8.8-test\n')
    (tmp_path / 'data').mkdir(exist_ok=True)
    if not (tmp_path / 'templates').exists():
        (tmp_path / 'templates').symlink_to(ROOT / 'templates', target_is_directory=True)
    env = {**os.environ, 'PYTHONPATH': str(ROOT), 'PYTHON_DOTENV_DISABLED': '1',
           'ENABLE_GATEWAY': 'true', 'ENABLE_ANTIBAN': 'false',
           'ENABLE_SESSION_STICKY': 'false', 'SCHEDULED_REFRESH': 'false',
           'ADMIN_PASSWORD': 'test-admin-password', 'API_PREFIX': '', 'APP_ENV': 'test',
           'USER_SESSION_SECRET': 'synthetic-communications-session-signing-key',
           'FLEET_DB_PATH': str(tmp_path / 'fleet.db'),
           'SESSION_DB_PATH': str(tmp_path / 'sessions.db')}
    result = subprocess.run([sys.executable, '-c', HARNESS, str(ROOT), case,
                             json.dumps(prior or {})], cwd=tmp_path, env=env,
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout[-2000:] + result.stderr[-4500:]
    return json.loads(next(line.split('=', 1)[1] for line in result.stdout.splitlines()
                           if line.startswith('TC014_RESULT=')))


@pytest.mark.parametrize('case', ['board', 'lifecycle', 'preview_cancel', 'pinned_order',
                                'dedupe', 'auth_csrf', 'html_safety'])
def test_announcement_admin_and_user_flow(tmp_path, case):
    run(tmp_path, case)


def test_read_state_survives_process_restart_and_is_per_user_per_item(tmp_path):
    prior = run(tmp_path, 'reads')
    run(tmp_path, 'restart_reads', prior)


def test_support_setting_has_a_usable_path_and_survives_restart(tmp_path):
    run(tmp_path, 'support')
    run(tmp_path, 'restart_support')


@pytest.mark.parametrize('url', ['javascript:alert(1)', 'data:text/html,<script>x</script>',
                               '//evil.example.test', 'file:///etc/passwd'])
def test_support_rejects_unsafe_links(tmp_path, url):
    run(tmp_path, 'unsafe_support:' + url)


@pytest.mark.parametrize('action', ['save', 'publish', 'read', 'support'])
def test_sqlite_write_failure_never_reports_success(tmp_path, action):
    run(tmp_path, 'write_failure:' + action)


def test_existing_notification_read_failure_is_not_success(tmp_path):
    run(tmp_path, 'existing_read_failure')


@pytest.mark.parametrize('case', ['unconfigured_control', 'notification_owner_control'])
def test_existing_help_and_personal_notification_controls(tmp_path, case):
    run(tmp_path, case)
