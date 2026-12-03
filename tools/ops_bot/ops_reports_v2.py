"""Scheduled read-only patrols and operational reports. No model in delivery."""
import argparse
import fcntl
import os
import sqlite3
from contextlib import closing
from datetime import datetime, time, timedelta
from hashlib import sha256
from pathlib import Path

import action_digest as digest
import report

PASS, BAD, UNKNOWN = '通过', '异常', '未确认'
CHECKS = (
    ('跳板机', '从独立监测点核对跳板到生产入口的探测和最近成功时间。'),
    ('公网入口与 TLS', '从外网核对解析、TLS 证书和两站入口，区分单点探测失败。'),
    ('宿主机资源', '检查内存、磁盘、负载趋势及占用最大的进程；不要盲目清盘。'),
    ('容器与后台任务', '核对部署版本、容器状态、失败服务和 worker 心跳。'),
    ('数据源与连接器', '逐个确认数据库可读、Bot 连接器鉴权和数据新鲜度。'),
    ('前端页面', '核对两站公网页面；必要时用浏览器验证页面渲染。'),
    ('登录', '用授权测试身份走完整登录，确认能进入 Dashboard。'),
    ('席位入口', '核对授权、容量和实际入场；观察是否有重复入场或异常刷新。'),
    ('对话生成', '核对发送、最终内容和浏览器可见结果；流结束不等于生成成功。'),
    ('历史与文件', '用测试数据验证自己的对话、上传和预览；勿访问他人正文。'),
    ('付款到开通', '核对支付流水与权益发放时间，处理前先排除重复发放。'),
    ('代理出口', '检查槽位关联出口，复测实际代理与目标可达性，再决定是否换代理。'),
    ('Chrome 槽位', '核对最近同步、调度状态与 Chrome 就绪，修复后复测绑定链路。'),
    ('上游账号', '按失败阶段复测登录、API 和套餐，勿把不可达直接判为凭据失效。'),
    ('席位容量', '按站点、套餐核对空席和库存是否一致；车型口径不能直接相加。'),
    ('租约一致性', '检查活跃租约是否指向正确的服役站和账号；变更前核对在途任务。'),
    ('证据覆盖', '回查监控数据时间戳和缺失探针，补证据后重新出报。'),
    ('通知覆盖', '核对定时器、最近投递回执和群内实际收件，结果未知时不自动重发。'),
)


def period(kind, stamp, previous=False):
    end = stamp.date()
    if kind == 'weekly':
        end -= timedelta(days=end.weekday() + 7 * previous)
    start = end - timedelta(days=7 if kind == 'weekly' else 1)
    return start, end, *(int(datetime.combine(d, time.min, stamp.tzinfo).timestamp())
                         for d in (start, end))


def finances(kind, previous=False):
    start, end, lo, hi = period(kind, report.NOW_ET, previous)
    with closing(report.ro(report.B)) as db:
        db.execute('BEGIN')
        gross, orders = report.paid(db, lo, hi)
        refund, registrations, renewals, first = [
            db.execute(sql, (lo, hi)).fetchone()[0] for sql in (
                "SELECT coalesce(sum(amount),0) FROM manual_adjustments WHERE kind='refund_record' AND at>=? AND at<?",
                "SELECT count(*) FROM users WHERE created_at>=? AND created_at<?",
                """SELECT count(DISTINCT o.id) FROM orders o JOIN payment_events p ON p.order_id=o.id
                   WHERE p.price_cents>0 AND o.renew_grant_id<>'' AND p.received_at>=? AND p.received_at<?""",
                """SELECT count(*) FROM (SELECT o.user_id,min(p.received_at) first_paid FROM orders o
                   JOIN payment_events p ON p.order_id=o.id WHERE p.price_cents>0
                   GROUP BY o.user_id) WHERE first_paid>=? AND first_paid<?""",
            )]
        paid_grants = {grant for (grant,) in db.execute("""SELECT DISTINCT o.grant_id FROM orders o
            JOIN payment_events p ON p.order_id=o.id WHERE o.grant_id<>'' AND p.price_cents>0
            AND p.received_at<? AND coalesce(o.activated_at,0)>0""", (hi,))}
    active = '未确认'
    try:
        with closing(report.ro(report.M)) as db:
            actors = {subject for grant, subject in db.execute("""SELECT DISTINCT t.lease_id,g.subject_ref
                FROM pb_tasks t JOIN access_grants g ON g.grant_id=t.lease_id
                WHERE t.state='completed' AND t.finished_at>=? AND t.finished_at<? AND t.kind IN ('chat','research')""",
                (lo,hi)) if grant in paid_grants}
        active = f'{len(actors)} 人（可关联实付权益、有已完成对话或研究任务；非全量登录活跃）'
    except (OSError, sqlite3.Error):
        pass
    return f'{start:%m-%d} 至 {end-timedelta(days=1):%m-%d}', (
        f'实收 {report.yuan(gross)}（{orders} 笔） · 账内退款 {report.yuan(refund)} · 账内净收 {report.yuan(gross-refund)}'
        f' · 注册 {registrations} · 首次实付 {first} 人 · 续费 {renewals} 单\n'
        f'实付任务活跃：{active}')


