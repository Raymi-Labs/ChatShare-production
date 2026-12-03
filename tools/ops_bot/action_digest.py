"""Read-only operational observations, a short QQ digest and dated snapshots."""
import json
import os
import re
import sqlite3
import subprocess
from datetime import datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.request import urlopen

from contracts import is_synthetic_feedback

ADMIN = 'https://chatshare.tv/manage/ops-report/'
ROOT = Path('/opt/chatshare-bot/daily-reports')
MAX_BYTES = 256 * 1024
FRESH_SECONDS = 8 * 3600
SERVICES = {
    'chatshare-public-production-site-1': '公益站',
    'chatshare-public-production-mirror-1': '公益镜像',
    'commercial-production-site': '商业站',
    'commercial-production-control': '商业控制层',
    'commercial-production-mirror': '商业镜像',
}
# Operator-verified summaries, keyed by exact production revision.
RELEASE_NOTES = {
    '09b2dcef731636e96b2b73450223af711c655790': '公益站：主动释放或额度到期，不等任务结束，立即腾位并停表。',
    '5f648e328ed6355fec1029ab96c74bc2ea309917': '公益站：席位目录改为紧凑列表，详细额度规则可单独查看。',
    '340bef4bf31f18bd360db9301432216b1dce7c09': '公益站：启用时长额度，入席前可看时限，会话内可看剩余时间。',
    'be6dd46776a4520867359024854187d78b830f06': '商业控制层：上线跨站封禁与席位回收。',
}
RULES = {
    'C01': ('today', '商业站 · 活动奖励待处理', '到统一后台「首购与邀请活动」核对来源订单与原操作记录；不要重复补时。'),
    'O01': ('urgent', '商业站 · 已收款待处理', '核对支付流水和开通结果；不要重复收款或发放权益。'),
    'A01': ('urgent', '商业站 · 账号会话失效', '先核对付费用户影响，再补登录或换席。'),
    'N01': ('urgent', '商业站 · 出口链路待定位', '先查出口和关联槽位，不逐号补登录。'),
    'N02': ('today', '公益站 · 出口链路待定位', '先查出口和关联槽位，核对是否损失供给。'),
    'V01': ('today', '商业站 · 槽位观测异常', '复核运行环境与同步，区分不能接新单和已有用户中断。'),
    'V02': ('today', '公益站 · 槽位观测异常', '复核运行环境与同步，确认是否影响席位供给。'),
    'U01': ('urgent', '公网入口复核', '从外部复核页面和入口线路；单点探测失败不等于全站故障。'),
    'A02': ('today', '商业站 · 账号待复测', '在商业号池复测，区分探测异常和真实掉线。'),
    'A05': ('urgent', '商业站 · 账号套餐核验失败', '账号页面可达但套餐或身份验证不通过；不要先补登录，先查套餐层，再决定是否换号或暂停分配。'),
    'A06': ('today', '公益站 · 账号套餐核验失败', '账号页面可达但套餐或身份验证不通过；在公益号池复核套餐状态。'),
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


def runtime_json(args):
    try:
        result = subprocess.run(['docker', *args], capture_output=True, text=True, timeout=8, check=True)
        return json.loads(result.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def deployed():
    # Do not inspect environment, configuration or mounts.
    template = '{{json .Name}} {{json (index .Config.Labels "org.opencontainers.image.revision")}} {{json .State.StartedAt}} {{json .State.Running}}'
    try:
        result = subprocess.run(['docker','inspect','--format',template,*SERVICES],
                                capture_output=True,text=True,timeout=8,check=True)
        rows = {}
        for line in result.stdout.splitlines():
            name, revision, started, running = map(json.loads,line.split(' '))
            if not running or not re.fullmatch(r'[a-f0-9]{40}',revision or ''):
                return None
            rows[name.lstrip('/')] = [revision, started]
        return rows if rows.keys()==SERVICES.keys() else None
    except (OSError, subprocess.SubprocessError, ValueError, TypeError):
        return None


def capacity(public, now):
    container = next(iter(SERVICES)) if public else 'commercial-production-control'
    db = 'public.sqlite3' if public else 'mirror.sqlite3'
    state = '/public-state/' if public else '/state/'
    common = ('import json,sqlite3,sys\n'
              f'c=sqlite3.connect("file:{state}{db}?mode=ro",uri=True,timeout=3)\n'
              'c.row_factory=sqlite3.Row\nc.execute("pragma query_only=1")\nc.execute("BEGIN")\nat=int(sys.argv[1])\n')
    if public:
        code = 'from carpool.public_benefit import capacity_on\nprint(json.dumps(capacity_on(c,at)))'
    else:
        code = ('from mirror_control.commerce import capacity_on\n'
                'print(json.dumps({t:{p:capacity_on(c,"",t,p,at) for p in ("shared_3","shared_5")} for t in ("plus","pro")}))')
    return runtime_json(['exec',container,'python','-B','-c',common+code,str(now)])


def capacities(public, now):
    raw = capacity(public, now)
    try:
        if public:
            counts = [(t, raw[t]['free'], raw[t]['total']) for t in ('free','plus','pro')]
        else:
            counts = [(f'{t} {p[-1]}人', raw[t][p]['available_seats'], raw[t][p]['total_seats'])
                      for t in ('plus','pro') for p in ('shared_3','shared_5')]
        if all(type(f) is int and type(n) is int and 0<=f<=n for _,f,n in counts):
            return counts
    except (TypeError, KeyError):
        pass
    return None


def entry_pages():
    pages = {'公益席位': ('https://public.chatshare.tv/', '公益席位'),
             '商业首页': ('https://chatshare.tv/', 'ChatShare')}
    result = {}
    for name,(url,marker) in pages.items():
        try:
            with urlopen(url, timeout=5) as reply:
                result[name] = (reply.status==200 and reply.geturl()==url and
                                marker.encode() in reply.read(48*1024))
        except (OSError, ValueError):
            result[name] = False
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
        rows = db.execute("""SELECT a.account_id,a.slot_id,COALESCE(h.state,'unchecked'),h.checked_at,
            a.egress_id,s.last_synced_at,s.status,s.schedulable,s.chrome_ready,s.last_error
            FROM accounts a LEFT JOIN account_health h USING(account_id)
            LEFT JOIN slot_snapshots s ON s.slot_id=a.slot_id
            WHERE a.status='active' AND a.purpose<>'off' ORDER BY a.account_id""").fetchall()
        failed, review, dead_ids, review_ids = [], [], [], []
        network, net_slots, slot_issues = {}, set(), {}
        mismatch, mismatch_ids = [], []
        stale = 0
        for aid, slot, state, checked, egress, synced, vm, schedulable, chrome, error in rows:
            if slot and (not synced or not 0 <= now-synced < 900 or vm!='running' or not schedulable or not chrome or error):
                slot_issues[slot] = '槽位 '+reference(slot)+' · 观测过期、缺失或运行未就绪'
            if checked and checked > 10**11:
                checked //= 1000
            fresh = bool(checked and 0 <= now - checked <= FRESH_SECONDS)
            if fresh and state == 'ok':
                continue
            stale += int(not fresh or state=='unchecked')
            why = '观测过期或未探测' if not fresh else (state if state in STATES else '其他探测异常')
            at = report.datetime.fromtimestamp(checked, report.ET).strftime('%m-%d %H:%M') if checked else '无'
            line = f'账号 {reference(aid)} · 槽位 {reference(slot)} · {why} · 美东 {at}'
            if fresh and state == 'session_dead':
                failed.append(line); dead_ids.append(reference(aid))
            elif fresh and state in ('unreachable','slot_unreachable'):
                network.setdefault(egress or '', []).append(line)
                if slot:
                    net_slots.add(slot)
            elif fresh and state in ('api_mismatch', 'anonymous_credential', 'tier_mismatch'):
                mismatch.append(line); mismatch_ids.append(reference(aid)+':'+state)
            else:
                review.append(line); review_ids.append(reference(aid)+':'+why)
        net = [line for records in network.values() for line in records]
        affected = len(set(network)-{''})
        code = 'N02' if public else 'N01'
        add(code, net)
        if net:
            scope = f'，涉及 {affected} 个已关联出口' if affected else '，未关联到出口'
            alerts[-1]['summary'] = f'{len(net)} 个账号探测不可达{scope}；尚未确认故障层与用户影响。'
        slots = [line for sid,line in slot_issues.items() if sid not in net_slots]
        add('V02' if public else 'V01', slots)
        add('A03' if public else 'A01', failed, members=dead_ids)
        if failed:
            alerts[-1]['summary'] = f'{len(failed)} 个账号会话失效。'
        add('A04' if public else 'A02', review, members=review_ids)
        if review and stale:
            alerts[-1]['summary'] = f'{len(review)} 个账号待复测，其中 {stale} 个观测过期或缺失。'
        add('A06' if public else 'A05', mismatch, members=mismatch_ids)
        if mismatch:
            alerts[-1]['summary'] = (f'{len(mismatch)} 个账号页面可达但套餐或身份核验未通过'
                                     f'（api_mismatch/anonymous_credential/tier_mismatch）；'
                                     f'先查套餐层，不直接补登录。')
        facts['公益号池' if public else '商业号池'] = (
            f'启用 {len(rows)} · 会话失效 {len(failed)} · 待复测 {len(review)} · 出口链路待定位 {len(net)}')
        if slot_issues:
            evidence[('公益' if public else '商业')+'槽位观测待复核'] = list(slot_issues.values())[:40]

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

    revisions = deployed()
    sources['生产版本'] = revisions is not None
    pages = entry_pages()
    bad = [name+'本次未通过探测' for name, ok in pages.items() if not ok]
    add('U01',bad)
    if bad:
        alerts[-1]['summary'] = '、'.join(bad)+'。'
    entrance = '、'.join(name for name,ok in pages.items() if ok)
    facts['用户链路'] = (f'{entrance}可达' if entrance else '入口未确认') + '；登录、生成、文件和付款开通未做全链路复测。'
    for is_public, display in ((True,'公益'),(False,'商业')):
        values = capacities(is_public,now)
        sources[display+'席位供给'] = values is not None
        if values is not None:
            facts[display+'席位供给'] = '、'.join(f'{t.title()} {f}/{n}' for t,f,n in values)
    if revisions:
        facts['生产版本'] = '；'.join(f'{SERVICES[k]} {v[0][:8]}' for k,v in revisions.items())
    launches = []
    for revision,started in sorted((revisions or {}).values(), key=lambda v:v[1], reverse=True):
        boot = datetime.fromisoformat(started[:19]+'+00:00').timestamp()
        if revision in RELEASE_NOTES and 0<=now-boot<86400 and RELEASE_NOTES[revision] not in launches:
            launches.append(RELEASE_NOTES[revision])

    try:
        used = report.shutil.disk_usage('/')
        percent = used.used * 100 // (used.used + used.free)
        facts['磁盘'] = f'{percent}% · 剩余 {used.free >> 30} GiB'
        if percent >= 80:
            add('S01', [facts['磁盘']], level='urgent' if percent >= 90 else 'today', impact=percent//5, members=['root'])
            alerts[-1]['summary'] = f"占用 {facts['磁盘']}。"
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
    order = {code: idx for idx,code in enumerate(('U01','O01','N01','A01','A03','S01','S02','S03',
                                                  'N02','V01','V02','A05','A06','A04','A02','S04','F01','C01'))}
    alerts.sort(key=lambda item: (item['priority'] != 'urgent', order[item['code']]))
    return dict(version=1, day=stamp.strftime('%Y-%m-%d'), generated=stamp.strftime('%Y-%m-%d %H:%M %Z'),
                items=alerts, subjects=identities, unknown=[key for key,ok in sources.items() if not ok],
                facts=facts, evidence=evidence, revisions=revisions, launches=launches)


def project_progress(snapshot, previous):
    current = snapshot.get('revisions')
    if not current:
        return ['生产版本未确认。']
    prior = (previous or {}).get('revisions')
    if not prior:
        return list(snapshot.get('launches', []))[:2] or ['本期尚无可核对的发报版本基线。']
    lines = []
    for name,(revision,_) in current.items():
        if name not in prior or prior[name][0]!=revision:
            label = RELEASE_NOTES.get(revision)
            lines.append(label or f'{SERVICES[name]}：生产版本更新至 {revision[:8]}。')
    lines = list(dict.fromkeys(lines))
    return lines[:2] or ['与上次发报相比，未观察到生产版本变化。']


def group_text(snapshot, previous=None, base=ADMIN):
    facts = snapshot.get('facts', {})
    lines = [f"📊 ChatShare 日报｜{snapshot['day']} · 美东",
             '', '项目进展', *('· '+line for line in project_progress(snapshot,previous)),
             '', '服务与席位',
             '· 用户链路：'+facts.get('用户链路','未确认。'),
             '· 空席/总席：公益 '+facts.get('公益席位供给','未确认')+
             '；商业 '+facts.get('商业席位供给','未确认')+
             ('（车型独立测算，不相加）。' if '商业席位供给' in facts else '。'),
             '', '今天需要处理']
    items = snapshot['items']
    for n,item in enumerate(items[:3],1):
        context = item.get('summary',f"{item['count']} 项。")
        lines.append(f"{n}. {item['title']}：{context}{item['action']}")
    urgent = [f"{i['title']} {i['count']} 项" for i in items[3:] if i['priority']=='urgent']
    if urgent:
        lines.append('其他优先：'+'；'.join(urgent)+'。')
    remaining = len(items[3:])-len(urgent)
    if remaining:
        lines.append(f'另有 {remaining} 类跟进事项，见后台。')
    if snapshot['unknown']:
        lines.append('未确认：'+'、'.join(snapshot['unknown'])+'。')
    elif not items:
        lines.append('今日无需人工处理。')
    money = facts.get('昨日入账（美东）','未确认')
    signups = facts.get('注册与订单','昨日注册未确认').split(' · ',1)[0]
    lines.extend(['',f'经营一眼看：昨日实收 {money} · {signups}', '后台详情：'+base+snapshot['day']])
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
        receipt = {key:snapshot[key] for key in ('day','items','subjects')}
        baseline = snapshot.get('revisions') or (previous or {}).get('revisions')
        if baseline:
            receipt['revisions'] = baseline
        publish(marker,receipt,0o600)
        return True
