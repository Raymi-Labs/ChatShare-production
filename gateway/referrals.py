"""Personal referral presentation; campaign codes remain a separate contract."""
import io
import time
from urllib.parse import urlencode

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response

from gateway import admin
from gateway.user import _client_ip, _render_with_csrf, page_auth
from utils import benefits_view, mailer, promotions, ratelimit, referrals, user_csrf

router = APIRouter()


def registration_offer(ref='', code=''):
    friend = referrals.preview(ref) if ref else None
    campaign = None
    if code:
        now = int(time.time())
        candidate = next((c for c in promotions.list_campaigns() if c['code'] == code.strip().upper()), None)
        if candidate and candidate['status'] == 'active' and candidate['starts_at'] <= now < candidate['ends_at'] and (candidate['max_claims'] is None or candidate['claims'] < candidate['max_claims']):
            rules = candidate['rules']
            campaign = {'valid': True, 'name': candidate['name'], 'hours': rules['welcome_hours'], 'tier': rules['welcome_tier']}
        else:
            campaign = {'valid': False, 'message': '活动码无效、已结束或已领完。可以继续注册，之后在福利中心补填。'}
    offers = {'plus': 1}
    if friend and friend['valid']:
        rules = friend['rules']
        offers[rules['tier']] = max(offers.get(rules['tier'], 0), rules['invitee_hours'])
    if campaign and campaign['valid']:
        offers[campaign['tier']] = max(offers.get(campaign['tier'], 0), campaign['hours'])
    label = ' / '.join(tier.capitalize() + ' ' + benefits_view.duration(hours) for tier, hours in offers.items())
    return {'friend': friend, 'campaign': campaign, 'label': label}


def share_context(request, email):
    state = referrals.state(email)
    path = '/register?' + urlencode({'ref': state['code']}) if state.get('code') else ''
    link = mailer.link_base_url(request).rstrip('/') + path if path else ''
    rules = state['rules']
    copy = f"邀请你体验 Chat-Share：注册并验证邮箱可领 {rules['tier'].capitalize()} {rules['invitee_hours']} 小时，主动开启后才计时。{link}"
    return {'referral': state, 'referral_link': link, 'referral_copy': copy}


@router.get('/referrals/preview')
async def preview(request: Request):
    if not ratelimit.allow('referral-preview:' + _client_ip(request), 60):
        return JSONResponse({'message': '查询较频繁，请稍后再试。'}, status_code=429)
    return JSONResponse(registration_offer(str(request.query_params.get('ref', ''))[:80], str(request.query_params.get('code', ''))[:80]), headers={'Cache-Control': 'no-store'})


@router.get('/benefits/referral-qr.svg')
async def qr(request: Request):
    email, redirect = page_auth(request)
    if redirect:
        return redirect
    import qrcode
    from qrcode.image.svg import SvgPathImage
    ctx = share_context(request, email)
    if not ctx['referral_link']:
        return Response(status_code=403)
    output = io.BytesIO()
    qrcode.make(ctx['referral_link'], image_factory=SvgPathImage, border=4).save(output)
    return Response(output.getvalue(), media_type='image/svg+xml', headers={'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff'})


def _root():
    return ('/' + admin.api_prefix if admin.api_prefix else '') + '/admin/referrals'


def _page(request, error='', message='', status_code=200):
    query = str(request.query_params.get('query', ''))[:120]
    status = str(request.query_params.get('status', ''))[:40]
    if status not in ('unverified', 'waiting_success', 'rewarded', 'capped', 'retryable'):
        status = ''
    return _render_with_csrf(request, 'admin_referrals.html', {'nav_active': 'promotions', 'api_prefix': admin.api_prefix, 'referrals_root': _root(), 'referrals': referrals.admin_state(query=query, status=status), 'query': query, 'selected_status': status, 'error': error, 'message': message, 'date_text': benefits_view.date_text}, status_code=status_code)


async def admin_page(request: Request):
    admin.require_ip_whitelist(request)
    if not admin.is_admin_authorized(request):
        return RedirectResponse(admin.admin_login_path(), status_code=303)
    admin.require_admin_auth(request)
    return _page(request)


async def admin_write(request: Request):
    admin.require_admin_auth(request)
    form = await request.form()
    user_csrf.verify(request, form.get('csrf_token'))
    try:
        if request.url.path.endswith('/configure'):
            referrals.configure({'enabled': form.get('enabled') == 'true', 'tier': str(form.get('tier', 'plus')), 'invitee_hours': int(form.get('invitee_hours', '24')), 'inviter_hours': int(form.get('inviter_hours', '6')), 'activation_days': int(form.get('activation_days', '7')), 'max_rewards_per_user': int(form['max_rewards_per_user']) if form.get('max_rewards_per_user') else None}, actor='admin')
            return _page(request, message='规则已保存，仅对新建立的邀请关系生效。')
        referrals.retry(str(form.get('referral_id', '')), actor='admin', reason=str(form.get('reason', '')).strip())
        return _page(request, message='已按真实完成证据重新核对，不会重复发奖。')
    except (ValueError, LookupError, promotions.PromotionError) as exc:
        return _page(request, error=str(exc), status_code=400)


for prefix in ('', '/' + admin.api_prefix) if admin.api_prefix else ('',):
    router.add_api_route(prefix + '/admin/referrals', admin_page, methods=['GET'])
    for action in ('configure', 'retry'):
        router.add_api_route(prefix + '/admin/referrals/' + action, admin_write, methods=['POST'])
