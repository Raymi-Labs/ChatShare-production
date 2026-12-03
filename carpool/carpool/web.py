"""请求层的小工具：谁在登录、怎么跳转、怎么说一句话。

## 提示语用 URL 里的码，不用 session flash

`POST /login` 失败之后 303 到 `/login?m=bad`，页面查表把 `bad` 译成
「邮箱或密码不对」。没有 flash 存储，没有一次性 cookie，刷新页面提示还在。

代价是消息必须是**预先写好的**，不能带动态内容。这正好是想要的：
用户看到的每一句话都在这张表里，改文案是改一个地方；
而且 `/login?m=<script>` 这种输入根本进不到页面里——
查不到的码返回空串，反射型 XSS 那条路径不存在。

## 为什么 POST 之后一定是 303

浏览器对 303 的处理是「用 GET 去新地址」。用 302 的话有些客户端会重发 POST，
于是刷新页面就重复下一次单。POST → 303 → GET 是这件事的标准解法，
它也让「后退」不会弹出「重新提交表单吗」。
"""
from __future__ import annotations

from typing import Any

from fastapi import Request
from fastapi.responses import RedirectResponse, Response

from . import clock, ids, sessions
from .config import settings

# 用户看到的每一句提示。URL 里只出现左边的码。
SAYS = {
    "bad": "邮箱或密码不对。",
    "exists": "这个邮箱已经注册过了，直接登录就行。",
    "empty": "邮箱和密码都要填。",
    "short": "密码至少 6 位。",
    "mismatch": "两次输入的密码不一样。",
    "wrongpw": "当前密码不对。",
    "sent": "邮件已发出，请查收（也看一下垃圾邮件）。",
    "mailfail": "邮件暂时发不出去，请稍后再试。",
    "verified": "邮箱验证成功。",
    "badlink": "这个链接无效或已过期，请重新获取。",
    "pwchanged": "密码已修改，其他设备已经全部退出登录。",
    "soldout": "席位暂时卖满了，过一会儿再看看。",
    "needverify": "请先验证邮箱再购买——它是订单的归属依据。",
    "ordered": "订单已创建，请在 15 分钟内完成付款。",
    "paid": "付款成功，已经可以进入聊天了。",
    "noent": "没有可用的权益，请先购买或续费。",
    "closed": "这笔订单已经关闭了，请重新下单。",
    "loggedout": "已退出登录。",
    "kicked": "其他设备已经全部退出登录。",
    # 人机验证和频率限制。措辞都要**给出下一步**——「操作太频繁」这种话
    # 不告诉用户等多久，他会立刻再点一次，然后更烦。
    "toofast": "操作太频繁了，请过几分钟再试。",
    "captcha": "人机验证没通过，请重试一次。",
    # 注销：三句话分别对应提交、撤销、以及链接认不出来。
    "deleted": "注销申请已提交。等待期内可以点邮件里的链接撤销。",
    "undeleted": "注销已撤销，账号恢复正常，可以继续登录。",
    "gonelink": "这个撤销链接无效或已经用过，请重新登录查看账号状态。",
    "needword": "请在确认框里输入「注销」两个字。",
    "annread": "公告已全部标为已读。",
    # 从收银台回来时说的那句话。**不能说「付款成功」**：浏览器跳转是可以
    # 伪造的，真相在渠道服务器发来的那条通知上，而它可能还在路上。
    "payreturn": "回到本站了。如果刚完成付款，几秒后订单会变成已付款（刷新一下即可）。",
    # 后台的几句回执。都是「刚做完的那件事的结果」，不是状态描述。
    "ok": "已保存。",
    # 管理员登录失败。**和乘客那句不是同一句**：后台没有注册、没有找回密码，
    # 「用户名或密码不对」里没有多透露一个字。
    "adminbad": "用户名或密码不对。",
    "refunded": "已记账退款并重算到期时间。**钱请在渠道后台原路退回**——这里只记账。",
    "refundclaimed": "已标记「退款处理中」，用户在自己的订单页上会看到这一格。**钱还是要在渠道后台退**。",
    "refundunclaimed": "已撤销「退款处理中」的标记，用户的订单页恢复原样。",
    "compensated": "补时已记账（写进了台账，会随重算生效）。",
    "moved": "已换号。旧号上的对话已标为只读，镜像那边也已通知清掉那个席位。",
    "banned": "已封号，并踢掉了他的全部设备。",
    "unbanned": "已解封。",
    "granted": "已设为管理员。",
    "revoked": "已撤掉后台权限。",
    "lastadmin": "这是最后一个管理员，撤掉之后就没人进得来了——先给另一个人权限。",
    "markedpaid": "已补单：权益开通、席位绑好了。渠道流水号记成 manual-。",
    "noseat": "没有空位可以兑现这笔补单，已经记进待办。",
    "badinput": "输入不完整或格式不对，什么都没改。",
    # 免费席位与升独享。
    "freedone": "免费席位领到了。点「进入聊天」就能用——和付费席位一样，只看得到自己的对话。",
    "freehave": "你已经有免费席位了（一人一个）。",
    "freesoldout": "免费车队暂时坐满了，过一会儿再来看看。",
    "upsoldout": "现在没有空的号可以放独享，过一会儿再试。",
}

