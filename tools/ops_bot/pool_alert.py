#!/usr/bin/env python3
"""商业站运维紧急告警。每 10 分钟由 cron 触发，检测四类需要立即处理的情况：

1. 号池容量耗尽（原有逻辑）
2. 有活跃付费用户的账号进入 session_dead
3. 同一账号 keepalive 连续失败 ≥ 3 次
4. admin connector_auth_failed（管理 API 不可用）

告警去重：每类异常仅在状态从"正常"变"异常"时发一次，持续异常每 6 小时
重发一次提醒，恢复后自动复位。

读库只读，不写业务表。
"""
import json
import os
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

M = "/opt/chatshare-commercial-production/state/mirror.sqlite3"
STATE = Path("/opt/chatshare-bot/pool-alert-state.json")
ADMIN_URL = "https://chatshare.tv/api/manage/commercial-pool/data/health"
MAX_REMIND = 6 * 3600   # 持续异常时最多每 6h 重发
KEEPALIVE_FAIL_THRESHOLD = 3   # 连续失败多少次触发告警
KEEPALIVE_WINDOW = 3600        # 看最近 1 小时内的失败记录


def ro():
    c = sqlite3.connect("file:%s?mode=ro" % M, uri=True, timeout=30)
    c.row_factory = sqlite3.Row
    c.execute("pragma query_only=1")
    return c


# ── 状态持久化 ───────────────────────────────────────────────────────────────

def load_state():
    if STATE.exists():
        try:
            return json.loads(STATE.read_text())
        except Exception:
            return {}
    return {}


def save_state(state):
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False))
    os.replace(tmp, STATE)


# ── 发送 ─────────────────────────────────────────────────────────────────────

def send_qq(text):
    sys.path.insert(0, "/opt/chatshare-bot")
    from notify import send
    return send(text)


def should_fire(state, key, now):
    """返回 True 表示应该发送告警（首次或超过重发间隔）。"""
    s = state.get(key, {})
    if not s.get("alerting"):
        return True
    return (now - s.get("last_sent", 0)) >= MAX_REMIND


def mark_alerting(state, key, now):
    state[key] = {"alerting": True, "last_sent": now}


def mark_clear(state, key):
    state[key] = {"alerting": False, "last_sent": 0}


# ── 检测 1：号池容量 ──────────────────────────────────────────────────────────

LIMITS = {"shared_5": 5, "shared_3": 3}
PRO_POLICY = "shared_5"


def _accounts_for(c, tier, pool_policy):
    rows = c.execute(
        "SELECT a.account_id, p.pool_policy FROM accounts a "
        "LEFT JOIN commerce_policies p ON p.account_id=a.account_id "
        "WHERE a.status='active' AND a.purpose='paid' AND a.tier=?",
        (tier,),
    ).fetchall()
    return [(r["account_id"], r["pool_policy"]) for r in rows
            if r["pool_policy"] in (None, pool_policy)]


def _occupied(c, account_id):
    r = c.execute(
        "SELECT COUNT(*) FROM pb_leases WHERE account_id=? AND released_at IS NULL",
        (account_id,),
    ).fetchone()
    return int(r[0]) if r else 0


def check_capacity(c, state, now, alerts):
    for policy in ("shared_5", "shared_3"):
        accts = _accounts_for(c, "plus", policy)
        if not accts:
            continue
        limit = LIMITS[policy]
        full = sum(1 for aid, _ in accts if _occupied(c, aid) >= limit)
        label = "5 人车" if policy == "shared_5" else "3 人车"
        key = "capacity_plus_" + policy
        if full >= len(accts):
            if should_fire(state, key, now):
                alerts.append(
                    "【⚠ 补号】商业站 Plus %s 已无空位：%d/%d 个账号全满。"
                    "请尽快补充一个 Plus 账号到 %s 槽位。"
                    % (label, full, len(accts), policy)
                )
            mark_alerting(state, key, now)
        else:
            mark_clear(state, key)

    pro_accts = _accounts_for(c, "pro", PRO_POLICY)
    if pro_accts:
        limit = LIMITS[PRO_POLICY]
        full = sum(1 for aid, _ in pro_accts if _occupied(c, aid) >= limit)
        key = "capacity_pro_shared_5"
        if full >= len(pro_accts):
            if should_fire(state, key, now):
                alerts.append(
                    "【⚠ 补号】商业站 Pro 5 人车已坐满。请补充一个 Pro 账号。"
                )
            mark_alerting(state, key, now)
        else:
            mark_clear(state, key)


