"""Real site/control renewal flow with synthetic payment notifications."""
import pytest
from test_real_site_mirror_http import integrated,register,order,pay,reconcile,post


def prepare(e,refresh):
    register(e)
    original=order(e)
    assert pay(e,original).text=='success';reconcile(e)
    ent=e['client'].get('/api/entitlements').json()['entitlements'][0]
    e['clock'][0]=ent['retain_until']+1
    refresh(e['db'],e['clock'][0])
    from mirror_control import commerce
    e['db'].write_now(lambda c:commerce.runtime.sweep_on(c,e['clock'][0]))
    return ent


@pytest.mark.parametrize('full',[False,True])
def test_released_renewal_checkout_and_payment(integrated,refresh_slot_observation,full):
    e=integrated;c=e['client'];ent=prepare(e,refresh_slot_observation)
    from mirror_control import commerce
    gid=ent['grant_id'];g=e['db'].read_now(lambda db:commerce.grant_on(db,'business',gid))
    if full:
        # Fill the exact original account, keeping other accounts irrelevant.
        e['db'].write_now(lambda db:db.execute("UPDATE accounts SET status='paused' WHERE account_id<>?",(g['account_id'],)))
        for i in range(5):e['db'].write_now(lambda db,i=i:commerce.reserve_on(db,client_id='business',subject_ref=f'new-{i}',tier='plus',pool_policy='shared_5',duration_seconds=86400,request_key=f'fill-original-key-{i}',at=e['clock'][0]))
    html=c.get('/renew',params={'id':ent['id']}).text
    checkout=c.get('/checkout',params={'product_id':'plus-shared_5-day','renew_grant_id':gid}).text
    before=e['app'].state.service.db.one('SELECT count(*) n FROM orders')['n']
    response=post(c,'/api/orders',{'product_id':'plus-shared_5-day','renew_grant_id':gid,'request_key':'released-renewal-order'})
    if full:
        assert response.status_code==409
        assert response.json()['error']=='renewal_original_account_occupied'
        assert '旧席位已释放' in html and '选择同档位新席位' in html
        from html import unescape
        assert '/plans?tier=plus&pool_policy=shared_5' in unescape(html)
        assert '创建订单并支付' not in checkout
        assert e['app'].state.service.db.one('SELECT count(*) n FROM orders')['n']==before
    else:
        assert '核对续费订单' in html and '创建续费订单并支付' in checkout
        assert '预计续费至' in checkout and 'name="renew_grant_id"' in checkout
        assert response.status_code==200,response.text
        o=response.json()['order'];assert o['price_cents']==original_price(e)
        assert pay(e,o,txn='SYNTHETIC-RELEASED-RENEW').text=='success';reconcile(e)
        renewed=e['db'].read_now(lambda db:commerce.grant_on(db,'business',gid))
        assert renewed['account_id']==g['account_id'] and renewed['released_at'] is None
        assert renewed['expires_at']==e['clock'][0]+86400
        assert pay(e,o,txn='SYNTHETIC-RELEASED-RENEW').text=='success';reconcile(e)
        assert e['db'].read_now(lambda db:commerce.grant_on(db,'business',gid))==renewed


def original_price(e):
    return next(p['price_cents'] for p in e['app'].state.service.catalog() if p['product_id']=='plus-shared_5-day')


def test_unknown_and_foreign_grants_do_not_take_payment(integrated,refresh_slot_observation):
    e=integrated;c=e['client'];ent=prepare(e,refresh_slot_observation)
    async def unavailable(*args):raise TimeoutError()
    e['app'].state.service.mirror.renewal_availability=unavailable
    assert '暂时无法确认' in c.get('/renew',params={'id':ent['id']}).text
    assert '创建订单并支付' not in c.get('/checkout',params={'product_id':'plus-shared_5-day','renew_grant_id':ent['grant_id']}).text
    for gid,status in [(ent['grant_id'],503),('foreign-grant',404)]:
        assert post(c,'/api/orders',{'product_id':'plus-shared_5-day','renew_grant_id':gid,'request_key':'cannot-create-order-'+gid}).status_code==status
    assert e['app'].state.service.db.one('SELECT count(*) n FROM orders')['n']==1


def test_preflight_race_cancels_unpayable_order(integrated,refresh_slot_observation):
    e=integrated;ent=prepare(e,refresh_slot_observation)
    from chatshare_site.adapters import MirrorError
    async def lost_seat(*args):raise MirrorError('renewal_original_account_occupied',409)
    e['app'].state.service.mirror.reserve_renewal=lost_seat
    r=post(e['client'],'/api/orders',dict(product_id='plus-shared_5-day',renew_grant_id=ent['grant_id'],request_key='preflight-lost-last-seat'))
    assert r.status_code==409
    last=e['app'].state.service.db.one("SELECT * FROM orders WHERE request_key='preflight-lost-last-seat'")
    assert last['status']=='cancelled'
    assert e['app'].state.service.order_view(last)['payment_url'] is None
    assert '重新核对原席位并查看替代方案' in e['client'].get('/checkout',params={'product_id':'plus-shared_5-day','renew_grant_id':ent['grant_id']}).text


def test_renewal_reservation_routes_require_client_auth(integrated,refresh_slot_observation):
    e=integrated;ent=prepare(e,refresh_slot_observation)
    path='/v1/grants/'+ent['grant_id']
    assert e['control'].get(path+'/renewal-availability').status_code==401
    assert e['control'].post(path+'/renewal-reservations',json=dict(duration_seconds=86400,expected_expires_at=ent['expires_at'],request_key='unauthorized-hold-key')).status_code==401
