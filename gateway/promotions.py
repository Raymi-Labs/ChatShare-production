"""Authenticated benefits and operator campaign/pool controls."""
from datetime import datetime, timezone, timedelta

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, RedirectResponse

from gateway import admin
from gateway.user import _render_with_csrf, page_auth
from utils import benefits_view, promotions as promo, promotion_pool, ratelimit, store, user_csrf

router = APIRouter()
BEIJING = timezone(timedelta(hours=8))


def _root():
    return ('/' + admin.api_prefix if admin.api_prefix else '') + '/admin/promotions'


date_text = benefits_view.date_text


def _page(request, email, *, message='', error='', status_code=200, code=None, campaign_id=None):
    from utils import referrals
    referrals.verified(email)
    ctx = benefits_view.context(email,
        code=str(request.query_params.get('code', ''))[:80] if code is None else code,
        campaign_id=str(request.query_params.get('campaign_id', '')) if campaign_id is None else campaign_id,
        message=message, error=error)
    tab = 'invite' if request.query_params.get('tab') == 'invite' else 'claim'
    from gateway.referrals import share_context
    invite = share_context(request, email) if tab == 'invite' else {}
    return _render_with_csrf(request, 'benefits.html', {
        'email': email, 'nav_active': 'benefits', 'benefit_tab': tab, **ctx, **invite,
    }, status_code=status_code)


@router.get('/benefits')
async def benefits_page(request: Request):
    email, redirect = page_auth(request)
    if redirect:
        return redirect
    try:
        return _page(request, email)
    except store.StoreError:
        return _render_with_csrf(request, 'benefits_unavailable.html', {
            'email': email, 'nav_active': 'benefits', 'error': '暂时无法读取福利，请重试。',
        }, status_code=503)


async def benefit_write(request: Request):
    email, redirect = page_auth(request)
    if redirect:
        return redirect
    form = await request.form()
    user_csrf.verify(request, form.get('csrf_token'))
    code = str(form.get('code') or '').strip()[:80]
    campaign_id = str(form.get('campaign_id') or '')
    return_to = '/dashboard' if form.get('return_to') == '/dashboard' else '/benefits'

    async def render(*, message='', error='', status_code=200):
        if return_to == '/dashboard':
            if status_code == 200 and request.headers.get('X-Benefits-Request') != '1':
                return RedirectResponse('/dashboard', status_code=303, headers={'Cache-Control': 'no-store'})
            from gateway.saas import dashboard_page
            request.state.benefits_feedback = dict(message=message, error=error, campaign_id=campaign_id)
            response = await dashboard_page(request)
            response.status_code = status_code
            return response
        return _page(request, email, message=message, error=error,
                     status_code=status_code, code=code, campaign_id=campaign_id)

    if not ratelimit.allow('benefits:' + email, 30):
        return await render(error='操作较频繁，请稍后重试。', status_code=429)
    action = request.url.path.rsplit('/', 1)[-1]
    try:
        if action == 'redeem':
            result = promo.redeem(email, code)
            selected = result.get('campaign') or {}
            campaign_id = selected.get('id', '')
            rules = result.get('rules') or benefits_view.LEGACY_RULES
            remaining = result.get('newcomer_remaining_seconds', rules['welcome_hours'] * 3600)
            message = (rules['welcome_tier'].capitalize() + ' 礼包已领取，可用时长 ' + benefits_view.duration(remaining / 3600) + '。同档新人体验已合并，已使用时长不重复赠送；准备好后主动开启。'
                       if remaining else '活动资格已领取。新人礼包按总时长合并，不重复增加时长；已有权益与奖励不受影响。')
        elif action == 'activate':
            result = promo.activate(email, str(form.get('reward_id') or ''))
            activated = next((reward for reward in result['rewards'] if reward['id'] == str(form.get('reward_id') or '')), {})
            entry = next((entry for entry in result['entries'] if entry['tier'] == activated.get('tier')), None)
            if entry and form.get('continue') == 'chat':
                if request.headers.get('X-Benefits-Request') == '1':
                    return JSONResponse({'entry_url': entry['entry_url']}, headers={'Cache-Control': 'no-store'})
                return RedirectResponse(entry['entry_url'], status_code=303, headers={'Cache-Control': 'no-store'})
            message = ('奖励已开启，到期：' + date_text(entry['expires_at']) + '（北京时间）。可直接进入聊天。' if entry
                       else '你已有同档付费权益，奖励已保留，付费套餐结束后可恢复，不会并行消耗。')
        else:
            selectors = {'campaign_id': campaign_id} if campaign_id else {}
            before = promo.state(email, **selectors)
            result = promo.checkin(email, **selectors)
            count = len(result['signins'])
            if count == len(before['signins']):
                message = '今日已签到，奖励没有重复发放。'
            else:
                old_ids = {reward['id'] for reward in before['rewards']}
                earned = [reward for reward in result['rewards'] if reward['id'] not in old_ids]
                parts = []
                for reward in earned:
                    label = reward['tier'].capitalize() + ' ' + benefits_view.duration(reward['seconds'] / 3600)
                    entry = next((entry for entry in result['entries'] if entry['tier'] == reward['tier']), None)
                    if reward.get('blocked_by_paid'):
                        parts.append(label + '已保留，付费套餐结束后可恢复')
                    elif reward['status'] in ('active', 'applied') and entry:
                        parts.append(label + '已增加，到期：' + date_text(entry['expires_at']) + '（北京时间）')
                    else:
                        parts.append(label + '已到账，待开启，开启后才计时；开启期限：' + date_text(reward.get('activate_before')) + '（北京时间）')
                message = '签到成功。' + '；'.join(parts) + '。'
    except promo.PromotionError as exc:
        return await render(error=str(exc), status_code=400)
    except store.StoreError:
        return _render_with_csrf(request, 'benefits_unavailable.html', {
            'email': email, 'nav_active': 'benefits',
            'error': '暂时无法确认操作结果，请核对奖励后重试；不会重复发奖。',
        }, status_code=503)
    return await render(message=message)


