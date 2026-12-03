"""落地页、概览、订单、用量、公告、公开页。

## Dashboard 的首屏不发任何上游请求

PRD 03 的硬要求，也是 LCP 的唯一做法。这一页需要的东西全在本地库里：
用户、权益、席位、待支付订单——四个查询，一个事务，服务端直接渲染进 HTML。
不调 ChatGPT，不调支付渠道，不等任何前端请求。

所以这里**没有骨架屏**。骨架屏解决的是「数据要等 800ms」，而这一页是
在同一个 SQLite 事务里拿齐的；闪一下反而让人跟不上。

## 卡片的形态由状态决定，不是在模板里显示/隐藏按钮

`_card` 把「这张权益现在是什么状态」算成三个布尔值，模板只读它们。
不在模板里写 `ent.state == 'active' and ent.ends_at > now`——
那种判断散落在模板里之后，「到期」这个概念就有了两个定义。

## 公开页（status / robots / sitemap）不查登录

它们对匿名和登录是同一个答案，所以走 `viewer`（有就给、没有就 None）
而不是 `must`。sitemap 里的 URL 从 `settings.public_origin` 拼，
不写死域名——写死的话换域名要改代码，而 sitemap 里挂着旧域名会
把搜索引擎引到 404 上。
"""
from __future__ import annotations

from dataclasses import dataclass

from fastapi import APIRouter, Request
from fastapi.responses import PlainTextResponse, RedirectResponse, Response

from . import (
    allocate,
    announcements,
    clock,
    conversations,
    free,
    heartbeat,
    mirror,
    offers,
    orders,
    seats,
    users,
    web,
)
from . import entitlements as ents
from .render import render

router = APIRouter()

# 计数的功能名 → 用户看得懂的名字。认不出的直接显示原始键：
# 上游加一个新功能时，页面上出现一个英文键是**信息**，
# 而把它藏起来会让人以为我们用不到那个功能。
FEATURE_LABELS = {
    "deep_research": "深度研究",
    "file_upload": "上传文件",
    "image_gen": "生成图片",
}


@dataclass(frozen=True)
class Card:
    """一张权益卡要显示的全部内容。模板只读这些字段。"""
    ent: ents.Entitlement
    label: str
    seat: str | None
    usable: bool
    in_retention: bool
    # 能不能走「补差价升独享」。**判断放在这里，不放模板里**：模板里写
    # `ent.tier != 'free' and ent.seats > 1` 的话，同一句话会有两个地方在说，
    # 而这两处将来一定会有一处忘记改。
    upgradable: bool


def _card(conn, ent: ents.Entitlement, at: int) -> Card:
    """一张卡。

    免费席位单独给一个名字：它是一张票（走的是同一条重算路径），
    但它不是「Free 档位的 5 人车」——对用户来说那是「免费领的位子」。
    """
    if ent.tier == "free":
        label = "免费席位"
    else:
        label = f"{ent.tier.capitalize()} · {offers.vehicle_label(ent.seats)}"
    return Card(
        ent=ent,
        label=label,
        seat=seats.seat_of(conn, ent.entitlement_id),
        usable=ent.usable(at),
        in_retention=ent.in_retention(at),
        # 免费票不参与升级：它的价是 0，差价公式会算出一笔荒唐的钱
        # （「剩余」是十年），而想升独享的人本来就该直接买一张。
        upgradable=(ent.tier != "free"
                    and ent.seats > offers.EXCLUSIVE_SEATS),
    )


@router.get("/")
async def home(request: Request):
    from .app import db, viewer
    if await viewer(request) is not None:
        # 登录了就不该再看广告页——他要的是「从哪进」。
        return web.to("/dashboard")

    def work(conn):
        offer = offers.get_on(conn, offers.offer_id_of("plus", 3, offers.DEFAULT_DAYS))
        return offer, allocate.seats_left_on(conn, offer.tier, offer.seats)

    offer, free = await db.read(work)
    return render(request, "home.html", user=None, here="home",
                  offer=offer, free=free)