# 提示条的颜色。**默认是中性的**，只有明确列进来的才染色——
# 新加一条提示忘了配颜色时，它是一条灰色的提示，而不是一条红色的。
TONE = {
    "good": ("verified", "pwchanged", "paid", "sent", "ordered", "loggedout",
             "kicked", "undeleted", "ok", "refunded", "compensated", "moved",
             "banned", "unbanned", "granted", "revoked", "markedpaid",
             "freedone"),
    "bad": ("bad", "exists", "empty", "short", "mismatch", "wrongpw",
            "mailfail", "badlink", "closed", "toofast", "captcha", "gonelink",
            "needword", "lastadmin", "badinput", "noseat", "freesoldout",
            "upsoldout", "adminbad"),
    "warn": ("soldout", "needverify", "noent", "deleted", "payreturn", "freehave"),
}
_TONE_OF = {code: tone for tone, codes in TONE.items() for code in codes}

# cookie 的生存期按会话的 30 天写。比会话本身短会让用户莫名其妙地「被登出」
# （服务端还认，浏览器不再带）；长了只是多一个无效 cookie，无害。
COOKIE_MAX_AGE = sessions.SESSION_DAYS * clock.DAY


def says(code: str | None) -> tuple[str, str]:
    """把码译成 `(话, 颜色)`。认不出的码返回两个空串，不回显它。"""
    return SAYS.get(code or "", ""), _TONE_OF.get(code or "", "")


def to(path: str, code: str | None = None) -> RedirectResponse:
    """303 到某处，可带一个提示码。"""
    if code:
        path = f"{path}{'&' if '?' in path else '?'}m={code}"
    return RedirectResponse(path, status_code=303)


def set_session(response: Response, sid: str) -> None:
    """把会话 cookie 写上。

    `httponly` 挡住脚本读它，`samesite=lax` 挡住第三方站点发起的带 cookie 的
    POST（也就是 CSRF 的主要形态），同时保留「从邮件链接点进来是登录态」
    这个必需的行为——`strict` 会把那个也挡掉。
    """
    response.set_cookie(
        sessions.COOKIE, sid,
        max_age=COOKIE_MAX_AGE, httponly=True,
        secure=settings.secure_cookies, samesite="lax", path="/",
    )


def clear_session(response: Response) -> None:
    response.delete_cookie(sessions.COOKIE, path="/")


def client_of(request: Request) -> tuple[str, str]:
    """这次请求来自哪：`(user_agent, ip 摘要)`。

    IP 存摘要不存原值：我们要知道「是不是同一个来源」，
    不需要知道「在哪里」。库被拖走时这一列仍然是不可读的。

    反代传过来的 `x-forwarded-for` 可能是一串，第一个才是真正的客户端。
    """
    forwarded = request.headers.get("x-forwarded-for", "")
    ip = forwarded.split(",")[0].strip() or (
        request.client.host if request.client else "")
    return request.headers.get("user-agent", "")[:200], ids.digest(ip)


def field(form: Any, key: str, limit: int = 200) -> str:
    """从表单里取一个字符串，去空格并截断。

    截断是为了**不让一个 10MB 的字段进到 pbkdf2 里**——那会把一个
    worker 占住好几秒。200 字对邮箱和密码都够。
    """
    value = form.get(key)
    return value.strip()[:limit] if isinstance(value, str) else ""
