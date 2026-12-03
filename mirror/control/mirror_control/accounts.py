"""上游号：池子里有什么，以及镜像要的那一份凭据。

## 为什么凭据是**推给镜像**而不是让它查库

镜像不该有业务库的连接——那意味着聊天进程能读到用户表、订单表和钱。
它需要知道的只有一件事：手上这张凭证说的是哪个号，以及那个号怎么出网。
所以这一个模块把那些事实**组装成一份包**，由镜像通过内部接口取走
（`/internal/account/credentials`），它自己一行 SQL 都不写。

包的形状跟着镜像的 `config.Settings` 走，因为那是消费方：
`session_token_v2` / `jar` / `user_agent` / `originator` / `plan` / `proxy`。

## 额度按车的上限均分，所以上限也要一起给

镜像把账号的 feature 额度按席位数等分（`quota.py`：`remaining // seats`）。
「几个席位」不是账号的属性，是**这辆车的上限**——车上最小的车型。
号空着的时候还没有上限，用最大车型兜底：先按 5 份分，第一个人进来之后
车上就有一个明确的车型了。

它是随卖随变的，所以每次取包都重新算一遍，而不是存成账号上的一个字段。
"""
from __future__ import annotations

import json
import sqlite3

from . import clock, identity, serviceability
from .db import one

# 号空着时，额度先按几份分。见模块文档。
ASSUMED_CAP = 1


def get_on(conn: sqlite3.Connection, account_id: str) -> sqlite3.Row:
    row = one(conn, "SELECT * FROM accounts WHERE account_id=?", account_id)
    if row is None:
        raise KeyError(account_id)
    return row


def add_on(conn: sqlite3.Connection, account_id: str, tier: str = "plus",
           purpose: str = "paid", status: str = "active", egress_id: str | None = None,
           fingerprint: str = "", note: str = "", at: int | None = None) -> str:
    """把一个号放进池子。**已经在池子里就按这份记录改**（见下）。

    这四个字段（档位、用途、出口、指纹）是**号是什么**，由导入那份记录说了算：
    重新导入就是运营纠正它的方式。实测踩过：第一次导入之后想补指纹，导入器打印了
    「指纹 chrome120」，库里却还是空的——`INSERT OR IGNORE` 跳过了整条插入，
    而**导入看起来成功了**。

    不动的两样，各有各的理由：
      * `status` 是运营状态（在用/停用），导入一份凭据不该把一个停用的号改回在用；
      * `exclusive_user` 是一次售出，不是号的属性。
    """
    at = clock.now() if at is None else at
    conn.execute(
        """INSERT INTO accounts(account_id, tier, purpose, status,
                                egress_id, fingerprint, created_at, note)
           VALUES (?,?,?,?,?,?,?,?)
           ON CONFLICT(account_id) DO UPDATE SET
               tier=excluded.tier, purpose=excluded.purpose,
               egress_id=excluded.egress_id, fingerprint=excluded.fingerprint,
               note=CASE WHEN excluded.note <> '' THEN excluded.note ELSE note END""",
        (account_id, tier, purpose, status, egress_id, fingerprint, at, note),
    )
    return account_id


def put_credentials_on(conn: sqlite3.Connection, account_id: str,
                       session_token: str = "", access_token: str = "",
                       jar: dict[str, str] | None = None, user_agent: str = "",
                       originator: str = "", at: int | None = None,
                       cookie_expires: dict | None = None, binding_revision: int | None = None) -> int:
    """记一版凭据，返回版本号。

    更新是**新增一行**，不是覆盖（见迁移 0002）：排查「这个号昨天还能用、
    今天不行了」要先答「中间换过凭据吗」。
    """
    at = clock.now() if at is None else at
    row = one(conn, "SELECT MAX(version) AS v FROM account_credentials WHERE account_id=?",
              account_id)
    version = int(row["v"] or 0) + 1 if row is not None else 1
    if binding_revision is None:
        binding_revision = get_on(conn, account_id)["binding_revision"]
    conn.execute(
        """INSERT INTO account_credentials(account_id, version, session_token,
                                           access_token, jar, user_agent, originator,
                                           created_at, cookie_expires, binding_revision)
           VALUES (?,?,?,?,?,?,?,?,?,?)""",
        (account_id, version, session_token, access_token,
         json.dumps(jar or {}, ensure_ascii=False), user_agent, originator, at,
         json.dumps(cookie_expires or getattr(jar, "expires", {})), binding_revision),
    )
    return version


def quota_cap_on(conn, account_id):
    # No commercial quota division in the mirror resource plane.
    return 1


