"""Shared-only sales retirement preserves existing payment and entitlement facts."""
import asyncio
from test_business_edges import env, post, register
from chatshare_site import epay


def legacy_order(c, mail, app, status='pending_payment'):
    register(c, mail)
    order = post(c, '/api/orders', dict(product_id='plus-shared_5-month', request_key='legacy-exclusive-order')).json()['order']
    with app.state.service.db.transaction() as db:
        db.execute("UPDATE orders SET product_id='plus-exclusive-month',pool_policy='exclusive',price_cents=19900,title='Plus · 独享 · 30天',status=? WHERE id=?", (status, order['id']))
    async def reservation(rid): return {'grant_id': None}
    app.state.service.mirror.get_reservation = reservation
    return order['id']


def test_only_twelve_shared_products_and_no_exclusive_marketing(env):
    c, mail, app = env
    products = c.get('/api/products').json()['products']
    assert len(products) == 12
    assert {p['pool_policy'] for p in products} == {'shared_3', 'shared_5'}
    for path in ['/', '/plans', '/help']:
        html = c.get(path).text
        assert '独享' not in html and 'exclusive' not in html
    assert c.get('/api/capacity?tier=plus&pool_policy=exclusive').status_code == 400


def test_retired_product_rejects_create_checkout_and_admin_enable(env):
    c, mail, app = env
    register(c, mail)
    assert post(c, '/api/orders', dict(product_id='plus-exclusive-month', request_key='new-exclusive-order')).status_code == 409
    assert c.get('/checkout?product_id=plus-exclusive-month').status_code == 404
    with app.state.service.db.transaction() as db:
        db.execute('UPDATE users SET is_admin=1')
    assert post(c, '/api/admin/products/plus-exclusive-month/toggle', {'enabled': True}).status_code == 404


def test_old_unpaid_order_cannot_offer_payment(env):
    c, mail, app = env
    oid = legacy_order(c, mail, app)
    order = c.get('/api/orders/' + oid).json()['order']
    assert order['payment_url'] is None
    for path in ['/pay?order_id=' + oid, '/orders/' + oid]:
        html = c.get(path).text
        assert '已停止售卖' in html
        assert '前往易支付' not in html and '继续支付' not in html


def test_late_exclusive_payment_is_recorded_once_without_activation(env):
    c, mail, app = env
    oid = legacy_order(c, mail, app)
    fields = dict(pid='p', trade_no='retired-txn', out_trade_no=oid, type='alipay', money='199.00', trade_status='TRADE_SUCCESS')
    fields['sign'] = epay.sign(fields, 'k')
    for _ in range(2):
        assert c.get('/payments/epay/notify', params=fields).text == 'success'
        asyncio.run(app.state.service.reconcile_pending())
    assert app.state.service.db.one('SELECT COUNT(*) n FROM payment_events')['n'] == 1
    assert not app.state.service.db.query('SELECT * FROM entitlements')
    assert app.state.service.db.one('SELECT status FROM orders')['status'] == 'refund_pending'


def test_preexisting_paid_pending_exclusive_is_not_activated(env):
    c, mail, app = env
    oid = legacy_order(c, mail, app, 'paid_pending')
    asyncio.run(app.state.service.reconcile_pending())
    assert app.state.service.db.one('SELECT status FROM orders WHERE id=?', (oid,))['status'] == 'refund_pending'
    assert not app.state.service.db.query('SELECT * FROM entitlements')


def test_existing_exclusive_keeps_entry_but_not_renewal(env):
    c, mail, app = env
    oid = legacy_order(c, mail, app, 'active')
    uid = app.state.service.db.one('SELECT id FROM users')['id']
    with app.state.service.db.transaction() as db:
        db.execute("INSERT INTO entitlements(id,user_id,grant_id,tier,pool_policy,expires_at,retain_until,account_alias,status,updated_at) VALUES ('old-ent',?,'old-grant','plus','exclusive',1902592000,1902851200,'原账号','active',1900000000)", (uid,))
    async def entry(gid):
        assert gid == 'old-grant'
        return {'entry_url': 'https://mirror.test/entry'}
    async def health(gid): return {'status': 'unknown', 'message': '尚无观测', 'checked_at': None}
    app.state.service.mirror.entry = entry
    app.state.service.mirror.health = health
    assert c.get('/api/entitlements/old-ent/entry').status_code == 200
    assert '独享' in c.get('/orders/' + oid).text
    assert '续费原服务' not in c.get('/app').text
    assert c.get('/renew?id=old-ent').status_code == 409
    assert post(c, '/api/orders', dict(product_id='plus-exclusive-month', request_key='renew-exclusive-order', renew_grant_id='old-grant')).status_code == 409


def test_retired_paid_order_recovers_prior_activation_without_new_side_effect(env):
    c, mail, app = env
    oid = legacy_order(c, mail, app, 'paid_pending')
    async def reservation(rid): return {'grant_id': 'already-active'}
    async def grant(gid):
        assert gid == 'already-active'
        return {'grant_id': gid, 'tier': 'plus', 'pool_policy': 'exclusive', 'expires_at': 1902592000, 'retain_until': 1902851200}
    async def forbidden(*args): raise AssertionError('No new exclusive activation')
    mirror = app.state.service.mirror
    mirror.get_reservation = reservation
    mirror.get_grant = grant
    mirror.activate = forbidden
    asyncio.run(app.state.service.reconcile_pending())
    assert app.state.service.db.one('SELECT status,grant_id FROM orders WHERE id=?', (oid,)) == {'status': 'active', 'grant_id': 'already-active'}
    assert len(app.state.service.db.query('SELECT * FROM entitlements')) == 1


def test_retired_renewal_reads_prior_result_and_retries_unavailable_observation(env):
    c, mail, app = env
    oid = legacy_order(c, mail, app, 'paid_pending')
    with app.state.service.db.transaction() as db:
        db.execute("UPDATE orders SET renew_grant_id='old-grant' WHERE id=?", (oid,))
    async def unavailable(*args): raise TimeoutError()
    mirror = app.state.service.mirror
    mirror.get_renewal = unavailable
    asyncio.run(app.state.service.reconcile_pending())
    assert app.state.service.db.one('SELECT status FROM orders WHERE id=?', (oid,))['status'] == 'paid_pending'
    assert not app.state.service.db.query('SELECT * FROM entitlements')
    async def result(gid, key):
        assert gid == 'old-grant' and key == 'activate:' + oid
        return {'grant_id': gid, 'tier': 'plus', 'pool_policy': 'exclusive', 'expires_at': 1902592000, 'retain_until': 1902851200}
    async def forbidden(*args): raise AssertionError('No new exclusive renewal')
    mirror.get_renewal = result
    mirror.renew = forbidden
    with app.state.service.db.transaction() as db:
        db.execute('UPDATE orders SET next_attempt_at=0 WHERE id=?', (oid,))
    asyncio.run(app.state.service.reconcile_pending())
    assert app.state.service.db.one('SELECT status FROM orders WHERE id=?', (oid,))['status'] == 'active'
