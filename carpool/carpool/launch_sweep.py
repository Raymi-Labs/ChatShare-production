"""上线前的错误面扫一眼：最近一天里，真有谁在撞错误吗。

    sudo PYTHONPATH=/opt/carpool /usr/bin/python3 -m carpool.launch_sweep --db /opt/carpool/state/carpool.db

## 为什么要有这一条

判据里每一条都验过，但那些验的都是**我们主动走的路**。真上线之后要回答的是另一个
问题：**此刻线上有没有人在撞错误，而那些错误是不是我们以为的那些。**

上线后第一次跑这一条时，24 小时里 455 条 `ok=0` 看起来吓人，逐类分下来是三堆：

  * **机器人扫描**（`/.env`、`/.azure/credentials.json`、`/app/.env` …）——它们拿到 404
    是**正确结果**，不是我们的问题；
  * **走查账号的流量**（那几个 `d6450452…` / `536347c6…` / `d42dccac…` 是走查用的车）；
  * **我自己当天的探针**（`ali-verify-*` / `ali-probe-*` 是验签探针，它们进了待办恰好
    说明两道支付闸在工作）。

三堆一分，剩下的才是要看的。所以这一条**给分类，不给一个吓人的总数**。

## 分类靠什么

按 actor 和 detail 的形状分。**不猜**：机器人的特征是「路径里有 `.env` / `credentials`
这种名字」；走查的特征是「actor 是池子里那几辆走查车的号」；探针的特征是「detail 里
那笔流水的名字带 `verify` / `probe`」。

分类不出来的一律算「要看」——**宁可多报一条，也不要漏掉一条真的**。
"""
from __future__ import annotations

import argparse
import re
import sqlite3
import sys
import time

# **我们自己的页面**。分类的规则是「404 且不在这个清单里 → 那是扫描」——
# 比穷举机器人的路径稳得多：第一版是枚举 `.env` / `credentials` 这些名字，
# 上线后第一次跑就漏了 164 条（`/config/config.js`、`/vendor/composer/installed.json`、
# `/.gsutil/boto` …），而**加正则永远追不上**：那份清单是别人写的。
#
# 反过来问就封闭了：我们的路由是我们自己写的，一共这么多。
OUR_PAGES = ("/store", "/help", "/about", "/privacy", "/terms", "/status",
             "/robots.txt", "/sitemap.xml", "/login", "/register", "/logout",
             "/dashboard", "/orders", "/usage", "/account", "/announcements",
             "/history", "/verify", "/forgot", "/reset", "/undelete", "/order",
             "/pay/", "/upgrade/", "/free/claim", "/chat/enter", "/c/",
             "/admin", "/static/", "/internal/")

# 我们自己发布的**文件页**。它们长着文件的形状，所以扫描器那条规则要先把
# 它们放行——`/robots.txt` 要是 404 了，那是最该看的一条，不是扫描。
OUR_FILES = ("/robots.txt", "/sitemap.xml")


def _is_ours(path: str) -> bool:
    """这个路径是不是我们自己的页面。

    两条规矩都是踩出来的：

      * **`/` 不进前缀表**，它由精确匹配那一支管。它是每个路径的头一个字符，
        拿它当前缀等于「所有路径都是我们的」——第一版就是这样，440 条机器人
        扫描全部掉进了「要看」，而那一堆的意义正是别让它们混进来。
      * **前缀要停在路径段边界上**：`/admin` 不该匹配 `/administrator/…`。
        这个也是测试抓出来的（`/administrator/components/com_baforms/…` 那条扫描
        被算成了我们的页面）。
    """
    if path == "/":
        return True
    # **一律要停在段边界上**：`/admin` 只匹配 `/admin` 与 `/admin/…`，
    # 不匹配 `/administrator/…`。不带斜杠的条目也要补一个斜杠再比——
    # 少这一个斜杠就是「`/administrator` 是我们的页面」，而它是扫描。
    return any(path == page.rstrip("/")
               or path.startswith(page if page.endswith("/") else page + "/")
               for page in OUR_PAGES)


def _is_scan(row) -> bool:
    """这一条是不是「别人的扫描器在敲门」。

    两条同时成立才算：**它是 404**，而**那不是我们的页面**。少了第一条，
    我们自己页面上的 500 会被当成扫描；少了第二条，扫描器打到一个真实路由上
    （比如 `/login` 的垃圾 POST）会被当成我们的问题。

    第三条是后来补的，因为上线后真的漏了：**最后一段长得像文件名**的 404，
    哪怕它在我们某个前缀底下，也是扫描。`/admin/.env` 就是这么漏进「要看」的——
    `/admin` 是我们的页面（前缀匹配成立），于是它被算成「我们的 404」，
    而它其实是有人在探我们后台的 `.env`。
    """
    parts = str(row["detail"] or "").split()
    # 看**最后一个词**是不是状态码，不去比那个箭头字符：它在两处不是同一个
    # 码位（第一版就是这里没匹配上，于是 440 条全掉进了「要看」）。
    if len(parts) < 3 or parts[-1] != "404":
        return False
    path = parts[1].split("?", 1)[0]
    # 我们**自己的文件页**先放行：`/robots.txt`、`/sitemap.xml` 长着文件的
    # 形状，可它们是我们发布的页面——它们要是 404 了，那正是最该看的一条。
    if path in OUR_FILES:
        return False
    # **只在 404 上问这一句**：我们真实的带扩展名的路径（`/robots.txt`、
    # `/sitemap.xml`）是 200，根本走不到这里；而一个 404 的最后一段只要长得
    # 像文件，就不是我们写的路由。
    if SCAN_TAIL.search(path.rstrip("/").rsplit("/", 1)[-1]):
        return True
    return not _is_ours(path)
