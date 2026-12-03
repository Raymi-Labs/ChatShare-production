"""SMTP 发信（stdlib ``smtplib``，不引入新依赖）。

- 未配置 SMTP（缺 host/user/password）时**降级**：只记日志、返回 False，不抛异常，
  这样注册链路在没接邮件服务时依然能跑通（配合跳过邮箱验证）。
- ``smtplib`` 是阻塞的，对外统一暴露 ``async`` 接口，内部丢线程池执行，
  避免卡住 FastAPI 事件循环。

配置项见 ``utils.configs``：SMTP_HOST/PORT/USER/PASSWORD/FROM/FROM_NAME/SSL。

邮件里的验证 / 重置链接是**绝对 URL**，基址由 :func:`link_base_url` 决定：显式
``SITE_BASE_URL`` 优先，没配则从当前请求的 Host 推导。这两条链接是账号进不去的
用户唯一的路，所以基址不允许是一个「看着像配置值、其实和实例对不上」的常量。
"""
from __future__ import annotations

import asyncio
import re
import smtplib
import ssl
from email.mime.text import MIMEText
from email.utils import formataddr
from string import Template

import utils.configs as configs
from utils.client_ip import is_trusted_proxy, peer_ip
from utils.Logger import logger

# Swiss 黑白风邮件模板（内联样式，邮件客户端兼容）
_TPL = Template("""<!DOCTYPE html>
<html><body style="margin:0;padding:32px;background:#f4f4f4;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Helvetica,Arial,sans-serif;color:#0a0a0a;">
  <div style="max-width:480px;margin:0 auto;background:#ffffff;border:1px solid #0a0a0a;padding:36px 32px;">
    <div style="font-weight:700;font-size:18px;letter-spacing:-0.02em;margin-bottom:26px;">Chat-Share</div>
    <h1 style="font-size:22px;font-weight:700;letter-spacing:-0.02em;margin:0 0 12px;">$title</h1>
    <p style="font-size:14px;line-height:1.7;color:#666;margin:0 0 28px;">$body</p>
    <a href="$cta_url" style="display:inline-block;background:#000000;color:#ffffff;text-decoration:none;padding:12px 26px;font-size:14px;font-weight:500;">$cta_text</a>
    <p style="font-size:12px;line-height:1.7;color:#999;margin:28px 0 0;">如果按钮无法点击，复制此链接到浏览器打开：<br><span style="color:#666;">$cta_url</span></p>
    <p style="font-size:12px;color:#999;margin:14px 0 0;">若非本人操作，忽略本邮件即可，你的账号不会受影响。</p>
  </div>
</body></html>""")


def _send_sync(to: str, subject: str, html: str) -> bool:
    if not configs.smtp_configured():
        logger.warning(f"[mailer] SMTP 未配置，跳过发信 -> {to} | {subject}")
        return False
    msg = MIMEText(html, "html", "utf-8")
    msg["Subject"] = subject
    msg["From"] = formataddr((configs.smtp_from_name, configs.sender_address()))
    msg["To"] = to
    try:
        ctx = ssl.create_default_context()
        if configs.smtp_ssl:
            with smtplib.SMTP_SSL(configs.smtp_host, configs.smtp_port, context=ctx, timeout=15) as s:
                s.login(configs.smtp_user, configs.smtp_password)
                s.sendmail(configs.sender_address(), [to], msg.as_string())
        else:
            with smtplib.SMTP(configs.smtp_host, configs.smtp_port, timeout=15) as s:
                if configs.smtp_starttls:
                    s.starttls(context=ctx)
                if configs.smtp_user:
                    s.login(configs.smtp_user, configs.smtp_password)
                s.sendmail(configs.sender_address(), [to], msg.as_string())
        logger.info(f"[mailer] sent -> {to} | {subject}")
        return True
    except Exception as e:
        logger.error(f"[mailer] send failed -> {to}: {e}")
        return False


async def send_email(to: str, subject: str, html: str) -> bool:
    """异步发信（内部走线程池，不阻塞事件循环）。"""
    return await asyncio.to_thread(_send_sync, to, subject, html)


def _wrap(title: str, body: str, cta_text: str, cta_url: str) -> str:
    return _TPL.substitute(title=title, body=body, cta_text=cta_text, cta_url=cta_url)


# --------------------------------------------------------------- 邮件链接的基址

