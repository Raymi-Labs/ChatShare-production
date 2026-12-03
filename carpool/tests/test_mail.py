"""信里写的话，必须和用户在站上看到的一致。

## 为什么这值得一条测试

注销那封信的第一版正文写的是「账号现在已经停止使用，所有设备都已退出登录」，
而同一分钟的账户页上写的是「在那之前一切都照常，随时可以撤销」。**两句话在
说同一件相反的事**，用户只能信一个。

哪一句是真的？账户页那句。等待期是给用户反悔的，不是惩罚——实测（2026-10-16，
生产 chatshare.tv）：提交注销之后，重新登录仍然进得去，概览、订单、席位都在，
只有会话被吊销了（那是提交那一刻的防冒名措施）。

所以这封信欠用户两件事：**「你为什么被登出了」**（会话被吊销，重新登录即可），
和**「它还没死」**（随时可以撤销）。原文两件都没说对。

## 测的是真函数，不是抄下来的一段字

正文通过 `mail.send_delete` 自己拼出来，再从一个**假 SMTP** 上交出去——
断言打在真正会被发出去的那份字节上。照着 mail.py 抄一遍正文再断言，
测的是抄本，而抄本不会跟着代码改。
"""
from __future__ import annotations

from dataclasses import dataclass

import pytest

from carpool import mail

LINK = "https://chatshare.tv/undelete?t=PLACEHOLDER-TOKEN"
DUE = "10 月 23 日"
WAIT = 7


@dataclass
class _Smtp:
    """够 `_send_blocking` 跑完的最小一份配置。"""
    mail_ready: bool = True
    smtp_host: str = "smtp.example.invalid"
    smtp_port: int = 465
    smtp_from: str = "noreply@example.invalid"
    smtp_ssl: bool = True
    smtp_user: str = ""


@pytest.fixture
def outbox(monkeypatch):
    """拦住 SMTP，把**真正要发出去的那个 message** 记下来。"""
    box: list = []

    class FakeSmtp:
        def __init__(self, *args, **kwargs) -> None:
            pass

        def login(self, *args, **kwargs) -> None:
            pass

        def send_message(self, message) -> None:
            box.append(message)

        def quit(self) -> None:
            pass

    monkeypatch.setattr(mail, "settings", _Smtp())
    monkeypatch.setattr(mail.smtplib, "SMTP_SSL", FakeSmtp)
    return box


async def test_注销信不说账号已经停了(outbox) -> None:
    """这条钉的就是那个被读出来的矛盾。

    改回去（把「照常」换回「停止使用」）这条就红——那是它存在的唯一理由。
    """
    await mail.send_delete("someone@example.com", LINK, DUE, WAIT)
    body = outbox[0].get_content()

    assert "停止使用" not in body, "等待期里账号照常可用，实测过；这句话是错的"
    assert "随时可以撤销" in body, "信的重点是给出一条反悔的路"


async def test_注销信说清为什么被登出了(outbox) -> None:
    """会话被吊销是真的发生的事，用户会立刻发现，信里得先解释。

    「所有设备都已退出登录」这句话本身没写错——错的是它后面跟的那半句
    「账号已停止使用」。分开断言，是为了让「哪半句对」在测试里是清楚的。
    """
    await mail.send_delete("someone@example.com", LINK, DUE, WAIT)
    body = outbox[0].get_content()
    assert "重新登录" in body


async def test_注销信把链接和到期日原样带上(outbox) -> None:
    """链接是这封信存在的理由，日期是他判断来不来得及的依据。

    链接不能在这里拼——它是路由拼好的（域来自 `CARPOOL_ORIGIN`），
    这里只保证**传进来的那一条**不被改写、不被截断。
    """
    await mail.send_delete("someone@example.com", LINK, DUE, WAIT)
    body = outbox[0].get_content()
    assert LINK in body
    assert DUE in body
    assert str(WAIT) in body


async def test_注销信的头是对的(outbox) -> None:
    """收件箱里那一行字是用户唯一的判断依据：一个裸地址看起来就像垃圾邮件。"""
    await mail.send_delete("someone@example.com", LINK, DUE, WAIT)
    message = outbox[0]
    assert message["To"] == "someone@example.com"
    assert mail.FROM_NAME in message["From"]
    assert message.get_content_type() == "text/plain", "纯文本最快到达、最不像垃圾邮件"

async def test_queue_message_id_and_accepted_data_survives_failed_quit(monkeypatch):
    sent=[]
    class Smtp:
        def __init__(self,*a,**kw): pass
        def send_message(self,message):sent.append(message);return {}
        def quit(self):raise OSError('closed after accepted DATA')
        def close(self):pass
    monkeypatch.setattr(mail,'settings',_Smtp())
    monkeypatch.setattr(mail.smtplib,'SMTP_SSL',Smtp)
    await mail.send('a@example.test','test','test',message_id='<stable@example.test>')
    assert sent[0]['Message-ID']=='<stable@example.test>'

@pytest.mark.parametrize('implicit_tls', [True, False])
async def test_smtp_requires_trusted_certificate_and_matching_hostname(monkeypatch, implicit_tls):
    import ssl
    contexts=[]
    events=[]
    class Smtp:
        def __init__(self,*args,**kwargs):
            if 'context' in kwargs:contexts.append(kwargs['context']);events.append('tls')
        def starttls(self,*,context):contexts.append(context);events.append('tls')
        def login(self,*args):events.append('login')
        def send_message(self,message):events.append('send');return {}
        def quit(self):pass
    from types import SimpleNamespace
    settings=SimpleNamespace(mail_ready=True,smtp_host='smtp.example.test',smtp_port=465 if implicit_tls else 587,
        smtp_from='sender@example.test',smtp_ssl=implicit_tls,smtp_user='synthetic-user',smtp_password='synthetic-only')
    monkeypatch.setattr(mail,'settings',settings)
    monkeypatch.setattr(mail.smtplib,'SMTP_SSL' if implicit_tls else 'SMTP',Smtp)
    await mail.send('recipient@example.test','test','test')
    assert len(contexts)==1
    assert contexts[0].check_hostname is True
    assert contexts[0].verify_mode==ssl.CERT_REQUIRED
    assert events==['tls','login','send']