for action in ('redeem', 'activate', 'checkin'):
    router.add_api_route('/benefits/' + action, benefit_write, methods=['POST'])


def _admin_page(request, *, error='', message='', status_code=200):
    campaigns = promo.list_campaigns()
    selected = str(request.query_params.get('campaign_id') or '')
    records = promo.campaign_records(selected) if selected else []
    accounts = promotion_pool.list_accounts()
    return _render_with_csrf(request, 'admin_promotions.html', {
        'nav_active': 'promotions', 'api_prefix': admin.api_prefix, 'promotions_root': _root(),
        'campaigns': campaigns, 'records': records, 'selected': selected, 'accounts': accounts,
        'error': error, 'message': message, 'date_text': date_text,
    }, status_code=status_code)


async def admin_page(request: Request):
    admin.require_ip_whitelist(request)
    if not admin.is_admin_authorized(request):
        return RedirectResponse(admin.admin_login_path(), status_code=303)
    admin.require_admin_auth(request)
    return _admin_page(request)


def _timestamp(value):
    # Operator inputs are explicitly Beijing time, independent of server/browser zone.
    return int(datetime.fromisoformat(str(value)).replace(tzinfo=BEIJING).timestamp())


async def admin_write(request: Request):
    admin.require_admin_auth(request)
    form = await request.form()
    user_csrf.verify(request, form.get('csrf_token'))
    action = request.url.path.rsplit('/', 1)[-1]
    try:
        if action == 'create':
            promo.create_campaign(str(form.get('name') or ''), code=str(form.get('code') or '').strip() or None,
                starts_at=_timestamp(form.get('starts_at')), ends_at=_timestamp(form.get('ends_at')),
                max_claims=int(form['max_claims']) if form.get('max_claims') else None,
                rules={
                    'welcome_tier': str(form.get('welcome_tier') or 'plus'),
                    'welcome_hours': int(form.get('welcome_hours') or 168),
                    'activation_days': int(form.get('activation_days') or 7),
                    'checkin_enabled': form.get('checkin_enabled', 'true') == 'true',
                    'first_purchase_enabled': form.get('first_purchase_enabled', 'true') == 'true',
                }, eligibility_group=str(form.get('eligibility_group') or 'newcomer'),
                audience=str(form.get('audience') or 'never_paid'),
                public=form.get('public', 'true') == 'true',
                source_label=str(form.get('source_label') or ''),
                source_url=str(form.get('source_url') or ''))
        elif action == 'status':
            promo.set_campaign_status(str(form.get('campaign_id') or ''), str(form.get('status') or ''))
        elif action == 'pool':
            promotion_pool.set_purpose(str(form.get('account_id') or ''), str(form.get('purpose') or ''))
    except (ValueError, LookupError, promo.PromotionError) as exc:
        return _admin_page(request, error=str(exc) or '请检查日期、领取上限及账号用途。', status_code=400)
    except store.StoreError:
        return _admin_page(request, error='保存失败，请刷新核对当前状态后重试。', status_code=503)
    return RedirectResponse(_root() + ('#pool' if action == 'pool' else ''), status_code=303,
                            headers={'Cache-Control': 'no-store'})


for prefix in ('', '/' + admin.api_prefix) if admin.api_prefix else ('',):
    router.add_api_route(prefix + '/admin/promotions', admin_page, methods=['GET'])
    for action in ('create', 'status', 'pool'):
        router.add_api_route(prefix + '/admin/promotions/' + action, admin_write, methods=['POST'])