def age(stamp):
    if stamp and stamp > 10**11:
        stamp //= 1000
    return report.NOW - stamp if stamp else float('inf')


def time_label(stamp):
    if stamp and stamp > 10**11:
        stamp //= 1000
    return datetime.fromtimestamp(stamp, report.ET).strftime('%m-%d %H:%M %Z') if stamp else '无'


def pool():
    with closing(report.ro(report.M)) as db:
        db.execute('BEGIN')
        rows = db.execute("""SELECT a.account_id,a.tier,a.status,a.purpose,a.maintenance_until,
            s.site,a.slot_id,sl.last_synced_at,sl.status,sl.schedulable,sl.chrome_ready,
            length(sl.last_error),coalesce(nullif(sl.egress_id,''),a.egress_id),
            e.state,e.probed_at,length(e.exit_ip),h.state,h.checked_at
            FROM accounts a LEFT JOIN account_serving_sites s USING(account_id)
            LEFT JOIN slot_snapshots sl USING(slot_id)
            LEFT JOIN egress e ON e.egress_id=coalesce(nullif(sl.egress_id,''),a.egress_id)
            LEFT JOIN account_health h USING(account_id) ORDER BY a.account_id""").fetchall()
        grants = {}
        for aid, site, n in db.execute("""SELECT account_id,site,count(*) FROM pool_leases
                WHERE released_at IS NULL AND expires_at>? GROUP BY account_id,site""", (report.NOW,)):
            grants.setdefault(aid, {})[site] = n
        archived = db.execute("SELECT count(DISTINCT target) FROM pool_archive WHERE resource='account'").fetchone()[0]
        commercial = dict(db.execute("""SELECT l.account_id,count(*) FROM pb_leases l
            JOIN commerce_grants g ON g.grant_id=l.lease_id
            WHERE l.released_at IS NULL AND l.expires_at>? GROUP BY l.account_id""", (report.NOW,)))
    status_counts = {}
    proxy, chrome, account, conflicts = {}, {}, {}, {}
    details = []
    missing_site = set()
    for aid,tier,status,purpose,maintenance,site,slot,synced,slot_state,sched,ready,err,exit_id,exit_state,probed,ip,health,checked in rows:
        counts = grants.pop(aid, {})
        commercial_n = commercial.get(aid,0)
        observed = set(counts) | ({'commercial'} if commercial_n else set())
        if observed and not site:
            missing_site.add(aid)
        phase = ('停用' if status == 'off' or purpose == 'off' else
                 '维护' if status == 'paused' or maintenance > report.NOW else
                 '有活跃租约' if observed else '已配置、无活跃租约' if site else '待核实用途')
        label = {'commercial':'商业','public':'公益'}.get(site,'未标注')+' / '+phase
        status_counts[label] = status_counts.get(label, 0)+1
        if (site and any(site != k for k in observed)) or (observed and phase == '停用'):
            conflicts[aid] = BAD
        elif aid in missing_site:
            conflicts[aid] = UNKNOWN
        if (observed or site) and phase != '停用':
            proxy[exit_id or aid] = (UNKNOWN if not exit_state else BAD if exit_state != 'active' else
                                    UNKNOWN if not 0 <= age(probed) <= 10800 or not ip else PASS)
            chrome[slot or aid] = (UNKNOWN if not 0 <= age(synced) <= 900 else
                                  PASS if slot_state == 'running' and sched and ready and not err else BAD)
            account[aid] = (UNKNOWN if not 0 <= age(checked) <= 10800 or health in (None,'unchecked') else
                            PASS if health == 'ok' else UNKNOWN if health in ('slot_unreachable','unreachable','timeout') else BAD)
        lease_summary = (f"商业权益租约 {commercial_n} / 中央商业租约 {counts.get('commercial',0)}"
                         f" / 中央公益租约 {counts.get('public',0)}")
        details.append(f'{digest.reference(aid)} · {tier} · {label} · {lease_summary} · '
                       f'出口 {digest.reference(exit_id)}（{time_label(probed)}） · '
                       f'Chrome {digest.reference(slot)}（{time_label(synced)}） · '
                       f'账号 {digest.reference(health)}（{time_label(checked)}）')
    conflicts.update({aid: BAD for aid in grants})
    summary = (f'控制层在册 {len(rows)} 个账号 · {len(commercial)} 个号有商业权益租约'
               f' · {len(missing_site)} 个有租约的号缺服役标签')
    if status_counts:
        summary += ' · ' + ' · '.join(f'{k} {v}' for k,v in sorted(status_counts.items()))
    details.append(f'历史账号归档 {archived} 条（不与当前库存相加）')
    return summary, details, proxy, chrome, account, conflicts


