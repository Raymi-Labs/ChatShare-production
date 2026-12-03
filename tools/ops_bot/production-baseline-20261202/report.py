#!/usr/bin/env python3
# ChatShare daily / weekly report. Every number comes from SQL or system tools, never from a model.
# usage: report.py daily|weekly|snapshot [--send]
import glob, json, os, shutil, sqlite3, subprocess, sys, time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from contracts import (health_counts, task_counts, feedback_counts,
                       is_synthetic_feedback, backup_age_hours, command)
D = "/opt/chatshare-commercial-production"
B, M, T = D + "/business-state/business.sqlite3", D + "/state/mirror.sqlite3", D + "/state/mirror.sqlite3.telemetry"
P = "/home/ubuntu/chatshare-public-benefit/production/site-state/public.sqlite3"
BK, HIST = "/var/lib/chatshare-offsite-origin", "/opt/chatshare-bot/history"
ET = ZoneInfo("America/New_York")
NOW = int(time.time())
NOW_ET = datetime.now(ET)
COLLECTION_ERRORS = set()

def ro(p):
    c = sqlite3.connect("file:%s?mode=ro" % p, uri=True, timeout=30)
    c.execute("pragma query_only=1")
    return c

def q1(c, sql, a=()):
    r = c.execute(sql, a).fetchone()
    return r[0] if r and r[0] is not None else 0

def yuan(fen):
    return "%.2f 元" % (fen / 100.0)

def pct(a, b):
    return "%.1f%%" % (100.0 * a / b) if b else "–"

def day(n):
    return int((NOW_ET - timedelta(days=n)).replace(hour=0, minute=0, second=0, microsecond=0).timestamp())

def sh(cmd):
    try:
        return command(cmd)
    except Exception:
        COLLECTION_ERRORS.add(os.path.basename(cmd[0]))
        return ""

def paid(b, lo, hi):
    r = b.execute("select coalesce(sum(price_cents),0),count(*) from payment_events where price_cents>0 and received_at>=? and received_at<?", (lo, hi)).fetchone()
    return r[0], r[1]

def health(m):
    r = health_counts(m)
    return r['active_total'], r['ok'], r['session_dead']

def plan(title):
    t = title or ""
    if "历史" in t: return "迁移历史"
    if "Pro" in t: return "Pro"
    for k, v in (("24小时", "日卡"), ("7天", "周卡"), ("30天", "月卡")):
        if k in t: return v
    return "其他"

def rollup(t, lo, hi):
    out = {}
    for cat, n, f in t.execute("select category,sum(n),sum(fail_n) from log_rollup_1h where source='mirror' and bucket>=? and bucket<? group by 1", (lo, hi)):
        out[cat] = (n or 0, f or 0)
    errs = t.execute("select category,error_class,sum(fail_n) s from log_rollup_1h where source='mirror' and bucket>=? and bucket<? and fail_n>0 group by 1,2 order by s desc limit 4", (lo, hi)).fetchall()
    return out, errs

def wear():
    out = {}
    for dev in sorted(glob.glob("/dev/nvme[0-9]n1")):
        try:
            h = json.loads(sh(["smartctl", "-j", "-A", dev]))["nvme_smart_health_information_log"]
            out[os.path.basename(dev)[:5]] = {"pct": h["percentage_used"], "tb": round(h["data_units_written"] * 512000 / 1e12, 1)}
        except Exception:
            pass
    return out

def cert_days():
    best = None
    for f in glob.glob("/etc/letsencrypt/live/*/cert.pem"):
        s = sh(["openssl", "x509", "-enddate", "-noout", "-in", f])
        try:
            d = (datetime.strptime(s.split("=")[1].replace("  ", " "), "%b %d %H:%M:%S %Y %Z") - datetime.now(ZoneInfo("UTC")).replace(tzinfo=None)).days
            best = d if best is None else min(best, d)
        except Exception:
            pass
    return best

def hist(name):
    p = os.path.join(HIST, name)
    if not os.path.exists(p):
        return []
    return [json.loads(l) for l in open(p) if l.strip()]

def hist_add(name, rec):
    os.makedirs(HIST, exist_ok=True)
    rows = hist(name)
    if any(r.get("d") == rec["d"] for r in rows):
        return
    with open(os.path.join(HIST, name), "a") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")

