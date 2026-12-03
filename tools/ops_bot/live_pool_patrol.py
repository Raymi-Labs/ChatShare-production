"""Three-hour pool patrol. No customer traffic, credentials or business writes."""
import argparse
import fcntl
import json
import os
import re
import runpy
import sqlite3
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from zoneinfo import ZoneInfo

import action_digest as digest
import probe_account_readonly as account
import probe_chrome_readonly as chrome
import probe_egress_readonly as egress
import report

UTC_WINDOW = 10800
ET = ZoneInfo('America/New_York')
SOURCE = Path(__file__).resolve()
STATE = Path('/opt/chatshare-bot/ops-reports-v2')
EMAIL = re.compile(r"[a-zA-Z0-9._+%-]{1,64}@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")
ID = re.compile(r'[A-Za-z0-9_.-]{1,100}')
LABEL = re.compile(r'[ A-Za-z0-9_.()\-\u4e00-\u9fff]{1,64}')
REASONS = {
    'session_dead': ('登录态失效', '上游未识别有效登录身份。先在原槽位补登录，再复测身份和套餐。'),
    'stale_credential': ('当前探针使用的凭据已过期或落后', '核对原槽位的凭据版本和到期时间，用最新凭据复测。'),
    'anonymous_credential': ('凭据未登录', '上游显示匿名身份。核对凭据版本并在原槽位补登录。'),
    'api_mismatch': ('身份或套餐校验失败', '核对身份接口与套餐记录，不根据网页状态码判封号。'),
    'tier_mismatch': ('套餐不匹配', '核对上游套餐与账本档位，再复测。'),
    'cf_challenge': ('上游页面验证', '检查原槽位的上游挑战和出口，不先更换凭据。'),
    'rate_limited': ('上游限流', '核对上游响应及冷却时间，避免密集重试。'),
    'soft_limited': ('上游访问受限', '检查失败接口和出口，不判定封号。'),
    'upstream_error': ('上游响应异常', '复核上游页面和 API，再定位失败阶段。'),
    'no_credential': ('缺少凭据', '通过管理后台检查导入任务和槽位绑定。'),
    'unreachable': ('账号上游不可达', '账号探针未获得响应，查原运行实例及上游链路；不是已证实掉登录。'),
    'slot_unreachable': ('账号运行链路不可达', '对照槽位路由和代理复测；不是已证实掉登录。'),
    'egress_drift': ('账号出口不一致', '核对原槽位实际出口与配置，不先补凭据。'),
}
ROUTE_REASONS = {
    'exit_probe_failed': '出口验证未通过；先核对代理服务与连接日志。',
    'exit_drift': '出口 IP 与登记值不一致；核对对应槽位的出口绑定。',
    'target_unreachable': '已测到出口，但无法到达上游；核对该路由到上游的连接。',
    'target_response': '上游返回非预期状态；从同一出口复测目标。',
}
SLOT_REASONS = {
    'route_missing': '运行配置缺少该槽位路由；核对槽位和观察服务配置。',
    'runtime_not_ready': '健康端点明确返回运行环境未就绪；检查该槽 Chrome 启动日志和在途任务。',
    'not_schedulable': 'Chrome 已就绪，但新鲜调度快照明确不允许调度；核对槽位调度或维护记录。',
}
STAGES = {'bootstrap':'连接镜像', 'page':'加载页面', 'token':'读取登录态', 'identity':'核对身份',
          'plan':'核对套餐', 'egress':'检查出口', 'complete':'完成请求', 'binding':'核对绑定',
          'credential':'核对凭据版本', 'transport':'连接镜像', 'ownership':'核对运行实例',
          'schema':'解析探测结果'}