@router.get("/help")
async def help_page(request: Request):
    """帮助页。文案照搬现有站点，只留我们真的提供的东西——见模板里的注释。

    它对登录和未登录都开着：用户**买之前**就该看得到「哪些功能关闭了」，
    而把他挡在登录后面，等于让他在看不见的地方做决定。

    **二维码按群号找文件**：`static/qq-<群号>.png`。这样换群时换的是文件名，
    而不是一个内容变了、URL 没变的图片——后者会被浏览器和 CDN 稳稳地缓存住，
    用户扫到的是旧群的码，而页面上没有任何东西显示它是旧的。文件不在就只显示
    群号（这比显示一张 404 的破图好）。
    """
    from .app import viewer
    from .config import settings
    from .render import support_qr_url
    return render(request, "help.html", user=await viewer(request), here="help",
                  support_qq=settings.support_qq, support_join=settings.support_qq_join,
                  support_qr=support_qr_url(settings.support_qq))


@router.get("/c/{conv_id}")
async def old_conversation_link(request: Request, conv_id: str):
    """旧链接 `/c/<会话号>`：**把这一跳接上**，别让它 404。

    判据 G 那句是「`plus.` / `pro.` / `free.chatshare.tv` 带路径 301 到
    `chat.chatshare.tv`，**旧书签和 `/c/<id>` 链接都能到**」。那三个域名的
    带路径 301 在 nginx 里（`deploy/cutover/old-domains-301.conf`），
    但**主域上一直没有这一条**——上线后的错误面里有两个真人点开自己的旧链接
    （`chatshare.tv/c/<会话号>`），两次都是 404，而他们只会觉得
    「我收藏的东西坏了」。

    302 而不是 301：这一跳落在**会话页**上，而聊天域是我们可能换的东西；
    301 会被浏览器永久缓存，换域之后旧缓存指向的名字就纠不回来了。
    （`plus./pro.` 那三个用 301 是判据明确要求的域名迁移，目标稳定；这一条不是。）

    不查登录：镜像那一侧会自己判断（没有席位就送回业务站）。在这里加一道
    登录检查只会多一次往返，还会把 `?t=` 这种深链接上的参数弄丢。
    """
    from .app import settings
    query = f"?{request.url.query}" if request.url.query else ""
    return RedirectResponse(f"{settings.mirror_origin}/c/{conv_id}{query}",
                            status_code=302)


@router.get("/about")
async def about_page(request: Request):
    """关于。公开页，和帮助页一样对匿名也开着——买之前就该看得到。

    **只写已经做过的事**：产品是什么、关了哪些功能、跟官方的官方是什么关系。
    没有愿景，没有「致力于」，也没有还没实现的承诺。
    """
    from .app import viewer
    return render(request, "about.html", user=await viewer(request), here="about")


@router.get("/privacy")
async def privacy_page(request: Request):
    """隐私。**是「我们实际存了什么」的清单，不是一份法律文本。**

    每一行都对着库里真实的一张表或一条已定决定，可以逐条核对。写成清单比写成
    承诺有用：承诺会过期，清单可以核对。
    """
    from .app import viewer
    return render(request, "privacy.html", user=await viewer(request), here="privacy")


@router.get("/terms")
async def terms_page(request: Request):
    """条款。写的是**已经公开过的口径**（不提供无理由退款、保留期 1/3/6 天、
    关闭的功能、与 OpenAI 无隶属），一处不写宽——退款的例外只有三种，这是已定的。
    """
    from .app import viewer
    return render(request, "terms.html", user=await viewer(request), here="terms")