def snapshot():
    w = wear()
    rec = {"d": NOW_ET.strftime("%Y-%m-%d")}
    for k, v in w.items():
        rec[k] = v["pct"]
        rec[k + "_tb"] = v["tb"]
    if w:
        hist_add("wear.jsonl", rec)
    return w

def wear_text(w):
    if not w:
        return "SSD 耐久消耗：未知（读取失败）"
    s = "SSD 耐久消耗 " + " / ".join("%s%%" % v["pct"] for v in w.values())
    rows = hist("wear.jsonl")
    cut = (NOW_ET - timedelta(days=7)).strftime("%Y-%m-%d")
    old = [r for r in rows if r["d"] <= cut]
    if old:
        k = max(w, key=lambda x: w[x]["pct"])
        s += "（近 7 天 %+d 个百分点）" % (w[k]["pct"] - old[-1].get(k, w[k]["pct"]))
    else:
        s += "（历史记录积累中，已记 %d 天）" % len(rows)
    return s

def details(b, m, p, dead_n, stale_n, exp_act_n, fb_n, exp3_n, aband_n=0, exp7_n=0):
    import re
    out = {}
    TZ = ZoneInfo("America/New_York")
    def row(c, sql, a=()):
        cur = c.execute(sql, a)
        cols = [d[0] for d in cur.description]
        r = cur.fetchone()
        return dict(zip(cols, r)) if r else {}
    def rows(c, sql, a=()):
        return c.execute(sql, a).fetchall()
    def tm(v):
        if isinstance(v, str):
            return v[:16]
        try:
            v = int(v)
            return datetime.fromtimestamp(v / (1000.0 if v > 10 ** 11 else 1.0), TZ).strftime("%m-%d %H:%M")
        except Exception:
            return "?"
    def mail(uid):
        return row(b, "select email from users where id=?", (uid,)).get("email") or "无邮箱"
    def cap(lst, n=15):
        return lst[:n] + (["…另 %d 条" % (len(lst) - n)] if len(lst) > n else [])
    if dead_n:
        L = []
        for (aid,) in rows(m, "select h.account_id from account_health h join accounts a on a.account_id=h.account_id where h.state='session_dead' and a.status='active' order by h.account_id"):
            h = row(m, "select * from account_health where account_id=?", (aid,))
            a = row(m, "select * from accounts where account_id=?", (aid,))
            em = None
            for d in (h, a):
                for v in d.values():
                    if isinstance(v, str) and not em:
                        mt = re.search(r"[\w.+-]+@[\w.-]+\.\w+", v)
                        if mt:
                            em = mt.group(0)
            L.append("账号 %s · 槽位 %s · 最后正常 %s" % (em or "…" + aid[-8:], a.get("slot_id") or "-", tm(h.get("last_ok_at"))))
        out["dead"] = cap(L)
    if stale_n:
        L = []
        for rid, cid, tier, until, aid in rows(m, "select reservation_id, client_id, tier, reserved_until, account_id from commerce_reservations where state='reserved' and reserved_until<? order by reserved_until", (NOW,)):
            o = row(b, "select id, user_id from orders where reservation_id=? limit 1", (rid,))
            who = ("订单 #%s · %s" % (o["id"], mail(o["user_id"]))) if o else "未匹配到订单"
            L.append("预占 %s · %s · %s · 到期 %s" % (str(rid)[:8], who, tier or "-", tm(until)))
        out["stale"] = cap(L)
    if exp_act_n:
        L = []
        for eid, uid, tier, exp, alias in rows(b, "select id,user_id,tier,expires_at,account_alias from entitlements where status='active' and expires_at<? order by expires_at", (NOW,)):
            L.append("权益 #%s · %s · %s · 过期 %s · 账号 %s" % (eid, mail(uid), tier, tm(exp), alias or "-"))
        out["exp_act"] = cap(L)
    if fb_n:
        out["fb"] = cap(["反馈 #%s · %s · %s" % (i, tm(c), (d or "").replace(chr(10)," ").replace(chr(13)," ")[:24]) for i, c, d in rows(p, "select id, created_at, description from pb_feedback where status='new' order by created_at desc") if not is_synthetic_feedback(d)])
    if exp3_n:
        out["exp3"] = cap(["权益 #%s · %s · %s · 到期 %s" % (eid, mail(uid), tier, tm(exp)) for eid, uid, tier, exp in rows(b, "select id,user_id,tier,expires_at from entitlements where status='active' and expires_at>=? and expires_at<? order by expires_at", (NOW, NOW + 3 * 86400))])
    if aband_n:
        out["aband"] = cap(["订单 #%s · %s · %s · 下单 %s" % (i, mail(u), t, tm(c)) for i, u, t, c in rows(b, "select id,user_id,title,created_at from orders where status in ('pending_payment','cancelled') and created_at>=? order by created_at desc", (NOW - 7 * 86400,))])
    if exp7_n:
        out["exp7"] = cap(["权益 #%s · %s · %s · 到期 %s" % (eid, mail(uid), tier, tm(exp)) for eid, uid, tier, exp in rows(b, "select id,user_id,tier,expires_at from entitlements where status='active' and expires_at>=? and expires_at<? order by expires_at", (NOW, NOW + 7 * 86400))])
    return out

