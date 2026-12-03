"""Read-only operational observations, a short QQ digest and dated snapshots."""
import json
import os
from pathlib import Path
import re
import sqlite3
from tempfile import NamedTemporaryFile

from contracts import is_synthetic_feedback

ADMIN = 'https://chatshare.tv/manage/ops-report/'
ROOT = Path('/opt/chatshare-bot/daily-reports')
MAX_BYTES = 256 * 1024
FRESH_SECONDS = 8 * 3600
RULES = {
    'C01': ('today', '商业站 · 活动奖励待处理', '到统一后台「首购与邀请活动」核对来源订单与原操作记录；不要重复补时。'),
    'O01': ('urgent', '商业站 · 已收款待处理', '核对支付流水和开通结果；不要重复收款或发放权益。'),
    'A01': ('urgent', '商业站 · 会话失效', '复核受影响账号；确认失效后补登录，再验证恢复。'),
    'A02': ('today', '商业站 · 账号待复测', '在商业号池复测，区分探测异常和真实掉线。'),
    'A03': ('urgent', '公益站 · 会话失效', '复核该号是否仍在服务，确认失效后补登录并复测。'),
    'A04': ('today', '公益站 · 账号待复测', '在公益号池核查探测时间和失败阶段。'),
    'S01': ('urgent', '服务器 · 磁盘空间不足', '定位增长目录并安排释放空间，不直接删除业务文件。'),
    'S02': ('urgent', '服务器 · 本地备份超时', '核对备份任务、最近产物与异地投递。'),
    'S03': ('urgent', '服务器 · 证书临近到期', '核查续签任务并验证实际对外证书。'),
    'S04': ('today', '服务器 · 服务失败记录', '先核对是否为仍在使用的服务，再处理。'),
    'F01': ('today', '公益站 · 用户反馈待分诊', '先看新增反馈，核对重复问题后集中处理。'),
}
STATES = frozenset(('ok', 'session_dead', 'api_mismatch', 'anonymous_credential',
                    'unchecked', 'timeout', 'unreachable', 'slot_unreachable', 'tier_mismatch'))


def reference(value):
    # References are bounded IDs, never contact details or free-form diagnostics.
    return value if isinstance(value, str) and re.fullmatch(r'[a-zA-Z0-9_-]{1,80}', value) else '未提供编号'


def campaign_attention(db, now):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='campaign_rewards'").fetchone():
        return []
    rows=db.execute("""SELECT id,state,error_code FROM campaign_rewards
        WHERE state IN ('review','blocked','frozen') OR (state='executing' AND updated_at<?)
        OR (state='applied' AND error_code!='') ORDER BY created_at LIMIT 50""",(now-300,)).fetchall()
    labels={'review':'待人工核验','blocked':'缺库存待安排','frozen':'退款或争议待核验','executing':'发放超时待核验','applied':'已发奖励来源待核验'}
    result=[f'奖励 {reference(rid)} · {labels.get(state,"待核验")}' for rid,state,error in rows]
    if db.execute("SELECT 1 FROM campaign_reviews WHERE state='late_paid' LIMIT 1").fetchone():
        result.append('已关闭活动订单出现晚付；核对承诺与预算后再开放新增')
    return result


