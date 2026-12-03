"""发信。

## 发不出去就说发不出去

`send` 失败时抛 `MailError`，调用方要如实告诉用户「邮件没发出去」。
**不能假装成功**——用户会去收件箱等一封永远不来的信，然后以为是自己邮箱的问题。

## 在线程里发

SMTP 是阻塞的。在事件循环里发一封信，全站所有人一起等那个 TCP 握手。

## 正文是纯文本

没有 HTML 模板，没有图片，没有追踪像素。一封只有一个链接的信，
纯文本是最快到达、最不容易进垃圾箱、也最容易让人相信的形式。
"""
from __future__ import annotations

import asyncio
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import formataddr

from .config import settings

VERIFY_SUBJECT = "验证你的 ChatShare 邮箱"
RESET_SUBJECT = "重置 ChatShare 密码"
DELETE_SUBJECT = "ChatShare 注销申请确认"

# 发件人显示名。收件箱里那一行字是用户唯一的判断依据，
# 一个裸邮箱地址看起来就像垃圾邮件。
FROM_NAME = "ChatShare"


class MailError(Exception):
    """发信失败。消息会给用户看（不含服务器细节）。"""


def _send_blocking(to: str, subject: str, body: str, message_id: str | None = None) -> None:
    if not settings.mail_ready:
        raise MailError("邮件服务未配置")

    message = EmailMessage()
    message["From"] = formataddr((FROM_NAME, settings.smtp_from))
    message["To"] = to
    message["Subject"] = subject
    if message_id:
        message["Message-ID"] = message_id
    message.set_content(body)

    tls = ssl.create_default_context()
    if settings.smtp_ssl:
        server = smtplib.SMTP_SSL(settings.smtp_host, settings.smtp_port, timeout=20, context=tls)
    else:
        server = smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=20)
    try:
        if not settings.smtp_ssl:
            server.starttls(context=tls)
        if settings.smtp_user:
            server.login(settings.smtp_user, settings.smtp_password)
        refused = server.send_message(message)
        if refused:
            raise smtplib.SMTPRecipientsRefused(refused)
    finally:
        # DATA acceptance is authoritative; a failed QUIT must not resend mail.
        try:
            server.quit()
        except (OSError, smtplib.SMTPException):
            server.close()


async def send(to: str, subject: str, body: str, *, message_id: str | None = None) -> None:
    try:
        if message_id:
            await asyncio.to_thread(_send_blocking, to, subject, body, message_id)
        else:
            await asyncio.to_thread(_send_blocking, to, subject, body)
    except (OSError, smtplib.SMTPException) as exc:
        # 原始异常里可能有服务器地址和账号，不往上带。
        raise MailError("邮件暂时发不出去，请稍后再试") from exc


async def send_verify(to: str, link: str) -> None:
    await send(to, VERIFY_SUBJECT, f"""点击下面的链接验证邮箱：

{link}

链接 24 小时内有效。

如果这不是你本人操作的，忽略这封信即可。
""")


async def send_reset(to: str, link: str) -> None:
    await send(to, RESET_SUBJECT, f"""点击下面的链接设置新密码：

{link}

链接 1 小时内有效，只能用一次。

如果这不是你本人操作的，忽略这封信即可，你的密码不会改变。
""")


async def send_delete(to: str, link: str, due_text: str, wait_days: int) -> None:
    """注销确认信。

    **这封信的作用是撤销，不是确认。** 用户已经提交了（提交时要输密码），
    所以这封信不该再要一次确认——它要在他后悔的那一秒给出一条路。

    到期时间写的是**北京时间的日期**而不是「15 天后」：他要知道是哪一天，
    好判断自己还来不来得及。

    **正文不能写成「账号已停止使用」。** 等待期里账号是照常的（能登录、能聊天、
    票还在），停的只有会话——那是提交那一刻的防冒名措施。第一版正文写的是
    「账号现在已经停止使用」，和账户页上「在那之前一切都照常，随时可以撤销」
    直接打架：一封信说号没了，同一分钟的那一页说一切照常，用户只能信一个。
    实测走查时读出来的（2026-10-16），改掉。
    """
    await send(to, DELETE_SUBJECT, f"""你的 ChatShare 账号注销申请已收到。

已经帮你退出所有设备（重新登录即可继续使用）。
{wait_days} 天之后（{due_text}）数据将不可恢复。在那之前账号一切照常，随时可以撤销。

如果这不是你本人操作的，或者你改主意了，点下面的链接撤销：

{link}

这封信请保留到 {due_text}。
""")