def daily():
    b, m, p, t = ro(B), ro(M), ro(P), ro(T)
    y_lo, y_hi, w_lo = day(1), day(0), day(8)
    tot, ok, dead = health(m)
    sc = 1000 if q1(m, "select max(created_at) from account_health_events") > 10 ** 11 else 1
    new_dead = q1(m, "select count(distinct account_id) from account_health_events where state='session_dead' and created_at>=?", ((NOW - 86400) * sc,))
    stale = q1(m, "select count(*) from commerce_reservations where state='reserved' and reserved_until<?", (NOW,))
    exp_act = q1(b, "select count(*) from entitlements where status='active' and expires_at<?", (NOW,))
    exp3 = q1(b, "select count(*) from entitlements where status='active' and expires_at>=? and expires_at<?", (NOW, NOW + 3 * 86400))
    fb, synthetic_fb = feedback_counts(p)
    today = NOW_ET.strftime("%Y-%m-%d")
    prev = ([r for r in hist("daily.jsonl") if r["d"] < today] or [{}])[-1]
    def was(k):
        return "（昨日 %s）" % prev[k] if k in prev else ""
    try:
        bk_h = backup_age_hours(BK, NOW)
    except OSError:
        bk_h = None
    du = shutil.disk_usage("/")
    used = du.used * 100 // (du.used + du.free)
    failed = len([x for x in sh(["systemctl", "--failed", "--no-legend", "--no-pager"]).splitlines() if x.strip()])
    cd = cert_days()
    ps, pc = paid(b, y_lo, y_hi)
    ws, wc = paid(b, w_lo, y_lo)
    allp, allc = paid(b, 0, NOW + 1)
    nu = q1(b, "select count(*) from users where created_at>=? and created_at<?", (y_lo, y_hi))
    nu7 = q1(b, "select count(*) from users where created_at>=? and created_at<?", (w_lo, y_lo)) / 7.0
    no = q1(b, "select count(*) from orders where status<>'legacy_paid' and created_at>=? and created_at<?", (y_lo, y_hi))
    no7 = q1(b, "select count(*) from orders where status<>'legacy_paid' and created_at>=? and created_at<?", (w_lo, y_lo)) / 7.0
    pend = q1(b, "select count(*) from orders where status='pending_payment'")
    service_hi = NOW // 3600 * 3600
    r1, e1 = rollup(t, service_hi - 86400, service_hi)
    r0, _ = rollup(t, service_hi - 2 * 86400, service_hi - 86400)
    def line(cat, name):
        n, f = r1.get(cat, (0, 0)); n0, f0 = r0.get(cat, (0, 0))
        return "%s %s 次，失败 %s（前一日 %s）" % (name, format(n, ","), pct(f, n), pct(f0, n0))
    errs = "；".join("%s/%s %d" % (c, e or "未分类", f) for c, e, f in e1)
    tk = task_counts(p, NOW - 86400, NOW)
    queue = q1(p, "select count(*) from pb_queue where state='pending'")
    w = snapshot() if "--send" in sys.argv else wear()
    dets = details(b, m, p, dead, stale, exp_act, fb, exp3)
    dets['health_unknown'] = ["账号 …%s · 槽位 %s · %s · %s" % (aid[-8:], slot or '-', state, detail or '无诊断')
        for aid, slot, state, detail in m.execute("""SELECT a.account_id,a.slot_id,
            coalesce(h.state,'unchecked'),h.detail FROM accounts a LEFT JOIN account_health h
            ON h.account_id=a.account_id WHERE a.status='active' AND coalesce(h.state,'unchecked') NOT IN ('ok','session_dead') LIMIT 15""")]

    # ── action items，每条带编号和查询语句 ──────────────────────────────────
    # 格式：(priority, title, detail_lines, query)
    # priority: "urgent" | "today" | "info"
    action_items = []
    date_tag = NOW_ET.strftime("%Y%m%d")

    states = health_counts(m)['states']
    abnormal = {k: v for k, v in states.items() if k not in ('ok', 'session_dead')}
    stale_health = q1(m, """SELECT count(*) FROM accounts a LEFT JOIN account_health h
        ON h.account_id=a.account_id WHERE a.status='active' AND coalesce(h.checked_at,0)<?""", (NOW - 8 * 3600,))

    # A：账号健康
    if dead:
        dead_rows = dets.get('dead', [])
        # 拆出有活跃付费用户的（优先级更高）
        paid_dead = m.execute(
            """SELECT a.account_id, a.upstream_email, a.slot_id, h.last_ok_at
               FROM accounts a JOIN account_health h ON h.account_id=a.account_id
               WHERE a.purpose='paid' AND a.status='active' AND h.state='session_dead'
               AND EXISTS (SELECT 1 FROM pb_leases l
                           WHERE l.account_id=a.account_id AND l.released_at IS NULL)"""
        ).fetchall()
        if paid_dead:
            for pd in paid_dead:
                lok = tm(pd.get('last_ok_at'))
                action_items.append(("urgent",
                    "账号失效（有活跃付费用户）",
                    ["账号: %s" % pd.get('upstream_email',''),
                     "slot: %s | 最后正常: %s" % (pd.get('slot_id','-'), lok),
                     "查询: SELECT * FROM jobs WHERE payload_json LIKE '%%%s%%' "
                     "AND kind='chrome.keepalive' ORDER BY created_at DESC LIMIT 20"
                     % pd.get('account_id','')[:8]],
                    None))
        else:
            action_items.append(("urgent",
                "会话失效 %d/%d（以最近探测为准）" % (dead, tot),
                dead_rows[:5],
                "SELECT account_id,state,last_ok_at FROM account_health "
                "WHERE state='session_dead' ORDER BY last_ok_at DESC"))

    if abnormal:
        abnormal_rows = dets.get('health_unknown', [])
        action_items.append(("urgent",
            "账号待核验：" + "；".join("%s %d" % item for item in sorted(abnormal.items())),
            abnormal_rows[:5],
            "SELECT a.account_id,a.upstream_email,h.state,h.detail "
            "FROM accounts a LEFT JOIN account_health h ON h.account_id=a.account_id "
            "WHERE a.status='active' AND coalesce(h.state,'unchecked') "
            "NOT IN ('ok','session_dead','paused')"))

    if stale_health:
        action_items.append(("urgent",
            "账号健康观测超过8小时或从未探测 %d 个" % stale_health,
            [],
            "SELECT a.account_id,a.upstream_email,h.checked_at "
            "FROM accounts a LEFT JOIN account_health h ON h.account_id=a.account_id "
            "WHERE a.status='active' AND coalesce(h.checked_at,0)<%d" % (NOW - 8*3600)))

    # S：服务器
    if bk_h is None:
        action_items.append(("urgent", "本地备份产物状态未知；异地成功未核验", [], None))
    elif bk_h > 26:
        action_items.append(("urgent",
            "本地备份产物已 %.0f 小时没有更新" % bk_h, [], None))
    if used >= 90:
        action_items.append(("urgent", "磁盘已用 %d%%（剩 %d GiB）" % (used, du.free >> 30), [], None))
    elif used >= 80:
        action_items.append(("today", "磁盘已用 %d%%（剩 %d GiB）" % (used, du.free >> 30), [], None))
    if 'systemctl' in COLLECTION_ERRORS:
        action_items.append(("urgent", "系统服务采集失败，数量未知", [], None))
    elif failed:
        action_items.append(("urgent", "失败的系统服务 %d 个" % failed, [], None))
    if cd is not None and cd <= 14:
        action_items.append(("urgent", "证书 %d 天后到期" % cd, [], None))

    # F：反馈
    if fb:
        action_items.append(("today",
            "待处理反馈 %d 条%s" % (fb, was("fb")),
            dets.get('fb', [])[:3],
            "SELECT id,status,description,created_at FROM pb_feedback "
            "WHERE status='new' ORDER BY created_at DESC"))

    # R：续费
    if exp3:
        action_items.append(("today",
            "3 天内到期的付费权益 %d 个（续费机会）" % exp3,
            dets.get('exp3', [])[:3],
            "SELECT id,user_id,tier,expires_at FROM entitlements "
            "WHERE status='active' AND expires_at>=%d AND expires_at<%d "
            "ORDER BY expires_at" % (NOW, NOW + 3*86400)))

    # I：信息
    if stale:
        action_items.append(("info",
            "历史过期预占 %d（已不占席位，保留晚付补位）" % stale,
            dets.get('stale', [])[:3], None))
    if exp_act:
        action_items.append(("info",
            "历史过期权益 %d（按到期时间拒绝访问）" % exp_act,
            dets.get('exp_act', [])[:3], None))

    # open_items.txt 遗留事项（无编号，附在末尾）
    open_items = []
    if os.path.exists("/opt/chatshare-bot/open_items.txt"):
        open_items = [x.strip() for x in open("/opt/chatshare-bot/open_items.txt")
                      if x.strip() and not x.startswith("#")]

    # 生成带编号的 todo 列表（供旧版兼容路径使用）
    todo = []
    for item in action_items:
        pri, title, _, _ = item
        prefix = "⚠ " if pri in ("urgent",) else ""
        todo.append(prefix + title)
    if not any(x.startswith("⚠") for x in todo):
        todo.insert(0, "✅ 今日没有需要紧急处理的事项")
    ps, pc = paid(b, y_lo, y_hi)
    ws, wc = paid(b, w_lo, y_lo)
    allp, allc = paid(b, 0, NOW + 1)
    nu = q1(b, "select count(*) from users where created_at>=? and created_at<?", (y_lo, y_hi))
    nu7 = q1(b, "select count(*) from users where created_at>=? and created_at<?", (w_lo, y_lo)) / 7.0
    no = q1(b, "select count(*) from orders where status<>'legacy_paid' and created_at>=? and created_at<?", (y_lo, y_hi))
    no7 = q1(b, "select count(*) from orders where status<>'legacy_paid' and created_at>=? and created_at<?", (w_lo, y_lo)) / 7.0
    pend = q1(b, "select count(*) from orders where status='pending_payment'")
    service_hi = NOW // 3600 * 3600
    r1, e1 = rollup(t, service_hi - 86400, service_hi)
    r0, _ = rollup(t, service_hi - 2 * 86400, service_hi - 86400)
    errs = "；".join("%s/%s %d" % (c, e or "未分类", f) for c, e, f in e1)

    # ── 渲染带编号的 action items ───────────────────────────────────────────
    PRI_ICON = {"urgent": "🔴", "today": "🟡", "info": "⚪"}

    def render_items(items):
        lines = []
        counters = {}
        for pri, title, details_list, query in items:
            cat = {"urgent": "A", "today": "T", "info": "I"}.get(pri, "I")
            counters[cat] = counters.get(cat, 0) + 1
            item_id = "%s-%s-%03d" % (cat, date_tag, counters[cat])
            icon = PRI_ICON.get(pri, "⚪")
            lines.append("%s [%s] %s" % (icon, item_id, title))
            for d in (details_list or []):
                lines.append("   %s" % d)
            if query:
                lines.append("   查询: %s" % query)
        return lines

    urgent_items = [(p, t, d, q) for p, t, d, q in action_items if p == "urgent"]
    today_items  = [(p, t, d, q) for p, t, d, q in action_items if p == "today"]
    info_items   = [(p, t, d, q) for p, t, d, q in action_items if p == "info"]

    L = ["📊 ChatShare 日报", "%s · 美东 %s" % (NOW_ET.strftime("%m-%d"), NOW_ET.strftime("%H:%M")), ""]

    if urgent_items:
        L += ["🔴 需要立即处理"] + render_items(urgent_items) + [""]
    else:
        L += ["🟢 今日无紧急事项", ""]

    if today_items:
        L += ["🟡 今日跟进"] + render_items(today_items) + [""]

    if info_items:
        L += ["⚪ 信息"] + render_items(info_items) + [""]

    if synthetic_fb:
        L += ["   另有合成测试反馈 %d 条（未删除）" % synthetic_fb, ""]

    if open_items:
        L += ["📌 遗留事项"] + ["· " + x for x in open_items] + [""]

    def short(cat, name):
        n, f = r1.get(cat, (0, 0))
        return "%s　%s 次 · 失败 %s" % (name, format(n, ","), pct(f, n))

    L += ["💰 生意",
          "昨日付费入账（美东自然日）　%s · %d 笔" % (yuan(ps), pc),
          "日均（前 7 日）　%s · %.1f 笔" % (yuan(ws / 7.0), wc / 7.0),
          "新注册 %d · 待付款 %d" % (nu, pend),
          "累计　%s · %d 笔" % (yuan(allp), allc), ""]
    window = '%s – %s' % tuple(datetime.fromtimestamp(v, ET).strftime('%m-%d %H:%M %z') for v in (service_hi - 86400, service_hi))
    L += ["📡 服务（24 个完整小时，美东 %s）" % window,
          short("upstream", "上游"), short("ingress", "入口原始事件"),
          short("ws", "WebSocket 关闭"), short("send", "发送终态（含取消）")]
    L.append("旧版入口含正常 WS 关闭误计及重复拒绝；历史原始数据未改写")
    if errs:
        L.append("失败主因　" + errs)
    L += ["公益版　完成 %d · 失败 %d · 取消 %d · 未结束 %d · 排队 %d" % (
              tk['completed'], tk['failed'], tk['cancelled'], tk['unfinished'], queue),
          "已结束非取消任务成功率 %s（%d/%d；按近24小时启动批次）" % (
              pct(tk['completed'], tk['terminal_denominator']),
              tk['completed'], tk['terminal_denominator']), ""]
    backup = '未知' if bk_h is None else '%.0f 小时前' % bk_h
    L += ["🖥 机器",
          "磁盘 %d%%（剩 %d GiB）· 本地备份产物 %s" % (used, du.free >> 30, backup),
          "异地投递/恢复可用性未核验", wear_text(w)]
    if COLLECTION_ERRORS:
        L.append('⚠ 采集不完整：' + '、'.join(sorted(COLLECTION_ERRORS)))
    return "\n".join(L)