def roster(path, sql):
    """Roster and slot observations in one transaction; no secret fields read."""
    with closing(report.ro(path)) as db:
        db.row_factory = sqlite3.Row
        return [dict(row) for row in db.execute(f"""
            SELECT a.*,
                EXISTS(SELECT 1 FROM account_credentials c WHERE c.account_id=a.account_id)
                    AS has_credential,
                s.last_synced_at, s.sync_interval, s.schedulable,
                s.egress_id slot_egress_id
            FROM ({sql}) a
            LEFT JOIN slot_snapshots s USING(slot_id)
            ORDER BY a.account_id
        """)]


def probe_batches(ids, maximum, allowed, invoke, *, clock=time.time):
    """The request-size limit is not a fleet-size limit."""
    ids = sorted(set(ids))
    result = {}
    for offset in range(0, len(ids), maximum):
        batch = ids[offset:offset + maximum]
        try:
            raw = invoke(batch)
            if not isinstance(raw, dict) or raw.keys() != set(batch) or any(
                    not isinstance(v, str) or v not in allowed for v in raw.values()):
                raise ValueError('invalid probe reply')
        except (OSError, subprocess.SubprocessError, ValueError, TypeError):
            raw = dict.fromkeys(batch, 'unconfirmed')
        observed = int(clock())
        result.update({k: (v, observed) for k, v in raw.items()})
    return result


def docker_probe(module, container, ids):
    source = Path(module.__file__).read_text()
    if module is account:
        control_source = SOURCE.parents[2]/'mirror/control/mirror_control'
        probe_modules = {name:(control_source/(name+'.py')).read_text()
                         for name in ('live_pool','patrol_health')}
        # Import the released patrol code in the existing owner container. This
        # has the same network and read-only ledger identity as the ordinary probe.
        source = ('sources='+repr(probe_modules)+'\n'+
                  'import sys, types, mirror_control\n'
                  'for name, raw in sources.items():\n'
                  '    full_name = "mirror_control." + name\n'
                  '    module = types.ModuleType(full_name)\n'
                  '    module.__package__ = "mirror_control"\n'
                  '    sys.modules[full_name] = module\n'
                  '    setattr(mirror_control, name, module)\n'
                  '    exec(compile(raw, name + ".py", "exec"), module.__dict__)\n'
                  + source)
    proc = subprocess.run(['docker', 'exec', '-i', container, 'python3', '-B', '-c',
                           source, 'shared'],
                          input=json.dumps(ids), capture_output=True, text=True,
                          timeout={egress:90,chrome:35,account:190}[module], check=True)
    return json.loads(proc.stdout)


def account_results(rows, routes, slots, invoke, *, budget=1200):
    selected = [r for r in rows if r['has_credential'] and r['email']
                and routes.get(r['egress_id'], ('',))[0]=='target_reached'
                and slots.get(r['slot_id'], ('',))[0] in ('ready','ready_idle','ready_browser_running')
                and (not r['slot_egress_id'] or r['egress_id']==r['slot_egress_id'])]
    started = time.monotonic()
    result = {}
    for offset in range(0,len(selected),account.MAX_ACCOUNTS):
        batch = [(r['account_id'],r['binding_revision']) for r in selected[offset:offset+account.MAX_ACCOUNTS]]
        if time.monotonic()-started>=budget:
            break
        try:
            reply = invoke(batch)
            if not isinstance(reply,dict) or not set(reply)<=dict(batch).keys():
                continue
        except (OSError,subprocess.SubprocessError,ValueError,TypeError):
            continue
        result.update({aid:value for aid,value in reply.items() if isinstance(value,dict)})
    return result


