"""Every customer, public and admin page renders exactly one main landmark and the expected shell."""

from fastapi.testclient import TestClient
from test_shenlin_shell import env, register  # noqa: F401

PUBLIC = ['/', '/plans', '/announcements', '/help', '/login', '/register', '/recover', '/status']
ACCOUNT = ['/app', '/orders', '/profile']
ADMIN = ['/admin', '/admin/orders', '/admin/customers', '/admin/products', '/admin/grants', '/admin/migration']


def test_all_pages_render_one_main_with_matching_shell(env):
    make, settings, clock, mirror, mail = env
    app = make()
    with TestClient(app) as client:
        for path in PUBLIC:
            r = client.get(path)
            assert r.status_code == 200, path
            assert r.text.count('id="main"') == 1 and 'id="primary-nav"' in r.text, path
            assert 'class="account-side"' not in r.text and '/api/auth/logout' not in r.text, path
        user = register(client, mail)
        with app.state.service.db.transaction() as db:
            db.execute('UPDATE users SET is_admin=1 WHERE id=?', (user['id'],))
        for path in ACCOUNT + ['/status']:
            r = client.get(path)
            assert r.status_code == 200, path
            assert r.text.count('id="main"') == 1 and 'class="account-side"' in r.text, path
            assert 'href="/admin"' in r.text, path
        for path in ADMIN:
            r = client.get(path, follow_redirects=False)
            assert r.status_code == 303, path
            assert r.headers['location'].startswith('/manage#commercial-business/'), path
        r = client.get('/manage')
        assert r.status_code == 200
        assert 'management.js' in r.text and '<main' in r.text


SHENLIN_TEMPLATES = ['home.html', 'plans.html', 'login.html', 'register.html', 'recover.html', 'checkout.html',
                     'pay.html', 'help.html', 'announcements.html']


def test_redesigned_public_pages_drop_old_english_eyebrows_and_keep_copy():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1] / 'chatshare_site' / 'templates'
    for name in SHENLIN_TEMPLATES:
        html = (root / name).read_text(encoding='utf-8')
        assert 'class="eyebrow"' not in html, name
    home = (root / 'home.html').read_text(encoding='utf-8')
    for text in ('更多想法。', '更少打扰。', '比较全部套餐 ↗', '查看 {{ tier|capitalize }} 套餐 →', '查看套餐 →'):
        assert text in home, text
    pay = (root / 'pay.html').read_text(encoding='utf-8')
    for text in ('服务已开通。', '完成付款，开始使用。', '进入我的服务 →', 'data-refresh-page', 'data-confirm='):
        assert text in pay, text


def test_admin_order_detail_uses_admin_shell_and_keeps_reconcile_form(env):
    make, settings, clock, mirror, mail = env
    app = make()
    with TestClient(app) as client:
        user = register(client, mail)
        with app.state.service.db.transaction() as db:
            db.execute('UPDATE users SET is_admin=1 WHERE id=?', (user['id'],))
        from test_site_http import post
        order = post(client, '/api/orders', {'product_id': 'plus-shared_5-day', 'request_key': 'shenlin-admin-detail-01'}).json()['order']
        with app.state.service.db.transaction() as db:
            db.execute("UPDATE orders SET status='paid_pending' WHERE id=?", (order['id'],))
        response = client.get('/admin/orders/' + order['id'], follow_redirects=False)
        assert response.status_code == 303
        assert response.headers['location'] == '/manage?q=' + order['id'] + '#commercial-business/orders'
        response = client.get('/api/manage/commercial-business/data/orders?q=' + order['id'])
        assert response.status_code == 200
        assert response.json()['rows'][0]['status'] == 'paid_pending'


def test_error_page_shows_status_number_and_matching_actions(env):
    """base.html imports a `status` macro, which shadows a context variable of the same name in error.html;
    the page must show the numeric code and keep the status-dependent login / retry actions."""
    from pathlib import Path

    from jinja2 import Environment, FileSystemLoader
    make, *_ = env
    with TestClient(make()) as client:
        html = client.get('/no-such-page', headers={'accept': 'text/html'}).text
        assert 'class="eyebrow">ERROR 404<' in html and 'Macro' not in html
    root = Path(__file__).resolve().parents[1] / 'chatshare_site' / 'templates'
    from chatshare_site import asset_hash
    env_j2 = Environment(loader=FileSystemLoader(str(root)))
    env_j2.globals['asset_hash'] = asset_hash
    page = env_j2.get_template('error.html')
    ctx = dict(title='t', message='m', request_id='r', user=None, csrf_token='', community={'number': '1'},
               announcements=[], active_nav='', request=type('R', (), {'url': type('U', (), {'path': '/x'})()})())
    for code, login, retry in ((401, True, False), (429, False, True), (500, False, True), (404, False, False)):
        body = page.render(status=code, error_status=code, **ctx).split('error-page', 1)[1]
        assert f'ERROR {code}<' in body, code
        assert ('href="/login"' in body) is login, code
        assert ('data-refresh-page' in body) is retry, code