def trend(w):
    rows = hist("wear.jsonl")
    if not w:
        return "磨损趋势：读取失败"
    k = max(w, key=lambda x: w[x]["pct"])
    first = next((r for r in rows if k + "_tb" in r), None)
    days = (datetime.strptime(rows[-1]["d"], "%Y-%m-%d") - datetime.strptime(first["d"], "%Y-%m-%d")).days if first else 0
    if days < 3 or w[k]["pct"] <= 0:
        return "磨损趋势：数据积累中（已记 %d 天，至少需要 3 天以上）" % len(rows)
    tb_day = (w[k]["tb"] - first[k + "_tb"]) / float(days)
    if tb_day <= 0:
        return "磨损趋势：近 %d 天写入量几乎为零" % days
    return "磨损趋势：近 %d 天日均写入 %.2f TB；耐久消耗不等于故障概率，不推算剩余寿命" % (days, tb_day)

def weekly():
    b, m, p, t = ro(B), ro(M), ro(P), ro(T)
    lo, hi, plo = day(7), day(0), day(14)
    ps, pc = paid(b, lo, hi)
    qs, qc = paid(b, plo, lo)
    def chg(a, c):
        return "%+.2f 元" % ((a - c) / 100.0)
    mix = {}
    for title, cnt, s in b.execute("select o.title,count(*),sum(pe.price_cents) from payment_events pe join orders o on o.id=pe.order_id where pe.price_cents>0 and pe.received_at>=? and pe.received_at<? group by 1", (lo, hi)):
        a = mix.get(plan(title), (0, 0))
        mix[plan(title)] = (a[0] + cnt, a[1] + s)
    mix_s = "；".join("%s %d 笔 %s" % (k, v[0], yuan(v[1])) for k, v in mix.items()) or "无"
    reg = q1(b, "select count(*) from users where created_at>=? and created_at<?", (lo, hi))
    ordered = q1(b, "select count(distinct user_id) from orders where status<>'legacy_paid' and created_at>=? and created_at<?", (lo, hi))
    payers = q1(b, "select count(distinct o.user_id) from payment_events pe join orders o on o.id=pe.order_id where pe.price_cents>0 and o.status<>'legacy_paid' and pe.received_at>=? and pe.received_at<?", (lo, hi))
    aband = q1(b, "select count(*) from orders where status in ('pending_payment','cancelled') and created_at>=? and created_at<?", (lo, hi))
    renewed = q1(b, "select count(*) from orders where coalesce(renew_grant_id,'')<>'' and created_at>=? and created_at<?", (lo, hi))
    expired = q1(b, "select count(*) from entitlements where expires_at>=? and expires_at<?", (lo, hi))
    next7 = q1(b, "select count(*) from entitlements where status='active' and expires_at>=? and expires_at<?", (NOW, NOW + 7 * 86400))
    valid = q1(b, "select count(*) from entitlements where status='active' and expires_at>=?", (NOW,))
    pall = q1(b, "select count(distinct o.user_id) from payment_events pe join orders o on o.id=pe.order_id where pe.price_cents>0")
    rep = q1(b, "select count(*) from (select o.user_id from payment_events pe join orders o on o.id=pe.order_id where pe.price_cents>0 group by o.user_id having count(*)>=2)")
    sc = 1000 if q1(p, "select max(first_submitted_at) from pb_email_archive") > 10 ** 11 else 1
    vis = q1(p, "select count(*) from pb_visitors where created_at>=? and created_at<?", (lo, hi))
    tk = task_counts(p, lo, hi)
    wl_new = q1(p, "select count(*) from pb_email_archive where first_submitted_at>=? and first_submitted_at<?", (lo * sc, hi * sc))
    wl_all = q1(p, "select count(*) from pb_email_archive")
    wl = set((r[0] or "").lower() for r in p.execute("select email from pb_email_archive"))
    pe_set = set((r[0] or "").lower() for r in b.execute("select u.email from users u where u.id in (select o.user_id from payment_events pe join orders o on o.id=pe.order_id where pe.price_cents>0)"))
    tot, ok, dead = health(m)
    stale = q1(m, "select count(*) from commerce_reservations where state='reserved' and reserved_until<?", (NOW,))
    r1, e1 = rollup(t, lo, hi)
    r0, _ = rollup(t, plo, lo)
    def line(cat, name):
        n, f = r1.get(cat, (0, 0)); n0, f0 = r0.get(cat, (0, 0))
        return "%s %s 次，失败 %s（上周 %s）" % (name, format(n, ","), pct(f, n), pct(f0, n0))
    errs = "；".join("%s/%s %d" % (c, e or "未分类", f) for c, e, f in e1)
    w = snapshot() if '--send' in sys.argv else wear()
    ing_n, ing_f = r1.get("ingress", (0, 0))
    unk = sum(f for c, e, f in e1 if c == "ingress" and e in ("unknown", "", None))
    sug = []
    if dead: sug.append("核查 %d 个会话失效记录（当前健康 %d/%d），确认原因后重新授权" % (dead, ok, tot))
    if stale: sug.append("历史过期预占 %d 条，已不占席位；保留晚付补位记录" % stale)
    if ing_n and ing_f * 10 > ing_n and unk * 10 > ing_f * 8: sug.append("入口失败率 %s，其中 %s 没有分类，先补错误分类才能判断是攻击还是故障" % (pct(ing_f, ing_n), pct(unk, ing_f)))
    if aband >= 3 and aband >= payers: sug.append("本周放弃支付的订单 %d 笔，不少于付款用户 %d 人，检查支付环节" % (aband, payers))
    if next7: sug.append("下周有 %d 个付费权益到期，提前触达续费" % next7)
    items = []
    if os.path.exists("/opt/chatshare-bot/open_items.txt"):
        items = [x.strip() for x in open("/opt/chatshare-bot/open_items.txt") if x.strip()]
    def short(cat, name):
        n, f = r1.get(cat, (0, 0))
        return "%s　%s 次 · 失败 %s" % (name, format(n, ","), pct(f, n))
    L = ["📈 ChatShare 周报", "%s – %s（美东）" % ((NOW_ET - timedelta(days=7)).strftime("%m-%d"), (NOW_ET - timedelta(days=1)).strftime("%m-%d")), ""]
    L += ["💰 收入",
          "本周　%s · %d 笔" % (yuan(ps), pc),
          "上周　%s · %d 笔" % (yuan(qs), qc),
          "环比　%+.2f 元" % ((ps - qs) / 100.0),
          "套餐　" + mix_s, ""]
    L += ["🔁 漏斗（新系统）",
          "注册 %d → 下单 %d → 付款 %d" % (reg, ordered, payers),
          "放弃支付　%d 笔" % aband, ""]
    L += ["🔄 续费",
          "本周续费 %d · 到期 %d · 下周到期 %d" % (renewed, expired, next7),
          "复购 %d 人 / 付费 %d 人" % (rep, pall), ""]
    L += ["🌱 公益版引流",
          "访客 %d · 任务 %d（已结束非取消成功 %s；取消 %d，未结束 %d）" % (vis, tk['total'], pct(tk['completed'], tk['terminal_denominator']), tk['cancelled'], tk['unfinished']),
          "等候名单 +%d（累计 %d）· 已付费 %d 人" % (wl_new, wl_all, len(wl & pe_set)), ""]
    L += ["📡 可靠性（本周）", short("upstream", "上游"), short("ingress", "入口"), short("send", "发送")]
    if errs:
        L.append("失败主因　" + errs)
    L += ["", "🧩 容量", "有效付费权益 %d · 健康上游 %d/%d" % (valid, ok, tot), ""]
    L += ["🖥 机器", wear_text(w), trend(w), ""]
    dw = details(b, m, p, dead, stale, 0, 0, 0, 1, 1)
    if sug:
        L += ["✅ 本周建议"]
        for i, x in enumerate(sug):
            L.append("%d. %s" % (i + 1, x))
            k = "dead" if "掉线" in x else ("stale" if "过期预占" in x else ("aband" if "放弃支付" in x else ("exp7" if "下周有" in x else None)))
            if k:
                L += ["   " + d for d in dw.get(k, [])]
        L.append("")
    if items:
        L += ["📌 遗留"] + ["· " + x for x in items]
    return "\n".join(L)

