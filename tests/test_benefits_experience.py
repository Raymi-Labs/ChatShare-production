"""Approved benefits UX promises through authenticated HTTP and real templates."""
from html.parser import HTMLParser
import time

import pytest

from gateway import saas
from test_promotion_web import EMAIL, client, login
from test_promotions import supply
from utils import configs, promotions as promo, store


class Elements(HTMLParser):
    """Small standard-library DOM reader; no browser/visual claim is made here."""
    def __init__(self, html):
        super().__init__()
        self.nodes = []
        self.stack = []
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        node = {'tag': tag, 'attrs': dict(attrs), 'parents': self.stack.copy()}
        self.nodes.append(node)
        if tag not in {'area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input',
                       'link', 'meta', 'param', 'source', 'track', 'wbr'}:
            self.stack.append(node)

    def handle_endtag(self, tag):
        for index in range(len(self.stack) - 1, -1, -1):
            if self.stack[index]['tag'] == tag:
                del self.stack[index:]
                break


def prepare(client, *, enrolled=False):
    login(client)
    response = client.get('/benefits')
    assert response.status_code == 200
    if enrolled:
        promo.redeem(EMAIL, 'WEB-GROUP')
    return client.cookies.get(configs.user_csrf_cookie)


def test_benefits_is_second_primary_navigation_destination(client):
    prepare(client)
    dom = Elements(client.get('/benefits').text)
    links = [n for n in dom.nodes if n['tag'] == 'a' and any(
        'nav-links' in p['attrs'].get('class', '').split() for p in n['parents'])]
    assert [n['attrs']['href'] for n in links][:2] == ['/dashboard', '/benefits']
    assert links[1]['attrs'].get('aria-current') == 'page'


def test_eligible_nonparticipant_can_discover_benefits_from_dashboard_body(client):
    prepare(client)
    assert not promo.state(EMAIL)['participating']
    client.app.add_api_route('/dashboard', saas.dashboard_page, methods=['GET'])
    response = client.get('/dashboard')
    assert response.status_code == 200
    dom = Elements(response.text)
    links = [n for n in dom.nodes if n['tag'] == 'a'
             and n['attrs'].get('href', '').split('?')[0] == '/benefits'
             and any(p['tag'] == 'main' for p in n['parents'])]
    assert links, 'An eligible newcomer needs a benefits invitation in Dashboard content.'
    assert not promo.state(EMAIL)['participating'], 'Discovery must not redeem automatically.'


def test_owned_rewards_precede_the_future_checkin_track(client):
    prepare(client, enrolled=True)
    dom = Elements(client.get('/benefits').text)
    reward = next(i for i, n in enumerate(dom.nodes) if n['attrs'].get('id') == 'reward-heading')
    track = next(i for i, n in enumerate(dom.nodes) if 'data-signin-index' in n['attrs'])
    assert reward < track, 'Already-owned rewards must precede future check-in milestones.'


def test_invalid_redeem_preserves_submitted_code_for_correction(client):
    csrf = prepare(client)
    code = 'WRONG-<channel>&"'
    response = client.post('/benefits/redeem', data={'csrf_token': csrf, 'code': code})
    assert response.status_code == 400
    inputs = [n for n in Elements(response.text).nodes
              if n['tag'] == 'input' and n['attrs'].get('name') == 'code']
    assert inputs and inputs[0]['attrs'].get('value') == code
    assert code not in response.text, 'User input must remain HTML escaped.'
    assert not promo.state(EMAIL)['participating']


@pytest.mark.parametrize('continue_to', ['', 'chat', 'https://outside.example/'])
def test_activation_redirects_to_authoritative_chat_entry_only_when_requested(client, continue_to):
    csrf = prepare(client, enrolled=True)
    supply(now=int(time.time()))
    rid = promo.state(EMAIL)['rewards'][0]['id']
    response = client.post('/benefits/activate', data={
        'csrf_token': csrf, 'reward_id': rid, 'continue': continue_to,
        'return': 'https://outside.example/steal'})
    state = promo.state(EMAIL)
    assert state['rewards'][0]['status'] == 'active'
    if continue_to == 'chat':
        assert response.status_code == 303
        assert response.headers['location'] == next(
            e['entry_url'] for e in state['entries'] if e['tier'] == 'plus')
    else:
        assert response.status_code == 200
        assert 'location' not in response.headers


def test_get_and_prefetch_never_start_owned_reward(client):
    prepare(client, enrolled=True)
    supply(now=int(time.time()))
    before = promo.state(EMAIL)
    for headers in ({}, {'Purpose': 'prefetch', 'Sec-Purpose': 'prefetch'}):
        response = client.get('/benefits?continue=chat', headers=headers)
        assert response.status_code == 200
        assert 'no-store' in response.headers.get('cache-control', '')
    assert promo.state(EMAIL)['rewards'] == before['rewards']
    assert promo.state(EMAIL)['claim']['started_at'] is None


def test_paid_blocked_reward_has_no_enabled_activation_submit(client, monkeypatch):
    prepare(client, enrolled=True)
    store.create_order('same-tier-admin-gift', EMAIL, 'plus-shared-1m', '0', payment_provider='admin')
    assert store.settle_order('same-tier-admin-gift', now=int(time.time()))
    state = promo.state(EMAIL)
    # Inject only the newly approved projection flag, keeping real claim/reward facts.
    for reward in state['rewards']:
        reward['blocked_by_paid'] = True
    monkeypatch.setattr(promo, 'state', lambda email, **kwargs: state)
    response = client.get('/benefits')
    assert response.status_code == 200
    dom = Elements(response.text)
    submits = [n for n in dom.nodes if n['tag'] in {'button', 'input'}
               and n['attrs'].get('type', 'submit') == 'submit'
               and 'disabled' not in n['attrs']
               and any(p['tag'] == 'form' and p['attrs'].get('action') == '/benefits/activate'
                       for p in n['parents'])]
    assert not submits, 'Paid time blocks activation; do not offer a button that cannot start.'
    assert '付费' in response.text and '保留' in response.text