def host():
    with open('/proc/meminfo') as file:
        values = {p[0]: int(p[1]) for line in file if len(p := line.split()) > 1
                  and p[0] in ('MemTotal:', 'MemAvailable:')}
    available = round(100*values['MemAvailable:']/values['MemTotal:'])
    load = os.getloadavg()[0]
    return available < 10 or load > 2*(os.cpu_count() or 1), f'可用内存 {available}%，1 分钟负载 {load:.1f}'


def assess(snapshot, inventory):
    facts, missing = snapshot['facts'], set(snapshot['unknown'])
    old = {item['code']: item for item in snapshot['items']}
    out = {}

    def put(n, state, desc, subject=()):
        code = f'H{n:02}'
        title, action = CHECKS[n-1]
        out[code] = dict(code=code, title=title, state=state, summary=desc, action=action,
                         subject=sorted(subject))

    for n, desc in {1:'本机不能独立确认跳板链路', 7:'没有本轮真实登录证据',
                    8:'容量读数不能证明实际入席', 9:'没有独立的浏览器生成终态证据',
                    10:'没有本轮历史、上传和预览的端到端证据',
                    18:'本轮未独立核验 QQ 群收件和告警覆盖'}.items():
        put(n, UNKNOWN, desc)
    put(2, BAD if 'U01' in old or 'S03' in old else UNKNOWN,
        '入口探测未通过或证书临期' if 'U01' in old or 'S03' in old else '本机入口可达；独立外网 DNS/TLS 未核验')
    try:
        alarm, desc = host()
        put(3, BAD if alarm or 'S01' in old else UNKNOWN if '磁盘' in missing else PASS,
            desc + '；磁盘 ' + facts.get('磁盘','未确认'))
    except (OSError, KeyError, ValueError, ZeroDivisionError):
        put(3, BAD if 'S01' in old else UNKNOWN,'磁盘 ' + facts.get('磁盘','未确认') + '；内存或负载未确认')
    put(4, BAD if 'S04' in old else UNKNOWN,
        '存在失败服务记录；需核对实际影响' if 'S04' in old else '容器版本观测：'+('缺失' if not snapshot['revisions'] else '已采集')+'；worker 心跳未独立核验')
    gaps = missing & {'商业订单','商业号池','公益站','服务遥测'}
    put(5, UNKNOWN, ('数据源未确认：'+'、'.join(sorted(gaps)) if gaps else '现场数据库可读')+'；独立 Bot 查询身份未探测')
    put(6, BAD if 'U01' in old else PASS, '两站公网 HTML 探测，未验证浏览器渲染' if 'U01' not in old else old['U01']['summary'])
    put(11, BAD if 'O01' in old else UNKNOWN,
        f"待人工核对 {old['O01']['count']} 单（开通或退款）" if 'O01' in old else '未观察到超时待开通；未实测支付链路')
    put(15, UNKNOWN if missing & {'商业席位供给','公益席位供给'} else PASS,
        '公益 '+facts.get('公益席位供给','未确认')+'；商业 '+facts.get('商业席位供给','未确认'))
    for n, kind, values in zip((12,13,14,16), ('代理出口','Chrome 槽位','上游账号','租约归属'),
                                inventory[2:] if inventory else ({},)*4, strict=False):
        bad = [k for k,v in values.items() if v == BAD]
        unknown = sum(v == UNKNOWN for v in values.values())
        state = BAD if bad else UNKNOWN if unknown or not inventory or not values and n != 16 else PASS
        desc = (f'{kind}：异常 {len(bad)}，未确认 {unknown}，通过 {sum(v==PASS for v in values.values())}'
                if inventory else f'{kind}：共享号池数据未确认')
        if n == 12:
            desc += '；基于现存出口观测，不等于重测目标站'
            if state == PASS:
                state = UNKNOWN
        if n == 16 and inventory:
            desc = f'已知归属冲突 {len(bad)}，缺服役标签 {unknown}；未逐笔核验权益与任务'
        put(n, state, desc, bad)
    incomplete = sum(c['state']==UNKNOWN for c in out.values())
    put(17, UNKNOWN if missing or incomplete else PASS,
        f'有 {incomplete} 项检查无法确认；{len(missing)} 个来源未确认' if missing or incomplete else '本轮检查均有有效证据')
    return [out[k] for k in sorted(out)]


