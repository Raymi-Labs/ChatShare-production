"""发信。

只发两类：验证邮箱、重置密码。**不给用户发营销邮件**（用户 2026-09-30：
「我们不能给用户发邮箱」，提示走 Dashboard 上的提示条，不发邮件）。

发信走线程——SMTP 是阻塞的，在事件循环里发信会让全站一起等（方案 6.5）。
"""
from __future__ import annotations

import asyncio
import smtplib
from email.message import EmailMessage

from chatshare import config

VERIFY_SUBJECT = "验证你的邮箱"
RESET_SUBJECT = "重置密码"


class MailError(Exception):
    """发信失败。调用方要如实告诉用户「信没发出去」，不能假装成功。"""


def _send_blocking(to: str, subject: str, body: str) -> None:
    settings = config.settings
    if not settings.smtp_host:
        raise MailError("邮件服务未配置")

    message = EmailMessage()
    message["From"] = settings.smtp_from
    message["To"] = to
    message["Subject"] = subject
    message.set_content(body)

    if settings.smtp_ssl:
        server = smtplib.SMTP_SSL(settings.smtp_host, settings.smtp_port, timeout=20)
    else:
        server = smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=20)
    try:
        if not settings.smtp_ssl:
            server.starttls()
        if settings.smtp_user:
            server.login(settings.smtp_user, settings.smtp_password)
        server.send_message(message)
    finally:
        server.quit()


async def send(to: str, subject: str, body: str) -> None:
    try:
        await asyncio.to_thread(_send_blocking, to, subject, body)
    except (OSError, smtplib.SMTPException, MailError) as exc:
        raise MailError(str(exc)) from exc


async def send_verify(to: str, link: str) -> None:
    await send(to, VERIFY_SUBJECT, _verify_body(link))


async def send_reset(to: str, link: str) -> None:
    await send(to, RESET_SUBJECT, _reset_body(link))


def _verify_body(link: str) -> str:
    return f"""请点击下面的链接验证邮箱：

{link}

验证后你会得到 10 次 Plus 体验。

如果这不是你本人操作的，忽略这封信即可。
"""


def _reset_body(link: str) -> str:
    return f"""请点击下面的链接设置新密码：

{link}

链接一小时内有效，只能用一次。

如果这不是你本人操作的，忽略这封信即可，你的密码不会改变。
"""
