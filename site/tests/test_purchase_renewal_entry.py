from html import unescape
import pytest
from test_business_edges import env, register, post


def entitlement(c, app, *, tier='plus', policy='shared_5', active=True, owner=None):
    s=app.state.service
    uid=owner or c.get('/api/session').json()['user']['id']
    expiry=s.clock()+(86400 if active else -1)
    with s.db.transaction() as db:
        db.execute('INSERT INTO entitlements VALUES (?,?,?,?,?,?,?,?,?,?)',
                   ('entry-e',uid,'entry-g',tier,policy,expiry,expiry+86400,'测试原账号','active',s.clock()))
    async def availability(gid):
        assert gid=='entry-g'
        return dict(status='renewable_same_account',expires_at=expiry)
    s.mirror.renewal_availability=availability
    return expiry


def test_new_and_expired_users_still_get_new_purchase(env):
    c,m,app=env;register(c,m)
    for expired in (False,True):
        if expired:entitlement(c,app,active=False)
        html=c.get('/checkout?product_id=plus-shared_5-day').text
        assert '创建订单并支付' in html and '已有 Plus 服务' not in html
        assert '续费此服务' not in c.get('/plans').text


def test_active_service_catalog_routes_same_policy_to_explicit_renewal(env):
    c,m,app=env;register(c,m);entitlement(c,app)
    async def full(*args):return dict(available_seats=0)
    app.state.service.mirror.capacity=full
    html=unescape(c.get('/plans?duration_seconds=86400').text)
    assert '/checkout?product_id=plus-shared_5-day&renew_grant_id=entry-g' in html
    assert '续费此服务 · 24小时' in html
    assert '/renew?id=entry-e' in html and '不会自动更换共享人数' in html
    assert 'href="/checkout?product_id=plus-shared_3-day"' not in html


@pytest.mark.parametrize('product', ['plus-shared_5-day','plus-shared_3-month'])
def test_old_checkout_link_is_actionable_without_creating_an_order(env,product):
    c,m,app=env;register(c,m);entitlement(c,app)
    html=unescape(c.get('/checkout?product_id='+product).text)
    assert '已有 Plus 服务' in html and '测试原账号' in html
    assert 'action="/api/orders"' not in html and '本页未创建订单' in html
    assert ('renew_grant_id=entry-g' if 'shared_5' in product else '/renew?id=entry-e') in html
    assert not app.state.service.db.query('SELECT * FROM orders')


def test_explicit_renewal_review_shows_binding_dates_and_amount(env):
    c,m,app=env;register(c,m);expiry=entitlement(c,app)
    html=c.get('/checkout?product_id=plus-shared_5-day&renew_grant_id=entry-g').text
    assert '确认续费' in html and '创建续费订单并支付' in html
    assert '测试原账号' in html and '预计续费至' in html
    assert f'data-epoch="{expiry+86400}"' in html and '3.90' in html


def test_foreign_and_other_tier_rights_do_not_intercept_purchase(env):
    c,m,app=env;register(c,m);entitlement(c,app,tier='pro')
    assert '创建订单并支付' in c.get('/checkout?product_id=plus-shared_5-day').text
    with app.state.service.db.transaction() as db:db.execute('DELETE FROM entitlements')
    # A second synthetic identity owns the rights; never expose its name or grant.
    with app.state.service.db.transaction() as db:
        db.execute("INSERT INTO users(id,email,password_hash,verified_at,is_admin,created_at) VALUES ('foreign','foreign@example.test','unused',1,0,1)")
    entitlement(c,app,owner='foreign')
    html=c.get('/checkout?product_id=plus-shared_5-day').text
    assert '创建订单并支付' in html and 'entry-g' not in html and '测试原账号' not in html
    assert c.get('/checkout?product_id=plus-shared_5-day&renew_grant_id=entry-g').status_code==404


def test_stale_checkout_api_keeps_duplicate_guard_and_get_recovery(env):
    c,m,app=env;register(c,m)
    assert 'data-renewal-recovery' in c.get('/checkout?product_id=plus-shared_5-day').text
    entitlement(c,app)
    r=post(c,'/api/orders',dict(product_id='plus-shared_5-day',request_key='stale-checkout-test'))
    assert r.status_code==409 and r.json()['error']=='use_renewal'
    assert not app.state.service.db.query('SELECT * FROM orders')
    assert '已有 Plus 服务' in c.get('/checkout?product_id=plus-shared_5-day').text


@pytest.mark.parametrize('status',['unknown','unavailable','released_occupied'])
def test_unavailable_renewal_never_offers_payment(env,status):
    c,m,app=env;register(c,m);entitlement(c,app)
    async def availability(gid):return dict(status=status)
    app.state.service.mirror.renewal_availability=availability
    html=c.get('/checkout?product_id=plus-shared_5-day&renew_grant_id=entry-g').text
    assert 'action="/api/orders"' not in html
    assert '暂不收款' in html or '尚未收款' in html