@router.get("/dashboard")
async def dashboard(request: Request):
    from .app import db, must
    who = await must(request)
    at = clock.now()

    def work(conn):
        return (users.get_on(conn, who.user_id),
                [_card(conn, ent, at) for ent in ents.of_user_on(conn, who.user_id)],
                orders.pending_of_on(conn, who.user_id, at),
                announcements.banner_for_on(conn, who.user_id),
                free.left_on(conn))

    user, cards, pending, banner, free_left = await db.read(work)
    return render(request, "dashboard.html", user=user, here="dashboard",
                  cards=cards, pending=pending, banner=banner,
                  free_left=free_left,
                  joined_days=(at - user.created_at) // clock.DAY)


@router.get("/orders")
async def order_list(request: Request):
    from .app import db, must
    who = await must(request)

    def work(conn):
        return users.get_on(conn, who.user_id), orders.of_user_on(conn, who.user_id)

    user, rows = await db.read(work)
    return render(request, "orders.html", user=user, here="orders", orders=rows)


@router.get("/orders/{order_id}")
async def order_detail(request: Request, order_id: str):
    """一笔订单的全部：商品、钱、时间、它开出来的那张权益、以及现在能做什么。

    **不是自己的单就当它不存在**（回订单列表，不报错）。说「这是别人的订单」
    等于确认这个订单号真实存在，而订单号是能被枚举猜测的字符串。
    """
    from .app import db, must
    who = await must(request)
    clock.now()

    def work(conn):
        order = orders.get_on(conn, order_id)
        if order.user_id != who.user_id:
            return None
        ent = None
        if order.entitlement_id:
            ent = ents.get_on(conn, order.entitlement_id)
        return (users.get_on(conn, who.user_id), order, ent,
                seats.seat_of(conn, order.entitlement_id) if ent else None)

    found = await db.read(work)
    if found is None:
        return web.to("/orders")
    user, order, ent, seat = found
    return render(request, "order.html", user=user, here="orders", order=order,
                  ent=ent, seat=seat,
                  deadline=order.created_at + orders.PENDING_SECONDS)


@router.get("/history")
async def history_page(request: Request):
    """我的历史对话。**换过号的人在这里找得到旧对话。**

    为什么要有这一页：换号之后，那些旧对话留在**原来那个号**上，而聊天页的侧栏
    是从**现在这个号**拉的——所以它们不会出现在聊天界面里。帮助页承诺过
    「旧对话只读，会说明原因，还能复制」，这一页就是那个承诺的入口。

    分两栏，判据是**它现在在哪辆车上**，而不是 mode 那一列：一个人可能同时
    持有两张票（换号之后旧的还在保留期里），两张票各在一个号上，两辆车上的
    对话对他就都不是「旧的」。所以这里按 (号, 席位) 和他现在的绑定比。
    """
    from .app import db, must
    who = await must(request)

    def work(conn):
        rows = [dict(r) for r in conversations.for_user_on(conn, who.user_id)]
        mine = {(str(b["account_id"]), str(b["seat"])) for b in conn.execute(
            """SELECT b.account_id AS account_id, b.seat AS seat FROM seat_bindings b
               JOIN entitlements e ON e.entitlement_id = b.entitlement_id
               WHERE e.user_id=? AND b.state IN ('active', 'retained')""",
            (who.user_id,))}
        here, past = [], []
        for row in rows:
            (here if (row["account_id"], row["seat"]) in mine else past).append(row)
        return users.get_on(conn, who.user_id), here, past

    user, here, past = await db.read(work)
    return render(request, "history.html", user=user, here="history",
                  now_rows=here, past_rows=past)


@router.get("/history/{conv_id}")
async def history_conversation(request: Request, conv_id: str):
    """一条旧对话的正文。**只读**，来源是镜像那一侧取回的正文。

    别人点这条链接是**当它不存在**（回历史页，不报错）：说「这不是你的对话」
    等于确认这个会话号真实存在，而会话号是能被枚举猜测的字符串。

    正文不经过我们：本站从不保存正文（PRD Q56）。这一页每一次都现取，取不到
    就说取不到——不缓存、不落库，因为一落库就有了「本站其实存了」这件事。
    """
    from .app import db, must
    who = await must(request)

    def work(conn):
        row = next((dict(r) for r in conversations.for_user_on(conn, who.user_id)
                    if str(r["conv_id"]) == conv_id), None)
        if row is None:
            return None
        mine = {(str(b["account_id"]), str(b["seat"])) for b in conn.execute(
            """SELECT b.account_id AS account_id, b.seat AS seat FROM seat_bindings b
               JOIN entitlements e ON e.entitlement_id = b.entitlement_id
               WHERE e.user_id=? AND b.state IN ('active', 'retained')""",
            (who.user_id,))}
        return users.get_on(conn, who.user_id), row, (row["account_id"], row["seat"]) in mine

    found = await db.read(work)
    if found is None:
        return web.to("/history")
    user, row, current = found

    taken = await mirror.transcript(row["seat"], row["account_id"], conv_id)
    return render(request, "history_conv.html", user=user, here="history",
                  row=row, current=current, taken=taken)


@router.get("/usage")
async def usage_page(request: Request):
    """用量：镜像数得到的那些次数，按席位分。

    **这一页只显示我们真的数得到的东西。** 上游还有一堆额度（消息条数、
    各模型的窗口）我们看不到——那些以聊天页面里显示的为准。所以这里不写
    「还剩多少」，只写「用掉多少」，并且把这句话写在页面上：
    一个自己造分母的用量页，用户会拿它来跟官方对账，然后发现对不上。

    按权益分组：一个人可以同时持有多张票（买了 3 人车又买了独享），
    每张票坐在不同的号上，各有各的计数。
    """
    from .app import db, must
    who = await must(request)

    def work(conn):
        mine = ents.of_user_on(conn, who.user_id)
        rows = conversations.usage_for_user_on(conn, who.user_id)
        # 分组在这里做，模板里不做字典装配。
        grouped: dict[str, list[dict]] = {}
        for row in rows:
            grouped.setdefault(str(row["entitlement_id"]), []).append({
                "label": FEATURE_LABELS.get(str(row["feature"]), str(row["feature"])),
                "used": int(row["used"]),
                "updated_at": int(row["updated_at"]),
            })
        return (users.get_on(conn, who.user_id), mine, grouped)

    user, mine, grouped = await db.read(work)
    return render(request, "usage.html", user=user, here="usage",
                  entitlements=mine, usage=grouped)


@router.get("/announcements")
async def announcement_board(request: Request):
    """公告板。空着也是一页正常的页面——**不留空白页，也不编一条假的**。"""
    from .app import db, must
    who = await must(request)

    def work(conn):
        rows = announcements.published_on(conn)
        return (users.get_on(conn, who.user_id), rows,
                announcements.read_ids_on(conn, who.user_id))

    user, rows, read = await db.read(work)
    return render(request, "announcements.html", user=user, here="announcements",
                  items=rows, read=read)


@router.post("/announcements/read")
async def announcements_read(request: Request):
    """全部标为已读。**用 POST**：它改的是库里的状态，而 GET 会被预取。"""
    from .app import db, must
    who = await must(request)
    at = clock.now()

    def work(conn):
        for row in announcements.published_on(conn):
            announcements.mark_read_on(conn, who.user_id,
                                       str(row["announcement_id"]), at)

    await db.run(work)
    return web.to("/announcements", "annread")


@router.post("/announcements/{announcement_id}/read")
async def announcement_read_one(request: Request, announcement_id: str):
    """关掉概览页上那一条横幅。

    **只关这一条**：横幅一次只弹一条（见 `announcements.banner_for_on`），
    而「关掉当前这条」和「以后都别再弹了」是两件事——后者会让下一条公告
    再也不出现，而用户只是想让它让开。
    """
    from .app import db, must
    who = await must(request)
    at = clock.now()
    await db.run(lambda c: announcements.mark_read_on(
        c, who.user_id, announcement_id, at))
    return web.to("/dashboard")


# ---------------------------------------------------------------- 公开页


@router.get("/robots.txt", response_class=PlainTextResponse)
async def robots(request: Request):
    """爬虫规则。

    **不写 `Disallow: /internal/`。** 这份文件是公开的，把它写进去等于告诉
    全世界「这里有一个内部接口」——而它本来就该在 nginx 那一层对外 404。
    规则只列用户私有页面：那些页面爬了没意义，而且带着会话 cookie 的 URL
    出现在搜索结果里是另一种事故。
    """
    from .config import settings
    lines = [
        "User-agent: *",
        "Allow: /",
        "Disallow: /account",
        "Disallow: /orders",
        "Disallow: /pay/",
        "Disallow: /usage",
        "",
        f"Sitemap: {settings.public_origin}/sitemap.xml",
        "",
    ]
    return PlainTextResponse("\n".join(lines))


# sitemap 里的页面：**列的都是匿名可看的**。
# 登录后的页面（概览、订单、账户）放进来只会让爬虫撞一堵登录墙。
#
# `/about`、`/privacy`、`/terms` 是后来才有的三页，**它们最该进这里**——
# 静态内容页是搜索引擎唯一有理由收的东西，而这份清单是它们上线那天写的，
# 没人回头补。漏掉的表现不是报错，是「搜不到」：一个什么都不报的失败。
SITEMAP_PATHS = ("/", "/store", "/help", "/about", "/privacy", "/terms",
                 "/login", "/register", "/status")


@router.get("/sitemap.xml")
async def sitemap(request: Request):
    from .config import settings
    base = settings.public_origin
    urls = "".join(f"  <url><loc>{base}{path}</loc></url>\n" for path in SITEMAP_PATHS)
    body = ('<?xml version="1.0" encoding="UTF-8"?>\n'
            '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
            f"{urls}</urlset>\n")
    return Response(body, media_type="application/xml")


@router.get("/status")
async def status_page(request: Request):
    """服务状态。

    ## 四行都是**我们自己能测的**事实

      * 网站：正在回答这一页，所以它一定是好的。
      * 聊天服务：镜像容器的端口连得上吗（一次本机 TCP 连接）。
      * 席位：现在还有没有位子可卖（本地库读一下，和商品页同一个来源）。
      * 库与对账任务：库答得出这一次查询（用户数、订单数是同一读的事务里取的），
        而**对账任务那一行是心跳**——扫每跑完一轮无条件写一次时间戳（见
        `heartbeat.py`）。这一行是唯一能分辨「扫在跑」和「扫卡住了」的东西：
        进程还在、最近没单可关，这两件事都不能证明它活着。

    **不去探上游。** 一个公开页面每次被刷新都打一次上游，等于给全世界的
    爬虫提供了一个「帮我们消耗额度」的按钮；而真出问题时，答案也不会
    更准——上游的可用性由镜像自己处理，这一页只回答「你点了能不能进去」。

    席位那一行的措辞和商品页一致（售罄/有位子），因为它本来就是同一个事实。
    """
    from .app import db, viewer
    ok = await _mirror_listening()
    at = clock.now()

    def work(conn):
        return (allocate.seats_left_on(conn, offers.TIERS[0][0], offers.VEHICLE_ORDER[0]),
                heartbeat.last_on(conn, heartbeat.SWEEP),
                heartbeat.last_on(conn, heartbeat.HEALTH),
                conn.execute("SELECT COUNT(*) FROM users").fetchone()[0],
                conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0])

    fresh, beat, health_beat, users_n, orders_n = await db.read(work)
    return render(request, "status.html", user=await viewer(request),
                  here="status", chat_ok=ok, seats_left=fresh,
                  beat_at=(beat or {}).get("at"), beat_note=(beat or {}).get("note", ""),
                  beat_stale=heartbeat.stale(at=(beat or {}).get("at"), now=at),
                  health_at=(health_beat or {}).get("at"),
                  health_note=(health_beat or {}).get("note", ""),
                  health_stale=heartbeat.stale(at=(health_beat or {}).get("at"),
                                               now=at),
                  users_n=users_n, orders_n=orders_n)


async def _mirror_listening() -> bool:
    """镜像的端口连得上吗。一次本机 TCP 握手，1 秒上限。

    这里**不发 HTTP 请求**：镜像只有一个 catch-all 路由，任何路径都会被
    当成聊天路径转给上游——探测它会花掉一个真实的上游请求。TCP 握手足够
    回答「进程还在不在」，而那是这一行要回答的问题。
    """
    import asyncio
    from urllib.parse import urlparse

    from .config import settings

    target = settings.mirror_internal or settings.mirror_origin
    parsed = urlparse(target)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        _, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port), timeout=1.0)
    except (TimeoutError, OSError):
        return False
    writer.close()
    return True
