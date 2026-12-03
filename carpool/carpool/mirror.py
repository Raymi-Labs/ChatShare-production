"""告诉镜像：这个席位换人了。

## 为什么必须有这一步

镜像有一张归属表，记着「哪条对话属于哪个席位」。席位放出来卖给下一个人时，
**上一个人的对话还挂在那个席位号上**——新乘客打开聊天，看到的是陌生人的历史。

真机上实测到的：三个人走完验收、权益清掉、席位重新可卖，而镜像的 `seats.json` 里
`seat-2` 和 `seat-3` 仍然各自owns 一条对话。

## 失败不回滚放座

通知发不出去时**只记日志，不让放座失败**。理由是两害相权：

  * 通知失败但座放了 → 下一个买家可能看到一条旧对话。坏，但可以补（重放通知）。
  * 放座因为通知失败而回滚 → **一个已经过期的人继续占着位子**，而且这个状态
    会一直卡着，直到有人发现镜像不可达。

第二种更坏，因为它没有自愈路径。所以这里是 fire-and-forget + 一条 WARNING。
"""
from __future__ import annotations

import asyncio
import logging
from urllib.parse import urlsplit

import httpx

from .config import settings

log = logging.getLogger("carpool")

TIMEOUT = 3.0

# 读正文那一跳：跨太平洋 + 上游要拼一条对话。
READ_TIMEOUT = 25.0

# 镜像那边的路径。它在镜像自己的命名空间下，上游从没听说过它。
PATH = "/__chatshare/seat-released"

# 读一条旧对话的正文。**在镜像那边做**不是因为它在聊天域，而是因为读它要
# bearer，而 bearer 只有镜像能安全地刷新（见镜像的 `reader.py`）。
TRANSCRIPT_PATH = "/__chatshare/transcript"

# 体检：让镜像用**那个号自己的** cookie 罐、出口和 UA 问三个问题。
# 业务站的容器里做不了这件事：Python 的 urllib 不支持 SOCKS，而一个号就是
# 一个出口；另写一个客户端量的会是另一个东西（见镜像 `Gate.probe` 的文档）。
PROBE_PATH = "/internal/probe"

# 探活的超时。页面那一发要跨太平洋 + 过一条代理，冷启动时还可能先换一次令牌；
# 3 秒是把「慢」判成「死」。
PROBE_TIMEOUT = 40.0


def _headers(host: str) -> dict:
    """内部调用镜像时的鉴权头。

    **过渡期同时发两个头名。** 值都一样（`settings.entry_key`），名字不一样：
    新一代统一镜像只认 `x-mirror-internal-key`，还在跑的旧镜像只认
    `x-carpool-key`。实测同一台公益镜像：带 `x-carpool-key` 回 403，
    带 `x-mirror-internal-key` 回 200；公益镜像 24 小时内 `probe refused`
    24 次、公益站日志 `镜像拒绝了探活` 16 次，就是这么来的。

    只发一个名字意味着「升级镜像」和「升级公益站」必须同时发生——两边
    无论哪边先落后，内部调用就断。两个都发，两代镜像都能用。

    `control_alloc._headers` 早就是这个写法，这里与它保持一致。
    等所有镜像都升级、确认没有旧实例在跑之后再删旧头。
    """
    return {
        "x-mirror-internal-key": settings.entry_key,
        "x-carpool-key": settings.entry_key,
        # Host 仍必须是公开域名：镜像用 Host 区分聊天页与深研究沙箱，
        # 对不上会被当成沙箱请求转发给上游。详见 `released` 的 docstring。
        "host": host,
    }


async def released(seat: str, account_id: str = "", binding_id: str = "") -> bool:
    """席位放出来了，让镜像忘掉上一个人的内容。返回通知成功与否。

    **必须带账号。** 席位号是按号作用域的，`seat-1` 在每个号上都存在。
    只说「seat-1 换人了」，镜像要么清错号（把另一个号上那位无辜的乘客
    的内容清掉，他的侧栏当场变空），要么哪个都不清（新买家看到陌生人的
    对话——真机上实测到过）。两个后果都很坏，所以账号不是可选项。

    **必须带对 Host 头。** 镜像用 Host 区分「聊天页」和「深研究沙箱」
    （`route_of`）——对不上就当成沙箱请求转发给上游，于是这个调用会
    跑到 Azure 上去，收到一个 405 的 XML。实测踩过：按 IP 调用时
    请求根本没进到镜像自己的处理函数里，而日志看起来像是路由不存在。
    """
    if not settings.mirror_ready or not seat:
        return False
    if not binding_id:
        from .app import db
        return await flush_releases(db)
    # 走内部地址（如果配了），但 Host 永远报公开域名——见 docstring。
    where = settings.mirror_internal or settings.mirror_origin
    host = urlsplit(settings.mirror_origin).netloc
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT) as client:
            answer = await client.post(
                f"{where}{PATH}",
                json={"account_id": account_id, "seat": seat, "binding_id": binding_id},
                headers=_headers(host),
            )
    except httpx.HTTPError as error:
        log.warning("通知镜像放座失败 seat=%s: %s", seat, type(error).__name__)
        return False
    if answer.status_code != 200:
        log.warning("镜像拒绝了放座通知 seat=%s: %s", seat, answer.status_code)
        return False
    log.info("镜像已清空 %s/%s 的归属：%s 条", account_id or "-", seat,
             answer.json().get("evicted", "?"))
    return True