def sanitize(row):
    data = {}
    for key in ('account_id', 'slot_id', 'egress_id', 'slot_egress_id'):
        value = row.get(key)
        data[key] = value if isinstance(value, str) and ID.fullmatch(value) else ''
    value = row.get('upstream_email')
    data['email'] = value if isinstance(value, str) and EMAIL.fullmatch(value) else ''
    for key in ('slot_name', 'egress_name'):
        value = row.get(key)
        data[key] = value if isinstance(value, str) and LABEL.fullmatch(value) else ''
    for key in ('binding_revision', 'updated_at', 'checked_at', 'last_ok_at', 'last_synced_at',
                'sync_interval', 'schedulable', 'page_status', 'api_status', 'signed_in',
                'has_credential'):
        data[key] = row.get(key) if type(row.get(key)) is int else 0
    data['health'] = row.get('health') if row.get('health') in {'ok', *REASONS} else ''
    stage = row.get('stage')
    data['stage'] = STAGES.get(stage,'') if isinstance(stage,str) else ''
    data['identity_state'] = row.get('identity_state') if row.get('identity_state') in (
        'verified', 'anonymous', 'account_mismatch', 'identity_missing', 'unverified') else ''
    data['tier_state'] = row.get('tier_state') if row.get('tier_state') in (
        'verified', 'not_paid', 'account_missing', 'schema_unknown', 'plan_unknown', 'unverified') else ''
    for k in ('tier','plan_seen'):
        data[k] = row.get(k) if row.get(k) in ('free','plus','pro','guest') else ''
    return data


def sign(rows):
    return [(r['account_id'], r['slot_id'], r['egress_id'], r['slot_egress_id'], r['binding_revision']) for r in rows]


def _read_public_accounts(db_path):
    """Read public benefit account health from the public DB (read-only). Returns (rows, error_or_None)."""
    try:
        import sqlite3 as _sqlite3
        with _sqlite3.connect(f'file:{db_path}?mode=ro', uri=True) as pdb:
            pdb.row_factory = _sqlite3.Row
            rows = [dict(r) for r in pdb.execute(
                "SELECT a.account_id, a.tier, a.status, a.purpose, "
                "coalesce(h.state,'unchecked') as health, h.checked_at "
                "FROM accounts a LEFT JOIN account_health h USING(account_id) "
                "WHERE a.tier IN ('plus','pro') AND a.purpose<>'off' "
                "ORDER BY a.tier, a.account_id")]
        return rows, None
    except Exception as e:
        return [], str(e)[:120]