# ── 检测 2：有活跃付费用户的账号进入 session_dead ─────────────────────────────

def check_session_dead(c, state, now, alerts):
    # 找 purpose=paid 且当前有活跃 lease 的账号
    rows = c.execute("""
        SELECT a.account_id, a.upstream_email, a.slot_id,
               h.state, h.last_ok_at, h.checked_at
        FROM accounts a
        JOIN account_health h ON h.account_id = a.account_id
        WHERE a.purpose = 'paid'
          AND a.status = 'active'
          AND h.state = 'session_dead'
          AND EXISTS (
              SELECT 1 FROM pb_leases l
              WHERE l.account_id = a.account_id
                AND l.released_at IS NULL
          )
    """).fetchall()

    active_dead = {r["account_id"]: r for r in rows}

    # 已知死号集合（持久化）
    known = set(state.get("session_dead_known", []))

    for aid, r in active_dead.items():
        key = "session_dead_" + aid
        if should_fire(state, key, now):
            last_ok = ""
            if r["last_ok_at"]:
                import datetime
                last_ok = "，最后正常 %s" % datetime.datetime.fromtimestamp(
                    r["last_ok_at"]).strftime("%m-%d %H:%M")
            alerts.append(
                "【🔴 账号失效】%s\n"
                "slot: %s%s\n"
                "建议：检查 keepalive 日志，考虑重新导入凭据\n"
                "查询：SELECT * FROM jobs WHERE payload_json LIKE '%%%s%%' "
                "AND kind='chrome.keepalive' ORDER BY created_at DESC LIMIT 20"
                % (r["upstream_email"], r["slot_id"] or "-", last_ok,
                   r["account_id"][:8])
            )
        mark_alerting(state, key, now)

    # 已恢复的账号清除状态
    for aid in list(known):
        if aid not in active_dead:
            mark_clear(state, "session_dead_" + aid)

    state["session_dead_known"] = list(active_dead.keys())


# ── 检测 3：keepalive 连续失败 ────────────────────────────────────────────────

def check_keepalive_failures(c, state, now, alerts):
    cutoff = now - KEEPALIVE_WINDOW
    # 找最近 1 小时内有 ≥ N 次 keepalive failed 的 webchat_id
    rows = c.execute("""
        SELECT payload_json, COUNT(*) AS n
        FROM jobs
        WHERE kind = 'chrome.keepalive'
          AND state = 'failed'
          AND created_at >= ?
        GROUP BY payload_json
        HAVING COUNT(*) >= ?
    """, (cutoff, KEEPALIVE_FAIL_THRESHOLD)).fetchall()

    firing_refs = {}
    for r in rows:
        try:
            ref = json.loads(r["payload_json"]).get("ref", "")
        except Exception:
            continue
        if not ref:
            continue
        # 找对应账号
        acc = c.execute(
            "SELECT account_id, upstream_email, slot_id FROM accounts "
            "WHERE slot_webchat_id = ? AND status = 'active'",
            (ref,),
        ).fetchone()
        if not acc:
            continue
        firing_refs[acc["account_id"]] = {
            "email": acc["upstream_email"],
            "slot": acc["slot_id"],
            "ref": ref,
            "count": r["n"],
        }

    known = set(state.get("keepalive_fail_known", []))

    for aid, info in firing_refs.items():
        key = "keepalive_fail_" + aid
        if should_fire(state, key, now):
            # 拿最近一次的失败原因
            last_fail = c.execute(
                "SELECT detail FROM jobs WHERE kind='chrome.keepalive' "
                "AND state='failed' AND payload_json LIKE ? "
                "ORDER BY created_at DESC LIMIT 1",
                ("%s%" % info["ref"],),
            ).fetchone()
            reason = last_fail["detail"] if last_fail else "未知"
            alerts.append(
                "【⚠ Keepalive 连续失败】%s\n"
                "slot: %s | 1小时内失败 %d 次 | 最近原因: %s\n"
                "查询：SELECT detail, created_at FROM jobs "
                "WHERE payload_json LIKE '%%%s%%' AND kind='chrome.keepalive' "
                "ORDER BY created_at DESC LIMIT 10"
                % (info["email"], info["slot"] or "-", info["count"],
                   reason, info["ref"][:16])
            )
        mark_alerting(state, key, now)

    for aid in list(known):
        if aid not in firing_refs:
            mark_clear(state, "keepalive_fail_" + aid)

    state["keepalive_fail_known"] = list(firing_refs.keys())