# 既没有显式配置、也拿不到请求时的兜底。走到这里说明调用方没有传 ``request``
# （正常路由都有），发出去的信会指向本机 —— 只在本地开发有意义，所以每次都会打一条
# warning 让它可见，而不是像以前那样静默当成配置值用。
_FALLBACK_BASE_URL = 'http://127.0.0.1:5005'

# Host 的合法形状：域名 / IPv4（可带端口），或 IPv6 字面量（方括号，可带端口）。
# 空白、斜杠、``@``、``?``、``#``、逗号一律拒绝 —— 它们要么是请求头注入的载荷，
# 要么会把拼出来的链接指到另一个地址。畸形 Host 一律当成「没有 Host」。
_HOST_RE = re.compile(
    r"\A(?:[A-Za-z0-9_](?:[A-Za-z0-9_\-]{0,61}[A-Za-z0-9_])?\.)*"
    r"[A-Za-z0-9_](?:[A-Za-z0-9_\-]{0,61}[A-Za-z0-9_])?(?::\d{1,5})?\Z"
    r"|\A\[[0-9A-Fa-f:.]{2,45}\](?::\d{1,5})?\Z"
)


def _is_safe_host(host: str) -> bool:
    return bool(host) and bool(_HOST_RE.match(host))


def request_origin(request) -> str:
    """从请求推导站点源（``scheme://host``，不含结尾斜杠）；推不出来返回空串。

    **只认 Host，不认 X-Forwarded-Host。** ``utils.client_ip`` 那套「可信反代」判定
    能成立，是因为反代对 XFF 是**追加**（``$proxy_add_x_forwarded_for``），从右往左剥
    总能剥到一个不可伪造的段；X-Forwarded-Host 没有这个性质：本仓的 nginx 配置只设
    Host / X-Real-IP / XFF / X-Forwarded-Proto，客户端自带的 X-Forwarded-Host 会
    **原样穿过**反代抵达应用。认它等于让一行请求头决定重置邮件里的链接指向谁，而那个
    链接里带着一次性 token —— 正是「不要把伪造头的问题引进来」要避免的那件事。
    Host 则被反代用 ``proxy_set_header Host $host`` 覆写过（见 ``deploy/``），客户端
    伪造不了；直连场景下它也只是请求者自己的地址，不会替别人指路。

    ``X-Forwarded-Proto`` 只在 TCP 对端是 ``USER_TRUSTED_PROXIES`` 里声明过的反代时
    才采信 —— 判定与 ``utils.client_ip`` 同源，不另立一套。其余情况用请求自己的
    scheme（直连时它就是对的）。
    """
    host = (request.headers.get('host') or '').strip()
    if not _is_safe_host(host):
        return ''
    scheme = request.url.scheme
    if is_trusted_proxy(peer_ip(request)):
        forwarded = (request.headers.get('x-forwarded-proto') or '').split(',')[0].strip().lower()
        if forwarded in ('http', 'https'):
            scheme = forwarded
    if scheme not in ('http', 'https'):
        scheme = 'http'
    return f"{scheme}://{host}"


def link_base_url(request=None) -> str:
    """邮件里绝对链接的基址（不含结尾斜杠）。

    显式 ``SITE_BASE_URL`` 优先，没配才从请求的 Host 推导。顺序不能反：部署方
    显式写了就说明他知道链接该指向哪儿（多域名、反代不透传 Host），此时的请求 Host
    反而不作数。
    """
    if configs.site_base_url:
        return configs.site_base_url
    origin = request_origin(request) if request is not None else ''
    if origin:
        return origin
    logger.warning(
        "[mailer] 站点地址无法确定（SITE_BASE_URL 未设置且没有可用的请求 Host），"
        f"邮件里的链接会退回内置默认 {_FALLBACK_BASE_URL}"
    )
    return _FALLBACK_BASE_URL


async def send_verify_email(to: str, token: str, request=None) -> bool:
    url = f"{link_base_url(request)}/verify-email?token={token}"
    html = _wrap("验证你的邮箱", "点击下面的按钮完成邮箱验证，之后即可正常使用账号。", "验证邮箱", url)
    return await send_email(to, "验证你的 Chat-Share 邮箱", html)


async def send_reset_email(to: str, token: str, request=None) -> bool:
    url = f"{link_base_url(request)}/reset-password?token={token}"
    html = _wrap("重置密码", "点击下面的按钮设置新密码。链接有效期 30 分钟，过期请重新申请。", "重置密码", url)
    return await send_email(to, "重置你的 Chat-Share 密码", html)