def assemble(key, now, rows, routes, slots, *, roster_error=None, public_rows=None, public_error=None):
    problems, gaps = [], {}
    good = dict(accounts=0, slots=0, routes=0)
    linked_slots = {r['slot_id'] for r in rows if r['slot_id']}
    linked_routes = {r['egress_id'] for r in rows if r['egress_id']}

    def card(layer, obj, title, detail, at, affected, label=''):
        ref = 'INC-'+sha256(f'{key}/{layer}/{obj}'.encode()).hexdigest()[:12].upper()
        problems.append(dict(layer=layer, ref=ref, object=obj, label=label, title=title,
                             detail=detail, at=at, accounts=affected))

    if roster_error or not rows:
        gaps['号池清单'] = [roster_error or '没有读到在役账号，需核对控制账本。']
    diagnosed_routes, diagnosed_slots = set(), set()
    for route in sorted(linked_routes):
        state, at = routes.get(route, ('unconfirmed', now))
        impacted = [r for r in rows if r['egress_id']==route]
        if state == 'target_reached':
            good['routes'] += 1
        elif state in ROUTE_REASONS:
            diagnosed_routes.add(route)
            card('route', route, '代理出口异常', ROUTE_REASONS[state], at,
                 [r['email'] or r['account_id'] for r in impacted], impacted[0]['egress_name'])
        else:
            gaps.setdefault('出口探测', []).append(route)
    for slot in sorted(linked_slots):
        state, at = slots.get(slot, ('unconfirmed', now))
        impacted = [r for r in rows if r['slot_id']==slot]
        r = impacted[0]
        if state in SLOT_REASONS:
            diagnosed_slots.add(slot)
            card('slot', slot, 'Chrome 槽位异常', SLOT_REASONS[state], at,
                 [a['email'] or a['account_id'] for a in impacted], r['slot_name'])
        elif state in ('ready', 'ready_idle', 'ready_browser_running'):
            fresh = r['sync_interval']>0 and 0<=now-r['last_synced_at']<3*r['sync_interval']
            if fresh and r['schedulable']==1:
                good['slots'] += 1
            elif not fresh and all(a['egress_id'] in diagnosed_routes for a in impacted):
                continue  # Already explained at the failed upstream hop.
            elif fresh:
                if all(a['egress_id'] in diagnosed_routes for a in impacted):
                    continue
                diagnosed_slots.add(slot)
                card('slot',slot,'Chrome 槽位不可调度',SLOT_REASONS['not_schedulable'],at,
                     [a['email'] or a['account_id'] for a in impacted],r['slot_name'])
            else:
                gaps.setdefault('槽位调度记录过期', []).append(slot)
        else:
            gaps.setdefault('Chrome 探测无有效响应', []).append(slot)
    for r in rows:
        email = r['email'] or r['account_id']
        if not r['account_id'] or not r['email'] or not r['slot_id'] or not r['egress_id']:
            gaps.setdefault('账号绑定或邮箱缺失', []).append(email or '记录缺少标识')
            continue
        if r['slot_egress_id'] and r['slot_egress_id'] != r['egress_id']:
            gaps.setdefault('账号与槽位出口配置不一致', []).append(email)
            continue
        if not r['has_credential']:
            title, action = REASONS['no_credential']
            card('account', email, title, action, now, [])
            continue
        checked = r['checked_at']
        fresh = checked>0 and 0<=now-checked<=UTC_WINDOW
        state = r['health']
        tier_verified = (r['tier_state']=='verified' or r['tier']=='free' and r['tier_state']=='not_paid')
        proven = (r['identity_state']=='verified' and tier_verified
                  and bool(r['tier']) and r['plan_seen']==r['tier'])
        if fresh and state=='ok' and r['signed_in']==1 and proven:
            good['accounts'] += 1
        elif fresh and state in REASONS and state not in ('slot_unreachable','unreachable','egress_drift'):
            title, action = REASONS[state]
            def code(v):
                return str(v) if 100<=v<=599 else '无响应'
            card('account',email,title,f"页面 {code(r['page_status'])} / API {code(r['api_status'])}"
                 f"；阶段 {r['stage'] or '未知'}；身份 {r['identity_state'] or '无记录'}"
                 f" / 套餐 {r['tier_state'] or '无记录'}。{action}",
                 checked,[])
        elif r['egress_id'] in diagnosed_routes or r['slot_id'] in diagnosed_slots:
            continue  # Named beneath the identified failure, not as another fault.
        elif fresh and state in REASONS:
            title, action = REASONS[state]
            card('account',email,title,action,checked,[])
        else:
            reason = ('账号身份或套餐证据不全' if fresh and state=='ok'
                      else '账号登录或套餐检测未按期完成')
            label = email+(f"（{r['stage']}）" if r['stage'] else '')
            gaps.setdefault(reason, []).append(label)
    if gaps:
        card('patrol','coverage','巡检任务未覆盖全部对象',
             '；'.join(f'{k} {len(v)} 项' for k,v in gaps.items())+'。核对所属控制面、探针日志及号池绑定后复测。',now,[])
    return dict(report_id=key, at=now, good=good, totals=dict(accounts=len(rows),slots=len(linked_slots),
                routes=len(linked_routes)), problems=problems, gaps=gaps, roster=rows,
                observations=dict(routes=routes,slots=slots),
                public_rows=public_rows or [], public_error=public_error)


def stamp(at):
    return datetime.fromtimestamp(at, ET).strftime('%m-%d %H:%M:%S 美东')


