"""落地页、概览、商店、帮助，以及站点自己的样式表。

概览页的硬要求（PRD 03 / 方案 6.6），三条都不是优化项而是验收项：

  * 首屏数据全部由服务端写进 HTML，不等前端再发一次请求；
  * 首屏**不访问上游**——账号健康读 `state_cards` 这份本地缓存，不在打开页面时
    去探测上游；
  * 整页的数据在路由里**一次读完**再交给模板，模板里没有查询，也就没有 N+1。

显示用的数字一律从库里取。PRD 明确禁止编造社会证明：「已有 7,234 人」这类
数字是草案里被撤回的内容，这里一个都不出现。
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, RedirectResponse

from chatshare import clock
from chatshare.commerce import benefits, credits, offers
from chatshare.errors import NoCapacity
from chatshare.pool import allocate
from chatshare.site.deps import DbDep, MaybeUserDep, UserDep
from chatshare.site.templates import STATIC_DIR, render

router = APIRouter()

# 开始使用清单「不再显示」的状态放在 cookie 里。
#
# 为什么不是一张表：这是**界面偏好**，不是账本里的任何东西。为了一个右上角的
# 开关加一张表，还要为它写迁移，代价大于收益（PRD Q25 只要求「可以不再显示」，
# 没要求跨设备同步）。代价说清楚：换台电脑会再出现一次。
ONBOARD_COOKIE = "cs_onboard"

# 到货提醒的关注列表也放 cookie，理由同上：它只影响下次打开商品页时提不提示。
WATCH_COOKIE = "cs_watch"

# 已使用天数给一次轻量祝贺（PRD 03 Q39）。只在这三天说一句，别的时候不打扰。
MILESTONES = {7: "满一周了", 30: "满一个月了", 90: "满三个月了"}

DURATIONS = offers.DURATIONS
DEFAULT_TIER = "plus"
DEFAULT_VEHICLE = 5
DEFAULT_DAYS = 30
# PRD Q47 指定的默认推荐：Plus 5 人车 30 天（¥31，目录里最便宜的一项）。
RECOMMENDED = offers.make_offer_id(DEFAULT_TIER, DEFAULT_VEHICLE, DEFAULT_DAYS)


# ---------------------------------------------------------------- 样式表


def _stylesheet():
    """站点自己的样式表。

    真正的文件在 `chatshare/site/static/site.css`——**随包分发**，不是
    `app.py` 里那个 `/static` 挂载点指向的 `data_dir/static`（那是运行期数据
    目录，部署时会被当成数据搬走或清掉）。所以这里自己发一次，而不是往数据目录
    里写一份副本。

    两个地址，各有各的用处：

    * `/assets/site.css`——站内页面用的，语义清楚，且不依赖路由注册顺序；
    * `/static/site.css`——后台页面已经写死了这个地址（app.py 那个挂载点的
      惯例）。这条路由注册在挂载之前，因此先匹配到；留着它是为了让那些页面
      不必改一行就有样式。
    """
    return FileResponse(STATIC_DIR / "site.css", media_type="text/css",
                        headers={"cache-control": "public, max-age=86400"})


@router.get("/assets/site.css")
async def site_css():
    return _stylesheet()


@router.get("/static/site.css")
async def site_css_mounted():
    return _stylesheet()


# ---------------------------------------------------------------- 落地页


@router.get("/")
async def landing(request: Request, user: MaybeUserDep):
    """介绍页。匿名访问最先看到的就是它（PRD Q16）。

    首屏只讲结果：不用翻墙、不用美元卡、几个人拼一个号、**对话互相看不见**。
    最后一条是用户定义的核心差异，现有落地页没提，这里必须提。
    """
    return render(request, "landing.html", user=user)


# ---------------------------------------------------------------- 帮助


CLOSED_SHARED = (
    "账号级设置与个性化（改邮箱、改密码、双重验证、删除账号）",
    "记忆、Projects、Health、连接器等个人空间",
    "公开分享对话",
    "账单与支付",
    "Work / Codex",
)

OPEN_SOLO = "设置、个性化、帮助页和 9 个个人空间页"


@router.get("/help")
async def help_page(request: Request, user: MaybeUserDep):
    return render(request, "help.html", user=user, closed_shared=CLOSED_SHARED,
                  open_solo=OPEN_SOLO)


# ---------------------------------------------------------------- 商店


@dataclass(frozen=True)
class Plan:
    offer_id: str
    vehicle: int
    days: int
    price_minor: int
    sold_out: bool


@dataclass(frozen=True)
class StoreView:
    tier: str
    days: int
    plans: tuple[Plan, ...]
    other_tier: str
    recommended: str            # 默认推荐那一项的 offer_id
    arrivals: tuple[int, ...]   # 关注过、现在又有空位的车型


def _sold_out_on(conn: sqlite3.Connection, listed: tuple[offers.Offer, ...]) -> set[str]:
    """这批商品里哪些已经没空位。

    直接问号池的 `pick_paid`，不自己数座位：售罄判断只有一个出处
    （PRD Q44）。它抛 `NoCapacity` 就是售罄，没有第二种回答方式。
    """
    out: set[str] = set()
    for offer in listed:
        try:
            allocate.pick_paid(conn, tier=offer.tier, vehicle=offer.vehicle)
        except NoCapacity:
            out.add(offer.offer_id)
    return out


async def _store_view(db, *, tier: str, days: int, watched: list[int]) -> StoreView:
    listed = tuple(o for o in await offers.listed(db, days=days) if o.tier == tier)

    def job(conn: sqlite3.Connection) -> StoreView:
        sold = _sold_out_on(conn, listed)
        plans = tuple(Plan(o.offer_id, o.vehicle, o.days, o.price_minor, o.offer_id in sold)
                      for o in sorted(listed, key=lambda o: o.vehicle))
        return StoreView(
            tier=tier, days=days, plans=plans,
            other_tier="pro" if tier == "plus" else "plus",
            recommended=RECOMMENDED,
            arrivals=tuple(p.vehicle for p in plans
                           if p.vehicle in watched and not p.sold_out),
        )

    return await db.run_read(job)


def _watched(request: Request) -> list[int]:
    raw = request.cookies.get(WATCH_COOKIE, "")
    return [int(part) for part in raw.split(",") if part.strip().isdigit()]


@router.get("/store")
async def store(request: Request, db: DbDep, user: MaybeUserDep,
                tier: str = DEFAULT_TIER, days: int = DEFAULT_DAYS,
                watch: int = 0):
    """套餐与价格。

    只展开 30 天，7 天和 90 天折在「其他时长」里；默认落在 Plus 5 人车 30 天
    （PRD Q47）。售罄的车型**照常列出**并写明原因，不整个消失——PRD 04 要求
    同时给出同档位还有空位的其他车型。
    """
    tier = tier if tier in offers.TIERS else DEFAULT_TIER
    days = days if days in DURATIONS else DEFAULT_DAYS
    watched = _watched(request)

    view = await _store_view(db, tier=tier, days=days, watched=watched)
    response = render(request, "store.html", user=user, view=view)
    if watch:
        # 关注一个售罄的车型。下次打开这一页时如果它有空位，就在顶部提示。
        # 用 GET 参数而不是表单：这一页不需要脚本，一个链接就能做到。
        remaining = sorted({*watched, watch})
        response.set_cookie(WATCH_COOKIE, ",".join(str(v) for v in remaining),
                            max_age=90 * clock.DAY, httponly=True, samesite="lax", path="/")
    return response


# ---------------------------------------------------------------- 概览


@dataclass(frozen=True)
class Card:
    """一张权益卡。字段就是卡片上要显示的每一项，模板不再自己算。"""

    entitlement_id: str
    tier: str
    vehicle: int
    ends_at: int
    retained_until: int
    live: bool              # 现在还能用
    paid: bool
    health: str             # normal / busy / fault；空 = 这个权益还没有席位
    health_reason: str
    health_notice: str      # 给用户看的那一句话，按真实原因写（PRD Q70）
    swapped: bool
    reminder: int | None    # 7 / 3 / 1 / 0（到期当天）；None = 不提醒


@dataclass(frozen=True)
class Overview:
    cards: tuple[Card, ...]
    credits: int
    credits_until: int      # 余额下一次变化（最早到期的那笔）的时刻，0 = 不会变
    verified: bool
    first_message: bool
    on_trial: bool
    pending_orders: int
    joined_days: int
    milestone_note: str     # 恰好在 7/30/90 天时的那句话，否则空
    announcement: sqlite3.Row | None


def _reminder_for(ends_at: int, now: int) -> int | None:
    """到期前 7、3、1 天和到期当天给提示条（PRD 04 Q43）。"""
    days = -(-(int(ends_at) - int(now)) // clock.DAY)
    if days in (7, 3, 1):
        return days
    return 0 if days <= 0 else None


def _overview_on(conn: sqlite3.Connection, user_id: str, now: int, *,
                 outage: bool) -> Overview:
    """整页的数据一次查完。

    刻意不用「先查权益、再逐个查账号健康」那种写法：那正是 N+1，权益数量一多
    服务端处理时间就随份数增长（方案 6.6 要求 ≤ 50 毫秒）。这里用一条 LEFT JOIN
    把状态卡一起带出来——`state_cards` 是本地表，读它不产生任何上游请求。
    """
    cards = []
    for row in conn.execute(
        """SELECT e.entitlement_id, e.tier, e.vehicle, e.ends_at, e.retained_until,
                  e.state, e.source_order_id, a.status AS lifecycle,
                  c.status AS health, c.reason AS health_reason,
                  COALESCE(g.state, '') AS egress_state,
                  (SELECT COUNT(*) FROM swap_records w
                    WHERE w.entitlement_id = e.entitlement_id
                      AND w.swapped_back_at IS NULL) AS open_swaps
             FROM entitlements e
             LEFT JOIN seats s
                    ON s.entitlement_id = e.entitlement_id AND s.state = 'active'
             LEFT JOIN state_cards c ON c.account_id = s.account_id
             LEFT JOIN accounts a ON a.account_id = s.account_id
             LEFT JOIN egress g ON g.egress_id = a.egress_id
            WHERE e.user_id = ?
              AND e.state IN ('active', 'expired')
              -- 每档每车型只留最新的一张：留着历史订单可以逐笔解释，但页面上
              -- 摆一排几年前的过期卡没有意义。保留期过了的那张仍然显示，
              -- 因为「要重新买」本身是要告诉用户的一件事（PRD 03）。
              AND e.entitlement_id = (
                    SELECT e2.entitlement_id FROM entitlements e2
                     WHERE e2.user_id = e.user_id AND e2.tier = e.tier
                       AND e2.vehicle = e.vehicle AND e2.state IN ('active', 'expired')
                     ORDER BY e2.ends_at DESC, e2.created_at DESC LIMIT 1)
            ORDER BY e.ends_at""",
        (user_id,),
    ).fetchall():
        ends_at = int(row["ends_at"])
        # 「还能不能用」看的是到期时间，不是 state：状态由后台任务扫过期时才改，
        # 中间那一段时间里 state 还是 active，照着它渲染会得到一张写着「已到期」
        # 却仍然配着「进入聊天」按钮的卡。
        live = str(row["state"]) == "active" and ends_at > now
        health = str(row["health"] or "") if live else ""
        health_reason = str(row["health_reason"] or "") if live else ""
        # 「为什么不能用」只有一处措辞——由 ops.health 判定是谁的问题，页面照抄。
        # 所有页面各自猜一遍，用户在不同地方会看到不同的说法（PRD Q70）。
        from chatshare.ops import health as ops_health
        health_notice = ops_health.notice(ops_health.who_to_blame(
            lifecycle=str(row["lifecycle"] or ""), reason=health_reason,
            health=health, egress_state=str(row["egress_state"] or ""),
            outage=outage))
        cards.append(Card(
            entitlement_id=str(row["entitlement_id"]),
            tier=str(row["tier"]),
            vehicle=int(row["vehicle"]),
            ends_at=ends_at,
            retained_until=int(row["retained_until"]),
            live=live,
            paid=row["source_order_id"] is not None,
            health=health,
            health_reason=health_reason,
            health_notice=(
                health_notice if live and health != "normal" else ""),
            swapped=int(row["open_swaps"]) > 0,
            reminder=_reminder_for(ends_at, now) if live else None,
        ))

    # 可立即使用的在前；都是可用时付费先于福利；最后按到期时间从近到远（PRD 03）。
    cards.sort(key=lambda c: (0 if c.live else 1, 0 if c.paid else 1, c.ends_at))

    balance = credits.balance_on(conn, user_id, now)
    # 「余额下一次变化是什么时候」不用猜 `credits` 内部怎么算：逐个问
    # 「到那一刻还剩多少」，变少的那一刻就是答案。发放笔数是个位数，代价可以忽略。
    expiries = [int(r[0]) for r in conn.execute(
        "SELECT DISTINCT expires_at FROM credit_entries"
        " WHERE user_id=? AND amount>0 AND expires_at>? ORDER BY expires_at",
        (user_id, now)).fetchall()]
    next_drop = next((at for at in expiries
                      if credits.balance_on(conn, user_id, at) < balance), 0)

    verified = conn.execute(
        """SELECT 1 FROM email_tokens
            WHERE user_id=? AND kind='verify' AND used_at IS NOT NULL
           UNION ALL
           SELECT 1 FROM credit_entries
            WHERE user_id=? AND source='migrate' AND amount>0
           LIMIT 1""",
        (user_id, user_id)).fetchone() is not None

    joined_at = int(conn.execute("SELECT created_at FROM users WHERE user_id=?",
                                 (user_id,)).fetchone()["created_at"])
    joined_days = max(0, (now - joined_at) // clock.DAY)

    return Overview(
        cards=tuple(cards),
        credits=balance,
        credits_until=next_drop,
        verified=verified,
        # 第 3 项要的是「拿到成功回复」，所以看的是扣次记录，不是访问记录。
        first_message=conn.execute(
            "SELECT 1 FROM credit_uses WHERE user_id=? LIMIT 1", (user_id,)).fetchone()
        is not None,
        on_trial=conn.execute(
            "SELECT 1 FROM trial_mounts WHERE user_id=? AND state='active' LIMIT 1",
            (user_id,)).fetchone() is not None,
        pending_orders=int(conn.execute(
            "SELECT COUNT(*) FROM orders WHERE user_id=? AND status='pending'",
            (user_id,)).fetchone()[0]),
        joined_days=joined_days,
        milestone_note=MILESTONES.get(joined_days, ""),
        announcement=conn.execute(
            "SELECT * FROM announcements WHERE retracted_at IS NULL"
            " ORDER BY published_at DESC, id DESC LIMIT 1").fetchone(),
    )


@router.get("/dashboard")
async def dashboard(request: Request, db: DbDep, user: UserDep,
                    registered: str = "", verified: str = "", mail: str = "",
                    promo: str = ""):
    now = clock.now()
    # 「官方是不是整体故障」只有一处判定（`pool.health.fleet_outage`），
    # 在这里先算好传进去——它要在异步层调用，而整页读库是同步的一段。
    from chatshare.pool import health as pool_health
    outage = await pool_health.fleet_outage(db, now) is not None
    overview = await db.run_read(
        lambda conn: _overview_on(conn, user.user_id, now, outage=outage))

    # 福利红点要读签到进度，那是另一次读。只在用户真正落地的两个页面算它，
    # 不为一个装饰性圆点给每一页都加一次读库。
    checkin = await benefits.checkin_state(db, user.user_id, now=now)
    dot = not checkin.already and checkin.count < benefits.CHECKIN_LIMIT

    steps = (
        ("注册账号", True, ""),
        ("验证邮箱", overview.verified, "验证后 10 次 Plus 体验自动到账。"),
        ("用 Plus 发出第一条消息", overview.first_message,
         "对话互相看不见——同车的人也打不开你的历史。"),
    )
    onboard = request.cookies.get(ONBOARD_COOKIE, "")
    done = all(done for _, done, _ in steps)

    return render(
        request, "dashboard.html",
        user=user, overview=overview, steps=steps,
        steps_left=sum(1 for _, d, _ in steps if not d),
        onboard=onboard, all_done=done,
        benefit_dot=dot,
        flash=_flash(registered=registered, verified=verified, mail=mail, promo=promo),
    )


def _flash(**flags: str) -> tuple[tuple[str, str], ...]:
    """一次性提示。用查询参数传，不写进会话——刷新一次就该消失。"""
    out: list[tuple[str, str]] = []
    if flags.get("registered"):
        out.append(("good", "注册好了。验证邮件已经发出——去邮箱点一下链接，"
                            "10 次 Plus 体验就到账了。"))
    if flags.get("verified"):
        out.append(("good", "邮箱验证好了，10 次 Plus 体验已经到账。可以直接开始。"))
    if flags.get("mail") == "sent":
        out.append(("good", "验证邮件重新发出去了，请查收。"))
    if flags.get("mail") == "failed":
        out.append(("warn", "验证邮件没能发出去（邮件服务没配好）。账号可以正常用，"
                            "验证链接可以稍后重发。"))
    if flags.get("promo") == "bad":
        out.append(("warn", "活动码无效或者已经用过。可以到福利中心重新填写。"))
    return tuple(out)


@router.post("/dashboard/checklist")
async def hide_checklist(user: UserDep):
    """「不再显示」开始使用清单（PRD Q25 的「允许跳过」）。

    `off` 一直记到用户自己清掉 cookie；清单只有在没全部完成时才有意义，
    所以这个开关不需要「重新显示」。
    """
    response = RedirectResponse("/dashboard", status_code=303)
    response.set_cookie(ONBOARD_COOKIE, "off", max_age=180 * clock.DAY,
                        httponly=True, samesite="lax", path="/")
    return response


@router.post("/dashboard/checklist/done")
async def acknowledge_checklist(user: UserDep):
    """收下「全部完成」的那次正反馈。关掉之后不再重复庆祝。"""
    response = RedirectResponse("/dashboard", status_code=303)
    response.set_cookie(ONBOARD_COOKIE, "done", max_age=180 * clock.DAY,
                        httponly=True, samesite="lax", path="/")
    return response
