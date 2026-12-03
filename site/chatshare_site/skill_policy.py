"""Server-enforced policy for headless management; the dashboard is separate."""
import hashlib
import hmac
import re

from .service import BusinessError


RULES = {
    ('commercial-business', 'migration', 'review'): {'state'},
    ('commercial-business', 'orders', 'reconcile'): set(),
    ('commercial-pool', 'accounts', 'note'): {'note'},
    ('commercial-pool', 'accounts', 'import'): {'slot_id', 'tier', 'session_token'},
    ('commercial-pool', 'accounts', 'repair'): {'session_token'},
    ('commercial-pool', 'accounts', 'move_slot'): {'slot_id'},
    ('commercial-pool', 'accounts', 'archive'): set(),
    ('commercial-pool', 'proxies', 'archive'): set(),
    ('commercial-pool', 'slots', 'create'): {'name', 'tiers', 'proxy_ref'},
    ('public-pool', 'accounts', 'note'): {'note'},
    ('public-business', 'feedback', 'status'): {'status', 'is_test'},
}
CREATE = {('commercial-pool', 'accounts', 'import'), ('commercial-pool', 'slots', 'create')}


def session_path(method, path):
    if method == 'GET':
        return bool(re.fullmatch(
            r'/api/(?:session|manage/(?:catalog|[a-z-]+/(?:data/[a-z-]+|operations/[A-Za-z0-9_-]+)|'
            r'public-business/(?:feedback|feedback-images)/[A-Za-z0-9_-]+))', path))
    if method == 'POST':
        return bool(re.fullmatch(
            r'/api/(?:auth/logout|manage/(?:support-case|skill/(?:qa-seat/[a-f0-9-]+/(?:open|close|status)|'
            r'[a-z-]+/(?:operations|accounts/[A-Za-z0-9_-]+/health-probe))))', path))
    return False


def reader(request, settings):
    # Supplying a read credential never falls back to an ambient browser session.
    if 'x-chatshare-ops-reader' not in request.headers:
        return False
    token = request.headers['x-chatshare-ops-reader']
    if (not settings.management_bot_token_sha256
            or not re.fullmatch(r'[A-Za-z0-9_-]{43}', token)
            or not hmac.compare_digest(hashlib.sha256(token.encode()).hexdigest(),
                                       settings.management_bot_token_sha256)):
        raise BusinessError('forbidden', 403)
    return True


def is_operator(who, settings):
    return who['id'] in settings.identity_ids(settings.management_skill_operator_ids)


def require_operator(who, settings):
    if not is_operator(who, settings):
        raise BusinessError('skill_operator_required', 403)


def validate(source, data):
    key = (source, data['resource'], data['action'])
    if key not in RULES:
        raise BusinessError('human_dashboard_required', 403)
    target, version, values = data['target'], data.get('version'), data['values']
    create = key in CREATE
    if (set(values) != RULES[key]
            or (create and (target or version != ''))
            or (not create and (not re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}', target)
                                or not isinstance(version, str)
                                or not re.fullmatch(r'[a-f0-9]{64}', version)))):
        raise BusinessError('invalid_operation', 422)
    if key == ('commercial-pool', 'slots', 'create'):
        if (not isinstance(values['proxy_ref'], str)
                or not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', values['proxy_ref'])
                or not isinstance(values['tiers'], list) or not values['tiers']
                or any(t not in ('plus', 'pro') for t in values['tiers'])
                or not isinstance(values['name'], str)):
            raise BusinessError('invalid_operation', 422)
    if key == ('commercial-pool', 'accounts', 'import'):
        if (values['tier'] not in ('plus', 'pro') or not isinstance(values['slot_id'], str)
                or not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', values['slot_id'])
                or not isinstance(values['session_token'], str) or not values['session_token']):
            raise BusinessError('invalid_operation', 422)
    if key == ('commercial-pool', 'accounts', 'repair') and (
            not isinstance(values['session_token'], str) or not values['session_token']):
        raise BusinessError('invalid_operation', 422)
    if key == ('commercial-pool', 'accounts', 'move_slot') and (
            not isinstance(values['slot_id'], str)
            or not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', values['slot_id'])):
        raise BusinessError('invalid_operation', 422)