def render(data):
    good,total = data['good'],data['totals']
    problems = data['problems']
    lines = ['【ChatShare 3 小时报｜'+stamp(data['at'])+'】', '编号 '+data['report_id'],
             f"在役账号：{good['accounts']}/{total['accounts']} 通过。",
             f"运行链路：代理出口 {good['routes']}/{total['routes']} 通过；Chrome 槽位 {good['slots']}/{total['slots']} 可调度。"]
    # 公益站账号摘要
    public_rows = data.get('public_rows')
    public_error = data.get('public_error')
    if public_error:
        lines.append('⚠ 公益号状态读取失败')
    elif public_rows is not None:
        ok_n = sum(1 for r in public_rows if r.get('health') == 'ok')
        unchecked_n = sum(1 for r in public_rows if r.get('health') == 'unchecked')
        dead_n = sum(1 for r in public_rows if r.get('health') == 'session_dead')
        lines.append(f"公益号　健康 {ok_n} · 未探测 {unchecked_n} · 失效 {dead_n}")
    if not problems:
        lines.append('本轮无待处理事项。')
    else:
        for p in sorted(problems, key=lambda p: ('account','route','slot','patrol').index(p['layer'])):
            obj = '｜'.join(filter(None,(p['label'],p['object'])))
            lines.append(f"⚠ {p['title']}｜{obj}｜{p['ref']}｜{stamp(p['at'])}\n{p['detail']}")
            if p['accounts']:
                lines.append('关联账号：'+'、'.join(p['accounts']))
    return '\n'.join(lines)


def details(data):
    """Preserve the report viewer's safe snapshot schema; never return raw probe bodies."""
    t, g = data['totals'], data['good']
    facts = {'在役账号': f"{g['accounts']}/{t['accounts']} 通过",
             '关联代理出口': f"{g['routes']}/{t['routes']} 通过",
             '关联 Chrome 槽位': f"{g['slots']}/{t['slots']} 可调度"}
    public_rows = data.get('public_rows')
    public_error = data.get('public_error')
    if public_error:
        facts['公益号'] = '状态读取失败'
    elif public_rows is not None:
        ok_n = sum(1 for r in public_rows if r.get('health') == 'ok')
        unchecked_n = sum(1 for r in public_rows if r.get('health') == 'unchecked')
        dead_n = sum(1 for r in public_rows if r.get('health') == 'session_dead')
        facts['公益号'] = f"健康 {ok_n} · 未探测 {unchecked_n} · 失效 {dead_n}"
    return dict(version=1, report_id=data['report_id'],
                day=datetime.fromtimestamp(data['at'], ET).date().isoformat(),
                generated=stamp(data['at']), unknown=[],
                facts=facts,
                public_accounts=public_rows or [],
                evidence=data['gaps'],
                items=[dict(code=x['ref'], title=x['title']+'｜'+x['object'],
                            priority='urgent', count=1+len(x['accounts']), action=x['detail'],
                            evidence=[stamp(x['at']), *x['accounts']]) for x in data['problems']])