def incidents(checks, prior, key):
    active = {}
    for item in checks:
        code = item['code']
        if item['state'] == UNKNOWN and code in prior:
            active[code] = prior[code]
        if item['state'] != BAD:
            continue
        ident = prior.get(code) or 'INC-'+sha256(f'{code}/{key}'.encode()).hexdigest()[:12].upper()
        active[code] = ident
        item.update(incident=ident, continuing=code in prior)
    return active


def render(kind, shot, key, manual, previous, metrics, link):
    title = {'patrol':'3 小时巡检', 'daily':'日报', 'weekly':'周报'}[kind]
    lines = [f'ChatShare {title}｜{shot["generated"]}'+(' · 验收' if manual else ''), f'编号 {key}']
    checks = shot['checks']
    bad = [c for c in checks if c['state']==BAD]
    gaps = [c['code'] for c in checks if c['state']==UNKNOWN]
    if not bad and not gaps:
        lines.append(f'平安：{len(checks)} 项检查均通过。')
    else:
        lines.append(f'通过 {len(checks)-len(bad)-len(gaps)} · 异常 {len(bad)} · 未确认 {len(gaps)}。当前用户影响未确认。')
        for c in bad[:4]:
            head = f"{c['incident']} · {c['title']}"
            if c['continuing'] and kind=='patrol' and not manual:
                lines.append(head+'（仍在跟进）')
            else:
                lines += [head+'｜'+c['summary'], '排查／建议：'+c['action']]
        if len(bad)>4:
            lines.append('其余异常：'+'、'.join(c['incident'] for c in bad[4:]))
        if gaps:
            lines.append('未确认：'+'、'.join(c['title'] for c in checks if c['code'] in gaps)+'。')
    if kind != 'patrol':
        lines.extend(metrics)
        lines.append('发布：'+'；'.join(digest.project_progress(shot, previous)))
        lines.append('号池：'+shot['facts'].get('共享号池','未确认')+'。')
        followups = [i for i in shot['items'] if i['code'] in {'F01','C01','S02','A05','A06','N01','N02'}]
        for i in followups[:3]:
            lines.append(f"待办｜{i['title']} {i['count']} 项：{i['action']}")
        if len(followups)>3:
            lines.append(f'另有 {len(followups)-3} 类待办，见留档。')
        if kind == 'weekly':
            lines.append('备份：'+shot['facts'].get('本地备份','未确认')+'。')
    if link:
        lines.append('后台详情：'+link)
    elif kind != 'patrol' or bad or gaps:
        lines.append('逐项证据已按编号留档；后台日档入口：'+digest.ADMIN.rstrip('/'))
    return '\n'.join(lines)