def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else "daily"
    if cmd == "snapshot":
        print(snapshot())
        return
    if cmd == "daily" and "--full" not in sys.argv:
        import action_digest
        if "--preview-snapshot" in sys.argv:
            if "--send" in sys.argv:
                sys.exit("preview cannot send")
            action_digest.prepare(sys.modules[__name__], prepare_only=True)
            print("report_preview_saved")
            return
        if "--send" in sys.argv:
            try:
                import notify
                sent = action_digest.deliver(sys.modules[__name__], notify.send)
                print("report_sent" if sent else "report_already_sent", cmd)
                if sent:
                    snapshot()
            except Exception as ex:
                print("report_daily_failed", type(ex).__name__)
                sys.exit(1)
        else:
            print(action_digest.group_text(action_digest.collect(sys.modules[__name__])))
        return
    if cmd not in ("daily", "weekly") or (cmd == "daily" and "--send" in sys.argv):
        sys.exit("invalid report command")
    text = daily() if cmd == "daily" else weekly()
    if "--send" in sys.argv:
        try:
            import notify
            notify.send(text)
            print("report_sent", cmd)
        except Exception as ex:
            print("report_send_failed", type(ex).__name__)
            sys.exit(1)
    else:
        print(text)

if __name__ == "__main__":
    main()
