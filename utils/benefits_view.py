"""Read-only presentation shared by the overview and benefits page."""
from datetime import datetime, timedelta, timezone
import time

from utils import promotions

BEIJING = timezone(timedelta(hours=8))
LEGACY_RULES = dict(welcome_tier='plus', welcome_hours=168, activation_days=7,
    checkin_enabled=True, checkin_days=14, checkin_limit=7, checkin_hours=2,
    milestones={'3': 6, '7': 24}, first_purchase_enabled=True, first_purchase_days=30)


def date_text(value):
    return datetime.fromtimestamp(int(value), BEIJING).strftime('%Y-%m-%d %H:%M') if value else '—'


def duration(hours):
    return f'{hours // 24:g}天' if hours and hours % 24 == 0 else f'{hours:g}小时'


def project(state, now=None):
    """Never writes the reward ledger or infers eligibility from missing data."""
    now = int(time.time()) if now is None else now
    campaign = state.get('campaign') or {}
    claim = state.get('claim') or {}
    rules = {**LEGACY_RULES, **(state.get('rules') or campaign.get('rules') or {})}
    count = len(state.get('signins', []))
    pending, history = [], []
    for reward in state.get('rewards', []):
        row = dict(reward)
        status = row['status']
        deadline = row.get('expires_at') if status == 'active' else row.get('activate_before')
        if status in ('pending', 'paused', 'active') and deadline and now >= deadline:
            status = 'expired'
        row.update(display_status=status, hours=(row.get('remaining_seconds', row['seconds'])
                   if status == 'paused' else row['seconds']) / 3600)
        (pending if status in ('pending', 'paused', 'queued') else history).append(row)
    pending.sort(key=lambda r: (r['tier'] != 'pro', r.get('activate_before') or 0))
    usable = [r for r in pending if not r.get('blocked_by_paid') and r['display_status'] != 'queued']
    # The welcome grant starts participation. Then prioritize urgent grants and Pro.
    welcome = next((r for r in usable if r.get('kind') == 'welcome' and not r.get('started_at')
                    and r.get('campaign_id', campaign.get('id')) == campaign.get('id') and not claim.get('started_at')), None)
    urgent = sorted([r for r in usable if (r.get('activate_before') or now + 86401) <= now + 86400],
                    key=lambda r: (r.get('activate_before') or 0, r['tier'] != 'pro'))
    reward = welcome or (urgent[0] if urgent else None) or next((r for r in usable if r['tier'] == 'pro' or r['display_status'] == 'paused'), None)
    next_pro = rules['milestones'].get(str(count + 1), 0)
    next_milestone = next(((int(number), hours) for number, hours in sorted(rules['milestones'].items(), key=lambda item: int(item[0])) if int(number) > count), None)
    checkin_label = f"签到，Plus +{rules['checkin_hours']:g}小时" + (f' + Pro {next_pro:g}小时' if next_pro else '')
    view = dict(now=now, rules=rules, pending=pending, history=history, all_rewards=pending + history, count=count,
                welcome_label=duration(rules['welcome_hours']) + ' ' + rules['welcome_tier'].capitalize(),
                checkin_label=checkin_label, milestone=next_pro, reward=None,
                badge='', kind='compact', title='福利中心 · 查看记录与规则', detail='',
                campaign_id=campaign.get('id', ''), campaign_name=campaign.get('name', ''),
                signature='idle', entry=None, next_milestone=next_milestone)
    if reward:
        view.update(kind='activate', reward=reward, badge='待开启',
                    title=f"{duration(reward['hours'])} {reward['tier'].capitalize()} 已到账，尚未计时" if reward['display_status'] == 'pending' else f"{reward['tier'].capitalize()} 福利可恢复",
                    detail='成功开启后连续计时，关闭页面不会暂停。', signature=reward['id'])
    elif state.get('can_checkin') and rules['checkin_enabled']:
        view.update(kind='checkin', badge='可签到', title=checkin_label.replace('签到，', '今日签到，'),
                    detail=f"已完成 {count} / {rules['checkin_limit']} 次，不要求连续。", signature=f"{campaign.get('id')}:{count}")
    elif usable:
        reward = usable[0]
        view.update(kind='activate', reward=reward, badge='待开启', title=f"{duration(reward['hours'])} {reward['tier'].capitalize()} 待开启", detail='成功开启后连续计时，关闭页面不会暂停。', signature=reward['id'])
    elif pending:
        view.update(title='福利已保留，付费套餐结束后可恢复', detail='可在福利中心核对每笔奖励的保留期限。')
    elif state.get('participating') and claim.get('started_at'):
        if rules['checkin_enabled']:
            if count >= rules['checkin_limit']:
                view['title'] = f"本轮 {rules['checkin_limit']} 次签到已完成"
            elif now >= (claim.get('checkin_deadline') or now):
                view['title'] = '本轮签到已结束'
            else:
                view['title'] = f"今日已签到 · {count}/{rules['checkin_limit']}次"
        elif state.get('entries'):
            view['title'] = '活动体验使用中'
    elif claim and not claim.get('started_at') and now >= (claim.get('activation_deadline') or now):
        view.update(title='本轮礼包开启期限已过', detail='已领取的礼包未在期限内开启；其他奖励仍按各自期限使用。')
    elif state.get('eligible') and campaign:
        view.update(kind='redeem', badge='可领取', title=view['welcome_label'] + '体验',
                    detail='填写活动码领取 · 开启后计时', signature=campaign['id'])
    elif not campaign and not state.get('rewards'):
        view.update(title='暂无可领取活动')
    if state.get('entries'):
        view['entry'] = state['entries'][0]
    return view


def context(email, *, campaign_id='', code='', message='', error=''):
    selectors = {key: value for key, value in dict(campaign_id=campaign_id, code=code).items() if value}
    state = promotions.state(email, **selectors)
    view = project(state)
    return dict(benefits=state, benefit_view=view, now=view['now'], date_text=date_text,
                code=code, message=message, error=error)
