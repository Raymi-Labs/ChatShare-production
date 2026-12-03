"""T5: test flag, contact privacy/retention and diagnostic snapshot for feedback.

The classification corpus is the real production feedback set reviewed on
2026-11-03 (personal identifiers removed). Four are operator tests; thirteen
are real users, one of which contains the bare word "测试".
"""
import io

from carpool.feedback_markers import is_synthetic
from carpool.public_feedback import CONTACT_RETENTION, clear_contacts_on, create_on
from carpool.public_web import build
from httpx import ASGITransport, AsyncClient
from PIL import Image

from carpool import admins, clock, csrf
from carpool import public_benefit as pb

SYNTHETIC = [
    '发布验收测试：图文意见反馈提交、刷新保留与后台处理状态验证。此为合成测试资料，不含用户隐私。',
    '运维验收测试：验证三张合成大图反馈可以提交。本记录不包含真实用户信息。',
    '【运维合成测试 v3.4.31】Pillow 升级后反馈图片编码与保存验收，无需处理。',
    '【验收测试】图片显示问题反馈：PC 与安卓用户反馈生成结果不显示，请核对附件。此为测试工单，无需通知用户。',
]
REAL = [
    '大佬要是支持类似像Api密钥在codex 使用就更完美了，网页版不太方便，没办法编程',
    '希望能把记忆给关闭了',
    '上传文件一直传不进去打圈，时间传的慢一直提示 历史读取等待时间已结束，可以点击页面的“重试”。',
    '最新一次的历史session无法摘取，尝试重试了6次，还是无法获取到。说“上游暂时限制历史读取”',
    '我用苹果电脑登陆的，用不了，为什么呢，难道只有window系统支持吗',
    '无法下载对话框中的文件',
    '一使用plus就会跳到这个界面，Google chrome浏览器，导致根本无法使用',
    '今天使用了一次 Pro 之后，再进入其他档位时，似乎就无法正常识别之前的浏览器会话了。希望能多帮忙测试、反馈一些问题。',
    '我靠，怎么账号不一样了，我之前的项目全没了',
    '怎么找回会话，我有会话id',
    'pro号进入，一直提示报错如图',
    '重新进入换了一个账号，之前的聊天没有了',
    '您好！能否将历史聊天对话的内容记录附带上具体的时间（年月日即可）',
]


def png():
    out = io.BytesIO()
    Image.new('RGB', (8, 8), 'red').save(out, 'PNG')
    return out.getvalue()


def test_marker_rule_classifies_real_production_corpus():
    assert all(is_synthetic(text) for text in SYNTHETIC)
    assert not any(is_synthetic(text) for text in REAL)
    # The bare word stays a real-user signal.
    assert not is_synthetic('希望能多帮忙测试')


def test_migration_backfills_only_explicit_operator_tickets(tmp_path, monkeypatch):
    """Rows created under schema 35 are flagged by 0036 exactly like the shared rule."""
    import shutil

    from carpool.db import Db

    from carpool import db as module
    old = tmp_path / 'm35'
    old.mkdir()
    for path in module._MIGRATIONS.glob('*.sql'):
        if int(path.name.split('_', 1)[0]) <= 35:
            shutil.copyfile(path, old / path.name)
    monkeypatch.setattr(module, '_MIGRATIONS', old)
    database = Db(tmp_path / 'b.db')
    database.migrate()
    at = 1767225600
    token = database.write_now(lambda c: pb.create_visitor_on(c, at))
    digest = pb._digest(token)
    rows = [(f'FB-{i:016X}', digest, f'k{i:031d}', text, 'resolved' if i == 0 else 'new', at + i, at + i)
            for i, text in enumerate(SYNTHETIC + REAL)]
    database.write_now(lambda c: c.executemany(
        'INSERT INTO pb_feedback(id,visitor_hash,request_key,description,status,created_at,updated_at) '
        'VALUES (?,?,?,?,?,?,?)', rows))
    monkeypatch.undo()
    database.migrate()
    flags = database.read_now(lambda c: dict(c.execute('SELECT description,is_test FROM pb_feedback')))
    assert sum(flags.values()) == len(SYNTHETIC) == 4
    assert all(flags[t] == 1 for t in SYNTHETIC) and all(flags[t] == 0 for t in REAL)
    resolved = database.read_now(lambda c: c.execute(
        "SELECT resolved_at FROM pb_feedback WHERE status='resolved'").fetchone()[0])
    assert resolved == at
    database.close()


