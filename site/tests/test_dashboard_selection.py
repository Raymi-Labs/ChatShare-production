"""Dashboard chooses a current entitlement, never the last historical row."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'tests/commercial_acceptance'))
from test_site_http import env, post, register, callback
from fastapi.testclient import TestClient


def buy(client, app, settings, product, key, amount):
    order = post(client, '/api/orders', {'product_id': product, 'request_key': key}).json()['order']
    assert client.get('/payments/epay/notify', params=callback(order, settings, money=amount, trade=key)).text == 'success'
    client.portal.call(app.state.service.reconcile_pending)
    result = client.get('/api/orders/' + order['id']).json()['order']
    assert result['status'] == 'active'
    return result


def test_new_three_person_purchase_replaces_expired_five_person_card(env):
    make, settings, clock, mirror, mail = env
    app = make()
    with TestClient(app) as client:
        register(client, mail)
        old = buy(client, app, settings, 'plus-shared_5-day', 'old-five-person-day', '3.90')
        clock.at += 86401
        new = buy(client, app, settings, 'plus-shared_3-month', 'new-three-person-month', '59.00')
        rights = client.get('/api/entitlements').json()['entitlements']
        current = next(e for e in rights if e['grant_id'] == new['grant_id'])
        previous = next(e for e in rights if e['grant_id'] == old['grant_id'])
        html = client.get('/app').text
        assert f'data-enter="{current["id"]}"' in html
        assert '三人共享' in html and '五人共享' not in html
        assert f'data-enter="{previous["id"]}"' not in html
        assert previous['status'] == 'expired' and len(rights) == 2
        assert client.get('/api/entitlements/' + previous['id'] + '/entry').status_code == 403
        assert client.get('/api/entitlements/' + current['id'] + '/entry').status_code == 200


def test_card_uses_status_then_recency_not_storage_order(env):
    make, settings, clock, mirror, mail = env
    app = make()
    with TestClient(app) as client:
        user = register(client, mail)
        rows = [
            ('expired-newest', 'shared_5', clock()-100, clock()-1, clock()+300),
            ('retained-new', 'shared_3', clock()-20, clock()+500, clock()+100),
            ('retained-old', 'shared_5', clock()-30, clock()+500, clock()),
        ]
        with app.state.service.db.transaction() as db:
            for eid, policy, expiry, retention, updated in rows:
                db.execute("INSERT INTO entitlements VALUES (?,?,?,'plus',?,?,?,?, 'active',?)", (eid,user['id'],eid,policy,expiry,retention,eid,updated))
        html = client.get('/app').text
        assert '三人共享' in html and '五人共享' not in html
        assert '/renew?id=retained-new' in html
        assert 'data-enter=' not in html
        with app.state.service.db.transaction() as db:
            db.execute('UPDATE entitlements SET retain_until=?', (clock()-1,))
        html = client.get('/app').text
        assert '/renew?id=expired-newest' in html
        assert len(app.state.service.entitlements(user['id'])) == 3
