#!/usr/bin/env python3
# ChatShare ops bot: daily/weekly reports -> QQ group via official OpenAPI. Reads DBs read-only.
import json, os, shutil, sqlite3, sys, time, urllib.request, urllib.error
from datetime import datetime
from zoneinfo import ZoneInfo
B = "/opt/chatshare-commercial-production/business-state/business.sqlite3"
M = "/opt/chatshare-commercial-production/state/mirror.sqlite3"
P = "/home/ubuntu/chatshare-public-benefit/production/site-state/public.sqlite3"
BK = "/var/lib/chatshare-offsite-origin"
ENV = "/etc/chatshare-bot/bot.env"
ET = ZoneInfo("America/New_York")

def ro(p):
    c = sqlite3.connect("file:%s?mode=ro" % p, uri=True, timeout=30)
    c.execute("pragma query_only=1")
    return c

def yuan(fen):
    return "%.2f 元" % ((fen or 0) / 100)

def paid(c, lo, hi):
    return c.execute("select coalesce(sum(price_cents),0),count(*) from payment_events where price_cents>0 and received_at>=? and received_at<?", (lo, hi)).fetchone()

def health(p):
    r = dict(ro(p).execute("select h.state,count(*) from account_health h join accounts a on a.account_id=h.account_id where a.status='active' group by h.state").fetchall())
    ok = r.get("ok", 0); dead = r.get("session_dead", 0)
    return "%d 正常 / %d 掉线 / %d 其他" % (ok, dead, sum(r.values()) - ok - dead)

def daily(now):
    c = ro(B)
    h = paid(c, 0, now - 86400)
    t = paid(c, now - 86400, now + 1)
    d = datetime.fromtimestamp(now, ET).strftime("%m-%d")
    return "【ChatShare 商业版日报】%s（美东）\n历史已有订单：%s（%d 笔）\n今日新增订单：%s（%d 笔，统计过去 24 小时）" % (d, yuan(h[0]), h[1], yuan(t[0]), t[1])

def weekly(now):
    c = ro(B); lo = now - 7 * 86400
    w = paid(c, lo, now + 1); allp = paid(c, 0, now + 1)
    nu = c.execute("select count(*) from users where created_at>=?", (lo,)).fetchone()[0]
    tu = c.execute("select count(*) from users").fetchone()[0]
    done, fail, tot = ro(P).execute("select coalesce(sum(state='completed'),0),coalesce(sum(state='failed'),0),count(*) from pb_tasks where started_at>=?", (lo,)).fetchone()
    du = shutil.disk_usage("/")
    bk = max((os.path.getmtime(os.path.join(BK, f)) for f in os.listdir(BK)), default=0)
    a = datetime.fromtimestamp(lo, ET).strftime("%m-%d"); b = datetime.fromtimestamp(now, ET).strftime("%m-%d")
    return ("【ChatShare 周报】%s 至 %s（美东）\n商业版：近 7 天新增订单 %s（%d 笔），累计 %s（%d 笔）；新增注册 %d 人，总计 %d 人\n公益版：近 7 天任务 %d 个，完成 %d，失败 %d\n账号池：商业 %s；公益(启用) %s\n服务器：磁盘已用 %d%%（剩余 %d GB）；最近一次离站备份 %d 小时前"
            % (a, b, yuan(w[0]), w[1], yuan(allp[0]), allp[1], nu, tu, tot, done, fail, health(M), health(P), du.used * 100 // (du.used + du.free), du.free >> 30, (now - bk) // 3600))

def load_env():
    e = {}
    for l in open(ENV):
        l = l.strip()
        if l and not l.startswith("#") and "=" in l:
            k, v = l.split("=", 1); e[k.strip()] = v.strip().strip('"').strip("'")
    return e

def post(url, body, headers):
    r = urllib.request.Request(url, json.dumps(body).encode(), headers, method="POST")
    with urllib.request.urlopen(r, timeout=20) as f:
        return json.loads(f.read().decode() or "{}")

def send(text):
    e = load_env()
    t = post("https://bots.qq.com/app/getAppAccessToken", {"appId": e["QQ_APP_ID"], "clientSecret": e["QQ_APP_SECRET"]}, {"Content-Type": "application/json"})["access_token"]
    return post("https://api.sgroup.qq.com/v2/groups/%s/messages" % e["QQ_GROUP_OPENID"], {"content": text, "msg_type": 0}, {"Authorization": "QQBot " + t, "Content-Type": "application/json"})

def main():
    a = sys.argv[1:]
    kind = a[0] if a else "daily"
    now = int(time.time())
    text = daily(now) if kind == "daily" else weekly(now)
    print(text)
    if "--send" in a:
        try:
            print("SENT", send(text))
        except urllib.error.HTTPError as ex:
            print("SEND-FAILED", ex.code, ex.read().decode()[:300]); sys.exit(1)
        except Exception as ex:
            print("SEND-FAILED", type(ex).__name__, str(ex)[:200]); sys.exit(1)

if __name__ == "__main__":
    main()