# 我们自己的探针：验签与探活用的流水名。
PROBE = re.compile(r"(ali-verify|ali-probe|probe-|verify-)", re.I)

# 扫描器打出来的「文件名形状」的尾巴。**只在 404 上问**，理由见 `_is_scan`：
# 我们自己真实的带扩展名的路径（`/robots.txt`、`/sitemap.xml`）是 200，
# 走不到这里；而一个 404 的最后一段只要长得像文件，就不是我们写的路由。
_SCAN_EXTS = ("env", "php", "php3", "php4", "php5", "php7", "phtml", "asp", "aspx",
              "jsp", "yaml", "yml", "ini", "sql", "sqlite", "db", "bak", "old",
              "orig", "save", "swp", "swo", "zip", "tar", "gz", "tgz", "rar",
              "log", "json", "js", "mjs", "map", "xml", "txt", "conf", "config",
              "credentials", "pem", "key", "crt", "local", "prod", "dev", "test",
              "stage", "backup")
SCAN_TAIL = re.compile(r"^\.|\.(" + "|".join(_SCAN_EXTS) + r")$", re.I)


WINDOW = 86400


def _walk_cars(conn: sqlite3.Connection) -> set[str]:
    """走查用过的号（12 位前缀）。

    走查用户的邮箱都在 `@chatshare.invalid` 下，这一点是稳定的；**不稳定的是
    他们坐哪儿**——`stage_acceptance clean` 会把铺出来的席位删掉，而删除之后
    只看 `seat_bindings` 就一个走查车也找不到。

    2026-10-16 就是这么漏的：36 小时里那 12 条 `upstream 400` 和 3 条
    `upstream 403` 全出在三个走查车上，而它们全掉进了「要看」——因为清理之后
    那三个号在 `seat_bindings` 里已经不存在了（当时只剩 1 个号还挂着）。

    所以取**两份来源的并集**：现在挂着的席位，加上他们**留下过对话**的号
    （对话不随收场删除，它是那条痕迹里活下来的那一半）。
    """
    rows = conn.execute(
        """SELECT b.account_id AS account_id FROM seat_bindings b
           JOIN entitlements e ON e.entitlement_id = b.entitlement_id
           JOIN users u ON u.user_id = e.user_id
           WHERE u.email LIKE '%@chatshare.invalid'
           UNION
           SELECT v.account_id AS account_id FROM conversations v
           JOIN users u ON u.user_id = v.user_id
           WHERE u.email LIKE '%@chatshare.invalid'""").fetchall()
    return {str(r["account_id"])[:12] for r in rows if r["account_id"]}


def sweep(db: str, window: int = WINDOW) -> int:
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    since = int(time.time()) - window
    rows = conn.execute(
        """SELECT at, source, action, actor, detail FROM request_log
           WHERE ok=0 AND at > ? ORDER BY at DESC""", (since,)).fetchall()
    total = conn.execute("SELECT COUNT(*) FROM request_log WHERE at > ?",
                         (since,)).fetchone()[0]

    # 走查车是**查出来的**：走查用户的邮箱都在测试域下，他们坐过的号就是走查车。
    # 用 uuid 前缀去猜（比如「含 walk 的」）是错的——那些 id 里没有这种字。
    # 而且要看**两份来源**，理由见 `_walk_cars`。
    walk_cars = _walk_cars(conn)
    buckets: dict[str, list[sqlite3.Row]] = {
        "机器人扫描（404 是正确结果）": [], "走查账号的流量": [], "我们自己的探针": [],
        "—— 要看 ——": [],
    }
    for row in rows:
        detail = str(row["detail"] or "")
        actor = str(row["actor"] or "")
        if _is_scan(row):
            buckets["机器人扫描（404 是正确结果）"].append(row)
        elif PROBE.search(detail):
            buckets["我们自己的探针"].append(row)
        elif any(car in actor or car in detail for car in walk_cars if car):
            buckets["走查账号的流量"].append(row)
        else:
            buckets["—— 要看 ——"].append(row)

    print(f"最近 {window // 3600} 小时：{total} 条请求，其中 {len(rows)} 条 ok=0\n")
    for name, group in buckets.items():
        print(f"{name}：{len(group)} 条")
        for row in group[:6]:
            when = time.strftime("%m-%d %H:%M", time.localtime(row["at"]))
            print(f"    {when}  {row['source']}/{row['action']}  {str(row['detail'] or '')[:70]}")
    print()
    print("要看的那一堆就是上线后真正要处理的。其余三堆各有各的解释，别混在一起数。")
    return len(buckets["—— 要看 ——"])


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="上线前的错误面扫一眼")
    parser.add_argument("--db", default="/state/carpool.db")
    parser.add_argument("--hours", type=int, default=24)
    args = parser.parse_args(argv)
    return 0 if sweep(args.db, args.hours * 3600) == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