async def test_contact_is_admin_detail_only_and_snapshot_recorded(db, at):
    app = build(db, origin='https://public.test', mirror_origin='https://mirror.test', entry_key='synthetic-key')
    db.write_now(lambda c: admins.create_on(c, 'operator', 'synthetic-password'))
    secret_contact = 'qq-445566-unique-contact'
    h = {'origin': 'https://public.test', 'user-agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) Chrome/130.0 Safari/537.36'}
    async with AsyncClient(transport=ASGITransport(app=app), base_url='https://public.test') as owner, \
            AsyncClient(transport=ASGITransport(app=app), base_url='https://public.test') as op:
        with clock.frozen(at):
            await owner.post('/identity', headers=h)
            setup = (await owner.get('/feedback/session')).json()
            data = {'description': REAL[6], 'request_key': 'e' * 32, 'csrf_token': setup['csrf_token'],
                    'contact': '  ' + secret_contact + '  '}
            result = await owner.post('/feedback', headers=h, data=data, files={'images': ('x.png', png(), 'image/png')})
            assert result.status_code == 201
            ticket = result.json()['ticket_id']
            row = db.read_now(lambda c: dict(c.execute('SELECT * FROM pb_feedback WHERE id=?', (ticket,)).fetchone()))
            assert row['contact'] == secret_contact and row['is_test'] == 0
            # Visitor surfaces never carry the contact.
            assert secret_contact not in (await owner.get('/feedback/' + ticket)).text
            assert secret_contact not in (await owner.get('/feedback/session')).text
            # Admin list hides it; admin detail shows it with the snapshot.
            await op.post('/admin/login', headers=h, data={'username': 'operator', 'password': 'synthetic-password'})
            assert secret_contact not in (await op.get('/admin/feedback')).text
            detail = (await op.get('/admin/feedback/' + ticket)).text
            assert secret_contact in detail and 'os=mac;browser=chrome' in detail
            snapshot = db.read_now(lambda c: c.execute(
                "SELECT detail FROM audit_events WHERE action='feedback.snapshot' AND target=?", (ticket,)).fetchone()[0])
            assert snapshot.startswith('leases=none;') and secret_contact not in snapshot
            assert REAL[6] not in snapshot  # no content copied into the snapshot
            # Admin toggles the test flag and resolves; both are audited.
            token = csrf.token_for(op.cookies[admins.COOKIE])
            r = await op.post('/admin/feedback/' + ticket, headers=h,
                              data={'status': 'resolved', 'is_test': '1', 'csrf_token': token})
            assert r.status_code == 303
            row = db.read_now(lambda c: dict(c.execute('SELECT * FROM pb_feedback WHERE id=?', (ticket,)).fetchone()))
            assert row['is_test'] == 1 and row['resolved_at'] == at
            actions = db.read_now(lambda c: [r[0] for r in c.execute(
                'SELECT action FROM audit_events WHERE target=? ORDER BY id', (ticket,))])
            assert actions == ['feedback.snapshot', 'feedback.status', 'feedback.is_test']
            bad = await op.post('/admin/feedback/' + ticket, headers=h,
                                data={'status': 'resolved', 'is_test': 'yes', 'csrf_token': token})
            assert bad.status_code == 422
        # Anonymous visitors cannot read the admin detail.
        async with AsyncClient(transport=ASGITransport(app=app), base_url='https://public.test') as stranger:
            assert (await stranger.get('/admin/feedback/' + ticket)).status_code == 401


async def test_visitor_ticket_row_never_carries_contact_even_if_template_renders_it(db, at, monkeypatch):
    """Second defence (review M12): the template shows ``ticket.contact`` only under
    ``{% if admin %}``, so the page test above passes even without ``row.pop('contact')`` in
    ``owned()``. Swap in a template that prints every ticket field: the visitor view must still
    not contain the contact, because the row handed to it has none."""
    import jinja2

    from carpool import public_feedback

    real = public_feedback.install

    def install(app, db_, templates, origin, identity):
        templates.loader = jinja2.ChoiceLoader([jinja2.DictLoader({'public_feedback.html':
            '{% if ticket %}{% for k, v in ticket.items() %}{{ k }}={{ v }};{% endfor %}{% endif %}'}),
            templates.loader])
        return real(app, db_, templates, origin, identity)

    monkeypatch.setattr(public_feedback, 'install', install)
    app = build(db, origin='https://public.test', mirror_origin='https://mirror.test', entry_key='synthetic-key')
    secret_contact = 'wechat-778899-unique-contact'
    h = {'origin': 'https://public.test'}
    async with AsyncClient(transport=ASGITransport(app=app), base_url='https://public.test') as owner:
        with clock.frozen(at):
            await owner.post('/identity', headers=h)
            setup = (await owner.get('/feedback/session')).json()
            data = {'description': REAL[0], 'request_key': 'f' * 32, 'csrf_token': setup['csrf_token'],
                    'contact': secret_contact}
            result = await owner.post('/feedback', headers=h, data=data)
            assert result.status_code == 201
            page = await owner.get('/feedback/' + result.json()['ticket_id'])
    assert page.status_code == 200
    assert 'description=' in page.text  # the field-dumping template really rendered the row
    assert 'contact=' not in page.text and secret_contact not in page.text