def collect(report):
    now, stamp = report.NOW, report.NOW_ET
    sources, evidence, facts, identities = {}, {}, {}, {}
    alerts = []

    def add(code, records, *, level=None, impact=None, members=None):
        if not records:
            return
        priority, title, action = RULES[code]
        alerts.append(dict(code=code, priority=level or priority, title=title, action=action,
                           count=len(records), impact=impact or len(records), evidence=records[:40]))
        identities[code] = sorted(set(members if members is not None else records))

    def db_source(name, path, fn):
        try:
            with report.ro(path) as db:
                db.execute('BEGIN')
                fn(db)
            sources[name] = True
        except (OSError, sqlite3.Error):
            sources[name] = False

    def pool(db, public):
        rows = db.execute("""SELECT a.account_id,a.slot_id,COALESCE(h.state,'unchecked'),h.checked_at
            FROM accounts a LEFT JOIN account_health h USING(account_id)
            WHERE a.status='active' AND a.purpose<>'off' ORDER BY a.account_id""").fetchall()
        failed, review, dead_ids, review_ids = [], [], [], []
        for aid, slot, state, checked in rows:
            if checked and checked > 10**11:
                checked //= 1000
            fresh = bool(checked and 0 <= now - checked <= FRESH_SECONDS)
            if fresh and state == 'ok':
                continue
            why = '观测过期或未探测' if not fresh else (state if state in STATES else '其他探测异常')
            at = report.datetime.fromtimestamp(checked, report.ET).strftime('%m-%d %H:%M') if checked else '无'
            line = f'账号 {reference(aid)} · 槽位 {reference(slot)} · {why} · 美东 {at}'
            if fresh and state == 'session_dead':
                failed.append(line); dead_ids.append(reference(aid))
            else:
                review.append(line); review_ids.append(reference(aid)+':'+why)
        add('A03' if public else 'A01', failed, members=dead_ids)
        add('A04' if public else 'A02', review, members=review_ids)
        facts['公益号池' if public else '商业号池'] = f'启用 {len(rows)} · 会话失效 {len(failed)} · 待复测 {len(review)}'

    def business(db):
        rows = db.execute("""SELECT id,status FROM orders
            WHERE (status='paid_pending' AND paid_at<=?) OR status='refund_pending'
            ORDER BY id""", (now-300,)).fetchall()
        paid, num = report.paid(db, report.day(1), report.day(0))
        week, week_count = report.paid(db, report.day(8), report.day(1))
        total, total_count = report.paid(db, 0, now+1)
        registrations = report.q1(db, "SELECT count(*) FROM users WHERE created_at>=? AND created_at<?",
                                  (report.day(1),report.day(0)))
        pending = report.q1(db, "SELECT count(*) FROM orders WHERE status='pending_payment'")
        expired = report.q1(db, "SELECT count(*) FROM entitlements WHERE status='active' AND expires_at<?", (now,))
        expiry = report.q1(db, "SELECT count(*) FROM entitlements WHERE status='active' AND expires_at BETWEEN ? AND ?", (now,now+3*86400))
        add('O01', [f'订单 {reference(i)} · '+('待开通' if s=='paid_pending' else '待退款核对') for i,s in rows])
        add('C01',campaign_attention(db,now))
        facts['昨日入账（美东）'] = f'{report.yuan(paid)} · {num} 笔'
        facts['此前 7 日日均入账'] = f'{report.yuan(week/7)} · {week_count/7:.1f} 笔'
        facts['累计入账'] = f'{report.yuan(total)} · {total_count} 笔'
        facts['注册与订单'] = f'昨日注册 {registrations} · 当前待付款 {pending}'
        facts['权益参考'] = f'历史过期 {expired}（不代表仍可访问）· 3 天内到期 {expiry}'

    def public(db):
        rows = db.execute("SELECT id,created_at,description,is_test FROM pb_feedback WHERE status='new' ORDER BY created_at DESC,id").fetchall()
        refs = [f'反馈 {reference(i)} · 美东 {report.datetime.fromtimestamp(at, report.ET):%m-%d %H:%M}'
                for i,at,d,test in rows if not test and not is_synthetic_feedback(d)]
        tk = report.task_counts(db, now-86400, now)
        pool(db, True)
        add('F01', refs)
        facts['公益任务（过去 24 小时启动）'] = f"完成 {tk['completed']} · 失败 {tk['failed']} · 取消 {tk['cancelled']} · 未结束 {tk['unfinished']}"
        facts['公益反馈'] = f'待分诊 {len(refs)} · 测试反馈 {len(rows)-len(refs)}'

    def commercial_pool(db):
        stale = report.q1(db, "SELECT count(*) FROM commerce_reservations WHERE state='reserved' AND reserved_until<?", (now,))
        pool(db, False)
        facts['历史过期预占'] = f'{stale} 条（已不占席位）'

    def telemetry(db):
        hi = now // 3600 * 3600
        rollup, errors = report.rollup(db, hi-86400, hi)
        for kind, label in [('upstream','上游'),('ingress','入口原始事件'),('ws','WebSocket 关闭'),('send','发送终态（含取消）')]:
            total, failed = rollup.get(kind, (0,0))
            facts[label+'（24 个完整小时）'] = f'{total:,} 次 · 原口径失败 {failed:,} 次' if total else '无可用样本'
        if not rollup:
            raise sqlite3.OperationalError('no_telemetry')
        facts['主要失败分类'] = '；'.join(f'{reference(cat)}/{reference(kind)} {count}' for cat,kind,count in errors) or '未观察到'
        facts['遥测说明'] = '历史入口原始事件可含正常 WebSocket 关闭或重复拒绝；原始失败事件不等于用户故障。'

    db_source('商业订单', report.B, business)
    db_source('商业号池', report.M, commercial_pool)
    db_source('公益站', report.P, public)
    db_source('服务遥测', report.T, telemetry)

    try:
        used = report.shutil.disk_usage('/')
        percent = used.used * 100 // (used.used + used.free)
        facts['磁盘'] = f'{percent}% · 剩余 {used.free >> 30} GiB'
        if percent >= 80:
            add('S01', [facts['磁盘']], level='urgent' if percent >= 90 else 'today', impact=percent//5, members=['root'])
        sources['磁盘'] = True
    except OSError:
        sources['磁盘'] = False
    try:
        age = report.backup_age_hours(report.BK, now)
    except OSError:
        age = None
    sources['本地备份'] = age is not None
    facts['本地备份'] = '未确认；异地投递和恢复另行核验' if age is None else f'{age:.0f} 小时前；不代表异地投递或恢复可用'
    if age is not None and age > 26:
        add('S02', [facts['本地备份']], impact=int(age//24), members=['local-backup'])

    days = report.cert_days()
    sources['证书'] = days is not None and 'openssl' not in report.COLLECTION_ERRORS
    if days is not None:
        facts['最早证书到期'] = f'{days} 天后'
        if days <= 14:
            add('S03', [facts['最早证书到期']], level='urgent' if days <= 7 else 'today',
                impact=3 if days <= 3 else 2 if days <= 7 else 1, members=['certificate'])
    units = report.sh(['systemctl','--failed','--plain','--no-legend','--no-pager']).splitlines()
    units = sorted({reference(row.split()[0].replace('.service','')) for row in units if row.split() and row.split()[0].endswith('.service')})
    sources['系统服务'] = 'systemctl' not in report.COLLECTION_ERRORS
    if sources['系统服务']:
        facts['失败服务记录'] = str(len(units))
        # Failed transient leftovers stay in details unless a persistent service is in scope.
        actionable = [name for name in units if name in ('nginx','docker','chatshare-daily-report','chatshare-weekly-report')]
        add('S04', actionable)
        evidence['其他失败服务记录（未确认业务受影响）'] = [name for name in units if name not in actionable][:40]
    w = report.wear()
    facts['SSD 耐久消耗'] = report.wear_text(w)
    sources['SSD'] = bool(w)
    order = {code: idx for idx,code in enumerate(RULES)}
    alerts.sort(key=lambda item: (item['priority'] != 'urgent', order[item['code']]))
    return dict(version=1, day=stamp.strftime('%Y-%m-%d'), generated=stamp.strftime('%Y-%m-%d %H:%M %Z'),
                items=alerts, subjects=identities, unknown=[key for key,ok in sources.items() if not ok],
                facts=facts, evidence=evidence)


def group_text(snapshot, previous=None, base=ADMIN):
    old = {item['code']:item for item in (previous or {}).get('items', [])}
    old_members = (previous or {}).get('subjects', {})
    unchanged, changed = [], []
    for item in snapshot['items']:
        code = item['code']
        before = old.get(code, {})
        members = snapshot['subjects'][code]
        fresh = (code not in old or item['priority'] != before.get('priority') or item['impact'] > before.get('impact', 0)
                 or not set(members).issubset(old_members.get(code, [])))
        (changed if fresh else unchanged).append(item)
    lines = [f"ChatShare 运维 · {snapshot['day']} 美东"]
    if changed:
        for n, item in enumerate(changed[:3], 1):
            priority = '先处理' if item['priority']=='urgent' else '今天跟进'
            lines.append(f"{n}. {priority}｜{item['title']} {item['count']} 项：{item['action']} [{item['code']}]")
        if len(changed)>3:
            lines.append(f'另有 {len(changed)-3} 项新增或变化，见后台。')
    if unchanged:
        urgent = sum(i['priority']=='urgent' for i in unchanged)
        lines.append(f'仍有 {len(unchanged)} 类待办未结'+(f'（含 {urgent} 类优先事项）' if urgent else '')+'，见后台。')
    if snapshot['unknown']:
        lines.append('无法确认：'+'、'.join(snapshot['unknown'])+'。请核对采集。')
    elif not snapshot['items']:
        lines.append('今日无需人工处理。')
    lines.append('查看详情：'+base+snapshot['day'])
    return '\n'.join(lines)


def read(path):
    try:
        with path.open('rb') as f:
            raw = f.read(MAX_BYTES+1)
        if len(raw) > MAX_BYTES:
            raise ValueError('snapshot too large')
        return json.loads(raw)
    except FileNotFoundError:
        return None


def publish(path, value, mode):
    raw = json.dumps(value, ensure_ascii=False, separators=(',',':')).encode()
    if len(raw) > MAX_BYTES:
        raise ValueError('snapshot too large')
    with NamedTemporaryFile(dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            os.fchmod(f.fileno(), mode)
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
            os.replace(tmp,path)
        finally:
            tmp.unlink(missing_ok=True)


def prepare(report, root=ROOT, *, prepare_only=False):
    """Caller serializes scheduling. Keep published/linked data stable on retry."""
    day = report.NOW_ET.strftime('%Y-%m-%d')
    target = root/(day+'.json')
    if prepare_only:
        # Test/initial load does not freeze a future scheduled report.
        snapshot = collect(report)
        publish(root/'preview.json', snapshot, 0o640)
        return snapshot
    snapshot = read(target)
    if snapshot is None:
        snapshot = collect(report)
        publish(target,snapshot,0o640)
    return snapshot


def deliver(report, send, root=ROOT):
    import fcntl
    with (root/'.send.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        marker = root/'.last-sent.json'
        previous = read(marker)
        today = report.NOW_ET.strftime('%Y-%m-%d')
        if previous and previous.get('day') == today:
            return False
        # Deploy and verify the authenticated reader before enabling this sender.
        snapshot = prepare(report, root)
        response = send(group_text(snapshot, previous))
        if not isinstance(response, dict) or not response.get('id'):
            raise RuntimeError('qq_delivery_unconfirmed')
        publish(marker,{key:snapshot[key] for key in ('day','items','subjects')},0o600)
        return True
