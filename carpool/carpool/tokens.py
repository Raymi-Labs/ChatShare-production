"""邮件里的一次性令牌：验证邮箱、重置密码。

## 只有两种，没有第三种

PRD 定下来的：**除了这两封和注销撤销，不发任何邮件**。没有到期提醒、
没有营销、没有「您的订单已创建」。提醒走 Dashboard 上的提示条——
用户打开站点就看得到，而邮件只会让他把我们标成垃圾。

## 两种令牌的有效期不一样，这是有理由的

  * 验证邮箱 **24 小时**。用户可能明天才打开邮箱，而这个链接的后果只是
    「确认这个邮箱是我的」——晚一点确认没有坏处。
  * 重置密码 **1 小时**。它能改密码，也就是能接管账号。窗口要短。

## 同一种令牌，新发的让旧的失效

点了三次「忘记密码」，收到三封信，**只有最后那封能用**。
不这样做的话，一封躺在收件箱里两小时的旧信仍然能改密码——
而用户以为自己刚才那次操作已经把前面的作废了。

## 查「这个链接对不对」时不说原因

不存在、过期、用过——都返回 None。调用方只能说「链接无效或已过期」。
"""
from __future__ import annotations

import sqlite3

from . import clock, ids
from .db import one

VERIFY = "verify"
RESET = "reset"

TTL = {
    VERIFY: 24 * clock.HOUR,
    RESET: 1 * clock.HOUR,
}


def issue_on(conn: sqlite3.Connection, user_id: str, kind: str, at: int) -> str:
    """发一个令牌，返回令牌值。**同一个用户同一种类的旧令牌全部作废。**

    作废用的是「标记已使用」而不是删除：删了就答不了
    「用户说他点的链接提示无效」——到底是过期了还是被新的顶掉了。
    """
    if kind not in TTL:
        raise ValueError(kind)
    conn.execute(
        """UPDATE email_tokens SET used_at=?
           WHERE user_id=? AND kind=? AND used_at=0""",
        (at, user_id, kind),
    )
    token = ids.token()
    conn.execute(
        """INSERT INTO email_tokens(token, user_id, kind, expires_at, created_at)
           VALUES (?,?,?,?,?)""",
        (token, user_id, kind, at + TTL[kind], at),
    )
    return token


def consume_on(conn: sqlite3.Connection, token: str, kind: str,
               at: int) -> str | None:
    """用掉一个令牌，返回 `user_id`；不能用时返回 None。

    和进入票据一样，单次使用靠**原子 UPDATE 看 rowcount**，不是先查再写。
    用户双击邮件链接会发两个请求，先查再写的话两个都会通过——
    对验证邮箱无害，但对重置密码意味着那个链接能用两次。

    `kind` 要对得上：验证邮箱的令牌不能用来改密码。
    不检查的话，一个 24 小时有效的令牌就成了一个 24 小时有效的改密权限。
    """
    cur = conn.execute(
        """UPDATE email_tokens SET used_at=?
           WHERE token=? AND kind=? AND used_at=0 AND expires_at>?""",
        (at, token, kind, at),
    )
    if cur.rowcount != 1:
        return None
    row = conn.execute("SELECT user_id FROM email_tokens WHERE token=?",
                       (token,)).fetchone()
    return row["user_id"] if row else None


def used_verify_for_on(conn: sqlite3.Connection, token: str) -> str | None:
    """这个验证令牌**已经用过**，而且那是谁。

    `consume_on` 对用过的令牌一律返回 None，于是「同一个链接被打开了两次」
    看起来和「链接是伪造的」一模一样——而**浏览器真的会打开两次**：
    实测在真机上点验证链接，页面上出现的是「这个链接无效或已过期」，
    而库里那个用户其实已经验证成功了（令牌在第一次请求时就消耗掉了）。

    对用户来说，那是一条让人回头再去申请一封新邮件的错误提示，而他什么都没做错。
    所以这条查询只用于**验证邮箱**这一类令牌：用过了 + 那个人现在确实已验证
    → 当成成功。**重置密码绝不能用它**：一个用过的改密令牌再被接受一次，
    就是一条改密后门。
    """
    row = one(conn, "SELECT user_id, kind, used_at FROM email_tokens WHERE token=?",
              token)
    if row is None or row["kind"] != VERIFY or not row["used_at"]:
        return None
    user = one(conn, "SELECT verified_at FROM users WHERE user_id=?", row["user_id"])
    if user is None or not user["verified_at"]:
        return None
    return str(row["user_id"])


def purge_on(conn: sqlite3.Connection, at: int, keep_days: int = 7) -> int:
    """删掉过期很久的令牌行。后台任务调用。"""
    cur = conn.execute("DELETE FROM email_tokens WHERE expires_at < ?",
                       (at - keep_days * clock.DAY,))
    return cur.rowcount