# ── 检测 4：admin connector_auth_failed ───────────────────────────────────────

def check_connector(state, now, alerts):
    """向 admin API 发一个轻量 HEAD 请求，检测 connector 是否可用。"""
    sys.path.insert(0, "/opt/chatshare-bot")
    try:
        from notify import load_env
        env = load_env()
    except Exception:
        return  # 无法读 env，跳过

    # 从 site.env 读 management key
    site_env_path = "/opt/chatshare-commercial-production/site.env"
    mgmt_key = ""
    try:
        for line in open(site_env_path):
            line = line.strip()
            if line.startswith("CHATSHARE_MANAGEMENT_COMMERCIAL_KEY="):
                mgmt_key = line.split("=", 1)[1].strip().strip('"').strip("'")
                break
    except Exception:
        return

    if not mgmt_key:
        return

    url = "https://chatshare.tv/api/manage/commercial-pool/data/health?page=1&per_page=1"
    # 用 admin session cookie 检测需要登录，改用直接探 control 端点
    # 通过 connector 的 403 vs 200 判断
    try:
        import subprocess
        result = subprocess.run(
            ["python3", "-c",
             "import sys; sys.path.insert(0,'/opt/chatshare-bot'); "
             "from notify import load_env; "
             "import urllib.request,json; "
             "req=urllib.request.Request("
             "'http://localhost:60562/internal/manage/v1/accounts?page=1&per_page=1',"
             "headers={'x-management-key':'%s','x-management-actor':'monitor',"
             "'x-management-owner':'commercial'});"
             "try:\n"
             "    r=urllib.request.urlopen(req,timeout=5)\n"
             "    print(r.status)\n"
             "except urllib.error.HTTPError as e:\n"
             "    print(e.code)\n"
             "except Exception as ex:\n"
             "    print('err')" % mgmt_key],
            capture_output=True, text=True, timeout=10
        )
        status = result.stdout.strip()
    except Exception:
        return

    key = "connector_auth"
    if status == "403":
        if should_fire(state, key, now):
            alerts.append(
                "【🔴 管理API不可用】commercial-pool connector 返回 403\n"
                "admin 管理界面和日报数据均不可用\n"
                "处理：检查 control.env 中 CHATSHARE_MANAGEMENT_KEY 与 "
                "site.env 中 CHATSHARE_MANAGEMENT_COMMERCIAL_KEY 是否一致"
            )
        mark_alerting(state, key, now)
    elif status in ("200", "404"):  # 404 表示路径问题但认证通过
        mark_clear(state, key)
    # err 或超时不改变状态，避免网络抖动误报


# ── 主程序 ────────────────────────────────────────────────────────────────────

def main():
    now = int(time.time())
    c = ro()
    state = load_state()
    alerts = []

    check_capacity(c, state, now, alerts)
    check_session_dead(c, state, now, alerts)
    check_keepalive_failures(c, state, now, alerts)
    c.close()

    check_connector(state, now, alerts)

    save_state(state)

    if alerts:
        text = "\n\n".join(alerts)
        print(text)
        try:
            resp = send_qq(text)
            print("SENT", resp)
        except Exception as ex:
            print("SEND-FAILED", type(ex).__name__, str(ex)[:200], file=sys.stderr)
            sys.exit(1)
    else:
        print("all clear")


if __name__ == "__main__":
    main()