def collect(key, db_path=report.M, *, stage='production'):
    sql = runpy.run_path(str(SOURCE.parents[2]/'mirror/control/mirror_control/live_pool.py'))['ACCOUNTS']
    try:
        rows = [sanitize(r) for r in roster(db_path,sql)]
    except (OSError,sqlite3.Error,ValueError):
        return assemble(key,int(time.time()),[],{},{},roster_error='共享控制账本读取失败。')
    control,observer = ('commercial-production-control','commercial-production-observer') if stage=='production' else (
        'commercial-acceptance-control','commercial-acceptance-observer')
    all_routes = {r['egress_id'] for r in rows if r['egress_id']}
    all_slots = {r['slot_id'] for r in rows if r['slot_id']}
    with ThreadPoolExecutor(max_workers=2) as threads:
        routes = threads.submit(probe_batches,all_routes,egress.MAX_ROUTES,
                                 {'target_reached','unconfirmed',*ROUTE_REASONS},lambda b:docker_probe(egress,control,b))
        slots = threads.submit(probe_batches,all_slots,chrome.MAX_SLOTS,chrome.OUTCOMES,
                                lambda b:docker_probe(chrome,observer,b))
        route_results,slot_results = routes.result(),slots.result()
    fresh = account_results(rows,route_results,slot_results,lambda b:docker_probe(account,control,b))
    try:
        raw = roster(db_path,sql)
        current = [sanitize(r) for r in raw]
    except (OSError,sqlite3.Error,ValueError):
        return assemble(key,int(time.time()),[],{},{},roster_error='探测后无法复核共享控制账本。')
    if sign(rows)!=sign(current):
        return assemble(key,int(time.time()),[],{},{},roster_error='探测期间号池绑定发生变化，请复测。')
    for row in raw:
        observation = fresh.get(row['account_id'])
        if observation:
            allowed = ('state','stage','checked_at','page_status','api_status','signed_in',
                       'identity_state','tier_state','plan_seen')
            row.update({k:observation[k] for k in allowed if k in observation})
            row['health'] = observation.get('state')
    current = [sanitize(r) for r in raw]
    # 公益站账号健康（只读）
    public_db = os.environ.get('CHATSHARE_PUBLIC_DB', '/home/ubuntu/chatshare-public-benefit/production/site-state/public.sqlite3')
    public_rows, public_error = _read_public_accounts(public_db)
    return assemble(key,int(time.time()),current,route_results,slot_results,
                    public_rows=public_rows, public_error=public_error)


def deliver(root,key,revision,observe,send,*, admin=None, detail_links=True):
    with (root/'.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        ledger = root/(key+'.json')
        if ledger.exists():
            prior = digest.read(ledger)
            return prior.get('status','unknown') if isinstance(prior,dict) else 'unknown'
        data = observe(key)
        digest.publish(root/(key+'.snapshot.json'),dict(data,report_revision=revision),0o600)
        message = render(data)
        link = ''
        if admin is not None:
            digest.publish(admin/(key+'.json'),details(data),0o640)
            if detail_links and data['problems']:
                link = '\n后台详情：'+digest.ADMIN+key
        if len((message+link).encode('utf-8'))>5000:
            summary = '\n'.join(message.splitlines()[:4])
            message = summary+f"\n发现 {len(data['problems'])} 个问题；超出群消息长度，完整明细已留档。"
        message += link
        attempt = dict(status='unknown',revision=revision,started_at=int(time.time()))
        digest.publish(ledger,attempt,0o600)
        try:
            result = send(message)
        except Exception:
            return 'unknown'
        if not isinstance(result,dict) or not result.get('id'):
            return 'unknown'
        digest.publish(ledger,dict(attempt,status='accepted',receipt=str(result['id'])[:96],
                                  accepted_at=int(time.time())),0o600)
        return 'accepted'


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--send',action='store_true')
    parser.add_argument('--manual',action='store_true')
    parser.add_argument('--acceptance',type=Path,help='only preview the acceptance ledger')
    args = parser.parse_args()
    if args.acceptance and (args.send or args.manual) or args.manual and not args.send:
        parser.error('acceptance cannot send; manual requires --send')
    now = int(time.time())
    key = ('QA' if args.acceptance else 'CHK')+'-patrol-'+str(now//UTC_WINDOW)
    if args.manual:
        key = 'MAN-patrol-'+str(now//UTC_WINDOW)
    if not args.send:
        print(render(collect(key,args.acceptance or report.M,stage='acceptance' if args.acceptance else 'production')))
        return 0
    revision = SOURCE.parents[2].name
    if not re.fullmatch(r'[0-9a-f]{40}',revision) or SOURCE.parents[3]!=STATE.parent/'releases':
        parser.error('sender must run from its immutable production release')
    import notify
    result = deliver(STATE,key,revision,collect,notify.send,admin=digest.ROOT,
                     detail_links=os.environ.get('CHATSHARE_PATROL_DETAIL_LINKS')=='1')
    print(key,result)
    return 0 if result=='accepted' else 2


if __name__ == '__main__':
    raise SystemExit(main())