async def test_contact_rejects_overlong_value(db, at):
    app = build(db, origin='https://public.test', mirror_origin='https://mirror.test', entry_key='synthetic-key')
    async with AsyncClient(transport=ASGITransport(app=app), base_url='https://public.test') as c:
        h = {'origin': 'https://public.test'}
        with clock.frozen(at):
            await c.post('/identity', headers=h)
            setup = (await c.get('/feedback/session')).json()
            r = await c.post('/feedback', headers=h, data={'description': REAL[0], 'request_key': 'f' * 32,
                                                          'csrf_token': setup['csrf_token'], 'contact': 'x' * 129})
            assert r.status_code == 422
    assert db.read_now(lambda c: c.execute('SELECT COUNT(*) FROM pb_feedback').fetchone()[0]) == 0


def test_contact_cleared_exactly_after_30_days_resolved(db, at):
    token = db.write_now(lambda c: pb.create_visitor_on(c, at))
    digest = pb._digest(token)
    keep = db.write_now(lambda c: create_on(c, digest, 'k' * 32, REAL[1], [], at, 'wechat-keep'))
    gone = db.write_now(lambda c: create_on(c, digest, 'g' * 32, REAL[2], [], at, 'wechat-gone'))
    still_open = db.write_now(lambda c: create_on(c, digest, 'o' * 32, REAL[3], [], at, 'wechat-open'))
    db.write_now(lambda c: c.execute("UPDATE pb_feedback SET status='resolved', resolved_at=? WHERE id=?",
                                     (at - CONTACT_RETENTION + 1, keep)))
    db.write_now(lambda c: c.execute("UPDATE pb_feedback SET status='resolved', resolved_at=? WHERE id=?",
                                     (at - CONTACT_RETENTION, gone)))
    db.write_now(lambda c: c.execute('UPDATE pb_feedback SET resolved_at=NULL WHERE id=?', (still_open,)))
    assert db.write_now(lambda c: clear_contacts_on(c, at)) == 1
    contacts = db.read_now(lambda c: dict(c.execute('SELECT id,contact FROM pb_feedback')))
    assert contacts == {keep: 'wechat-keep', gone: '', still_open: 'wechat-open'}
    audit = db.read_now(lambda c: c.execute(
        "SELECT target,detail FROM audit_events WHERE action='feedback.contact_cleared'").fetchall())
    assert [tuple(r) for r in audit] == [(gone, 'retention 30d')]
    assert db.write_now(lambda c: clear_contacts_on(c, at)) == 0  # idempotent


def test_submission_defaults_is_test_from_shared_rule(db, at):
    token = db.write_now(lambda c: pb.create_visitor_on(c, at))
    digest = pb._digest(token)
    test_ticket = db.write_now(lambda c: create_on(c, digest, 't' * 32, '【运维测试】反馈表单验收', [], at))
    user_ticket = db.write_now(lambda c: create_on(c, digest, 'u' * 32, REAL[7], [], at))
    flags = db.read_now(lambda c: dict(c.execute('SELECT id,is_test FROM pb_feedback')))
    assert flags == {test_ticket: 1, user_ticket: 0}


def test_reopening_clears_resolved_at_so_contact_is_retained(db, at):
    """A resolved ticket reopened to 'working' must not keep the retention clock."""
    token = db.write_now(lambda c: pb.create_visitor_on(c, at))
    ticket = db.write_now(lambda c: create_on(c, pb._digest(token), 'r' * 32, REAL[4], [], at, 'mail-keep'))
    db.write_now(lambda c: c.execute("UPDATE pb_feedback SET status='working', resolved_at=NULL WHERE id=?", (ticket,)))
    assert db.write_now(lambda c: clear_contacts_on(c, at + 10 * CONTACT_RETENTION)) == 0