def snapshot(kind, key, prior):
    shot = digest.collect(report)
    try:
        inventory = pool()
    except (OSError, report.sqlite3.Error, ValueError):
        inventory = None
    if inventory:
        shot['facts']['共享号池'] = inventory[0]
        shot['evidence']['账号与当前中央租约（不是活跃用户）'] = inventory[1]
    shot['checks'] = assess(shot, inventory)
    active = incidents(shot['checks'], prior, key)
    for c in shot['checks']:
        shot['evidence'][c['code']+' '+c['title']] = [c['state']+' · '+c['summary'], c['action']]
        if c['state'] == BAD:
            shot['evidence'][c['code']+' '+c['title']].append(c['incident'])
    metrics = []
    if kind != 'patrol':
        for previous in (False, True) if kind=='weekly' else (False,):
            try:
                dates, summary = finances(kind, previous)
                metrics.append(('对比' if previous else '经营')+f'｜{dates}（美东）：{summary}')
            except (OSError, report.sqlite3.Error):
                metrics.append(('对比' if previous else '经营')+'｜数据未确认')
        shot['evidence']['经营'] = metrics
    return shot, active, metrics


def deliver(root, admin, key, kind, manual, collect, send):
    with (root/'.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        ledger = root/(key+'.json')
        prior = digest.read(ledger)
        if prior:
            return prior['status']
        baseline = root/'state.json'
        previous = digest.read(baseline) or {}
        shot, active, metrics = collect(kind, key, previous.get('incidents', {}))
        digest.publish(root/(key+'.snapshot.json'), shot, 0o600)
        # The current protected reader accepts date keys only. Keep first daily snapshot intact.
        link = None
        if kind=='daily':
            dest = admin/(shot['day']+'.json')
            if not dest.exists():
                digest.publish(dest, shot, 0o640)
            if digest.read(dest)==shot:
                link = digest.ADMIN+shot['day']
        message = render(kind, shot, key, manual, previous, metrics, link)
        digest.publish(baseline, dict(incidents=active, revisions=previous.get('revisions')), 0o600)
        # If the process dies between send and receipt, the persisted unknown prevents duplicates.
        digest.publish(ledger, dict(status='unknown'), 0o600)
        try:
            response = send(message)
        except Exception:
            return 'unknown'
        if not isinstance(response,dict) or not response.get('id'):
            return 'unknown'
        digest.publish(ledger, dict(status='accepted', receipt=str(response['id'])[:96]), 0o600)
        if kind == 'daily' and not manual and shot['revisions']:
            digest.publish(baseline, dict(incidents=active, revisions=shot['revisions']), 0o600)
        return 'accepted'


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('kind',choices=('patrol','daily','weekly'))
    parser.add_argument('--send',action='store_true')
    parser.add_argument('--acceptance',action='store_true')
    args = parser.parse_args()
    day = report.NOW_ET.date().isoformat()
    windows = {'patrol':str(report.NOW//10800), 'daily':day,
               'weekly':period('weekly', report.NOW_ET)[0].isoformat()}
    key = ('QA' if args.acceptance else 'CHK')+'-'+args.kind+'-'+windows[args.kind]
    if not args.send:
        shot, _, metrics = snapshot(args.kind,key,{})
        print(render(args.kind,shot,key,args.acceptance,None,metrics,None))
        return 0
    import notify
    root = Path('/opt/chatshare-bot/ops-reports-v2')
    root.mkdir(mode=0o700, exist_ok=True)
    status = deliver(root,digest.ROOT,key,args.kind,args.acceptance,snapshot,notify.send)
    print(key,status)
    return 0 if status=='accepted' else 2


if __name__ == '__main__':
    raise SystemExit(main())