def credentials_for_on(conn: sqlite3.Connection, account_id: str, *, maintenance_task=None) -> dict | None:
    """镜像要的那一份包。没这个号、这个号不在了、或者还没有凭据，都返回 None。

    返回 None 而不是一个空包：一个没有凭据的号对镜像来说**不存在**，
    而「存在但进不去」会让每一次请求都在上游那里失败一次。

    **它只答在用的号。** 这是「把号下线」这条动作的生效方式：镜像按 TTL 取包，
    拿到 None 就停用那个号（`CarpoolAccounts.get` 里丢掉缓存），于是那个号上的
    乘客在几分钟内被拒——**不需要重启镜像**。所以这里过滤的是 `status`，
    而不是把判断留给镜像：一个不该服务的号，连凭据都不该发出去。
    """
    row = serviceability.serviceable_on(conn, account_id)
    if maintenance_task is not None:
        # Recovery-only caller must prove an exact running maintenance task.
        row = conn.execute("SELECT a.* FROM accounts a JOIN pb_leases l USING(account_id) "
            "JOIN pb_tasks t USING(lease_id) WHERE a.account_id=? AND l.lease_id=? AND t.task_id=? "
            "AND l.release_reason='admin_maintenance' AND t.state='running' AND a.status='paused'",
            (account_id, *maintenance_task)).fetchone()
    if row is None:
        return None
    cred = one(
        conn, """SELECT * FROM account_credentials WHERE account_id=?
                 ORDER BY version DESC LIMIT 1""",
        account_id,
    )
    if cred is None or not (cred["session_token"] or cred["jar"] not in ("", "{}")):
        return None

    proxy = ""
    if row["egress_id"]:
        egress = one(conn, "SELECT url, state FROM egress WHERE egress_id=?", row["egress_id"])
        if egress is None or egress["state"] == "off":
            return None
        proxy = egress["url"] or ""

    # 只有完整且通过一致性校验的档案才能服务。缺失或损坏时拒绝发凭据。
    profile = identity.from_row(row)
    if profile is None:
        return None

    commercial=conn.execute("SELECT pool_policy FROM commerce_policies WHERE account_id=?",(account_id,)).fetchone()
    from . import public_pool_policy
    if (public_pool_policy.active_on(conn) and conn.execute(
            "SELECT 1 FROM account_serving_sites WHERE account_id=? AND site='public'",(account_id,)).fetchone()
            and not conn.execute("SELECT 1 FROM pb_leases WHERE account_id=? LIMIT 1",(account_id,)).fetchone()):
        pool_policy="public_shared"
    elif commercial:
        # 有商业策略 ≠ 已经卖过。只要这个号还没有任何商业授权历史，它在公益侧
        # 仍然是"共享历史"的车——免费用户看到的东西和合并前一样。一旦卖出去
        # 过（哪怕只有一次），就必须收敛成座位隔离，否则公益乘客能翻到付费对话。
        sold=conn.execute("SELECT 1 FROM commerce_grants g JOIN pb_leases l ON g.grant_id=l.lease_id"
                          " WHERE l.account_id=? LIMIT 1",(account_id,)).fetchone()
        pool_policy=commercial[0] if sold else "public_shared"
    elif conn.execute("SELECT 1 FROM commerce_inventory WHERE account_id=?",(account_id,)).fetchone():
        pool_policy="shared_5"
    else:
        pool_policy="legacy"
    return {
        "pool_policy": pool_policy,
        "account_id": account_id,
        # Logging v2: which slot serves this account, for per-request logs.
        "slot_id": row["slot_id"] or "",
        "tier": row["tier"],
        # 镜像的 `policy.for_plan` 只认 free/plus；pro 暂时用测过的 plus 那一行。
        "plan": row["tier"],
        # 额度按几份分。随卖随变，所以每次取包都算一遍。
        "seats": quota_cap_on(conn, account_id),
        "fingerprint": profile.fingerprint,
        "proxy": proxy,
        "client": (json.loads(profile.as_json()) if profile is not None else None),
        "version": int(cred["version"]),
        # 号的「服务配置」版本：绑槽位、换代理、生成/重生成客户端档案都会 +1。
        # 镜像按 `(version, binding_version)` 决定要不要重建连接——只看凭据版本
        # 的话，给老号补档案这件事在镜像那里根本看不见（2026-10-18 实测：
        # 档案已在库里，页面却没有垫片，因为镜像一直用着建档前建好的连接）。
        "binding_version": int(row["serving_revision"]),
        "binding_revision": int(row["binding_revision"]),
        "session_token_v2": cred["session_token"],
        "access_token": cred["access_token"],
        "jar": json.loads(cred["jar"] or "{}"),
        "cookie_expires": json.loads(cred["cookie_expires"]),
        "user_agent": cred["user_agent"],
        "originator": cred["originator"] or "",
    }