async def flush_releases(db) -> bool:
    rows = await db.read(lambda c: [dict(r) for r in c.execute(
        "SELECT * FROM mirror_outbox ORDER BY created_at LIMIT 100")])
    ok = True
    for row in rows:
        if await released(row["seat"], row["account_id"], row["binding_id"]):
            await db.run(lambda c, bid=row["binding_id"]: c.execute(
                "DELETE FROM mirror_outbox WHERE binding_id=?", (bid,)))
        else:
            ok = False
    return ok


def notify(seat: str, account_id: str = "") -> None:
    """在事件循环里发出通知，不等它。

    **不阻塞调用方**：放座发生在一个写事务刚结束的时候，而那条路径上
    每多等一次网络往返，所有写操作就多排一次队。
    """
    if not seat:
        return
    try:
        asyncio.get_running_loop().create_task(released(seat, account_id))
    except RuntimeError:
        # 没有事件循环（同步脚本、测试）。跳过而不是报错——
        # 通知是尽力而为的，见模块文档。
        log.info("没有事件循环，跳过放座通知 seat=%s", seat)


async def transcript(seat: str, account_id: str, conv_id: str) -> dict | None:
    """取一条旧对话的正文。取不到返回 None（调用方渲染成一句人话）。

    **带账号**，理由和 `released` 一模一样：席位号按号作用域，而会话归属也是。
    镜像那一侧会拿这两个值去查台账，确认这条对话确实是这个席位在那个号上
    认领过的——查不到就 403。

    超时给得比放座长：读正文要跨太平洋、还要等上游把那一条拼出来，
    而放座是本机一跳。两者共用一个 3 秒会把「上游有点慢」变成「读不出来」。
    """
    if not settings.mirror_ready or not seat or not conv_id:
        return None
    where = settings.mirror_internal or settings.mirror_origin
    host = urlsplit(settings.mirror_origin).netloc
    try:
        async with httpx.AsyncClient(timeout=READ_TIMEOUT) as client:
            answer = await client.post(
                f"{where}{TRANSCRIPT_PATH}",
                json={"seat": seat, "account_id": account_id, "conv_id": conv_id},
                headers=_headers(host),
            )
    except httpx.HTTPError as error:
        log.warning("取对话正文失败 conv=%s: %s", conv_id[:8], type(error).__name__)
        return None
    if answer.status_code != 200:
        # 403 是「不属于这个席位」，502 是「上游没给」。两者都不该变成一句
        # 内部错误的英文——调用方看到的是一句话。
        log.warning("镜像拒绝取正文 conv=%s: %s", conv_id[:8], answer.status_code)
        return None
    try:
        return answer.json()
    except ValueError:
        log.warning("取正文的回复不是 JSON conv=%s", conv_id[:8])
        return None


async def probe(account_id: str, where: str = "") -> dict | None:
    """让镜像探一次这个号。返回镜像给的原始事实；问不到返回 None。

    **None 不是「号坏了」**：它可能是镜像重启、密钥不对、或者这条网络路径断了。
    调用方要把两者分开（`health.record_probe_failed`），否则一次镜像重启会把
    整个号池标成死的，而运营看到的第一屏就是一片红。

    `where` 覆盖内部地址：公益站的入口对所有 `/internal/` 回 404，
    探活必须走同一个 compose 网络里的镜像服务（见 `public_health`）。
    """
    if not settings.mirror_ready or not account_id:
        return None
    where = where or settings.mirror_internal or settings.mirror_origin
    host = urlsplit(settings.mirror_origin).netloc
    try:
        async with httpx.AsyncClient(timeout=PROBE_TIMEOUT) as client:
            answer = await client.post(
                f"{where}{PROBE_PATH}",
                json={"account_id": account_id},
                headers=_headers(host),
            )
    except httpx.HTTPError as error:
        log.warning("探活请求没发出去 %s: %s", account_id[:8],
                    type(error).__name__)
        return None
    if answer.status_code != 200:
        log.warning("镜像拒绝了探活 %s: %s", account_id[:8], answer.status_code)
        return None
    try:
        return answer.json()
    except ValueError:
        log.warning("探活的回复不是 JSON %s", account_id[:8])
        return None
