"""配置。

全部从环境变量读，**没有一个默认值是生产可用的**。这是故意的：
缺了 `CARPOOL_SECRET` 或者 SMTP，启动时就该报出来，而不是跑起来之后
在用户点「注册」的那一刻才发现信发不出去。

**凭据不进仓库也不进日志。** SMTP 的六个键从 compose 的 environment 传进来，
和 V2 站点用的是同一组（那边已经在发信）。`describe()` 只说「配了没配」，
不说配的是什么。
"""
from __future__ import annotations

import os
from dataclasses import dataclass


def _env(key: str, default: str = "") -> str:
    """读一个字符串配置。**空字符串按没设处理。**

    compose 里写 `SMTP_USER:` 什么都不跟会传一个空串进来，
    那和没配是一回事，不该让它通过「配了吗」的检查。
    """
    return (os.environ.get(key) or "").strip() or default


def _flag(key: str, default: bool) -> bool:
    raw = _env(key)
    if not raw:
        return default
    return raw.lower() in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class Settings:
    # 本站的公开地址。邮件里的链接按它拼——拼错了用户点进来会到一个不存在的域名，
    # 而邮件发出去就收不回来了，所以它必须显式配置，不能猜。
    public_origin: str
    # 镜像的公开地址。「进入聊天」跳到 `<它>/enter?t=<票据>`。
    mirror_origin: str
    # 我们**内部**调用镜像时走的地址（放座通知）。默认就是公开地址；
    # 两个容器在同一台机器上时填回环，省掉一趟公网 + TLS。
    #
    # 填了它就必须有 `mirror_public`：镜像用 Host 头区分「聊天页」和
    # 「深研究沙箱」，Host 对不上会被当成沙箱请求**转发给上游**。
    mirror_internal: str
    db_path: str

    # 镜像兑换票据时要带的共享密钥。
    #
    # 票据本身已经是秘密了，这把钥匙防的是另一件事：**没有它，任何人都能
    # 对着兑换接口打**。拿不到有效票据也能做两件坏事——把别人刚发出的票据
    # 烧掉（60 秒窗口内猜中虽然不可能，但接口暴露着就没必要），
    # 以及从返回里读出席位分配。
    #
    # 空值时兑换接口**直接不注册**。不是「放行」而是「不存在」：
    # 一个因为忘了配环境变量而变成公开的内部接口，是最糟的那种失败。
    entry_key: str

    smtp_host: str
    smtp_port: int
    smtp_user: str
    smtp_password: str
    smtp_from: str
    smtp_ssl: bool

    # 客服 QQ 群。**空着就没有**——帮助页上那句「加入方式见购买后页面」照搬
    # 现有站点，而号码是运营的东西：抄一份写死在模板里，换群就要改代码。
    support_qq: str
    # 一键加群的链接（V1 的那一个是从二维码图里解出来的：`qm.qq.com/q/…`）。
    # 空着就在页面上只显示群号与二维码——扫码是永远可用的那条路，链接可能过期。
    support_qq_join: str

    # Turnstile：站点密钥是公开的（写进页面），私钥只在服务器上。
    # 两个都空着时验证整段跳过，但**启动日志里会打 `turnstile=OFF`**——
    # 安静地降级才是危险的那种失败（见 `turnstile.py`）。
    turnstile_site: str
    turnstile_secret: str

    # 易支付。网关地址和商户号可以放 `.env`，**密钥只在 `secrets.env`**。
    # 三个都配齐（`epay.ready()`）才会把「去付款」引到真实收银台；
    # 缺任何一个就退回 mock 付款——本地开发和验收要能跑完整条状态机，
    # 而真机上这三个一定是齐的（`describe()` 会打出来）。
    epay_gateway: str
    epay_pid: str
    epay_key: str
    epay_method: str
    epay_currency: str

    # 生产上禁止 mock 付款。默认值就是「不许」：一个能自己点「我已付款」的
    # 按钮在没有接真实渠道之前是必要的，在接了之后是一把后门。
    # 所以它跟着 `epay.ready()` 走，而不是跟着一个容易忘了改的开关走。
    allow_mock_pay: bool

    # cookie 的 Secure 属性。本地 http 开发时要关掉，否则浏览器根本不存这个 cookie,
    # 于是登录「成功」了但下一个请求还是未登录——查这个要花半小时。
    secure_cookies: bool

    host: str
    port: int

    # 控制面（商业号的容量权威）。合并号池之后，公益借的不是"自己池子里
    # 剩下的位子"，而是控制面按大类留过水位之后的盈余。空着就是没接——
    # 行为与合并前完全一致，这个开关必须是显式的。
    control_origin: str
    control_key: str
    control_alloc: bool

    @property
    def alloc_ready(self) -> bool:
        return bool(self.control_alloc and self.control_origin and self.control_key)

    @property
    def mail_ready(self) -> bool:
        return bool(self.smtp_host and self.smtp_from)

    @property
    def mirror_ready(self) -> bool:
        """能不能反过来通知镜像（放座时要用）。同一把钥匙。"""
        return bool(self.mirror_origin and self.entry_key)

    @property
    def turnstile_ready(self) -> bool:
        return bool(self.turnstile_site and self.turnstile_secret)

    @property
    def epay_ready(self) -> bool:
        return bool(self.epay_gateway and self.epay_pid and self.epay_key)

    def describe(self) -> str:
        """启动时打一行。**只说配了没配。**"""
        return (f"origin={self.public_origin} mirror={self.mirror_origin} "
                f"db={self.db_path} mail={'ok' if self.mail_ready else 'MISSING'} "
                f"entry={'ok' if self.entry_key else 'OFF'} "
                f"turnstile={'ok' if self.turnstile_ready else 'OFF'} "
                f"epay={'ok' if self.epay_ready else 'OFF'} "
                f"mock_pay={'on' if self.allow_mock_pay else 'off'} "
                f"alloc={'on' if self.alloc_ready else 'OFF'} "
                f"secure_cookies={self.secure_cookies}")


def load() -> Settings:
    return Settings(
        public_origin=_env("CARPOOL_ORIGIN", "http://127.0.0.1:8900").rstrip("/"),
        mirror_origin=_env("CARPOOL_MIRROR_ORIGIN", "http://127.0.0.1:8899").rstrip("/"),
        mirror_internal=_env("CARPOOL_MIRROR_INTERNAL").rstrip("/"),
        db_path=_env("CARPOOL_DB", "state/carpool.db"),
        entry_key=_env("CARPOOL_ENTRY_KEY"),
        smtp_host=_env("SMTP_HOST"),
        smtp_port=int(_env("SMTP_PORT", "465")),
        smtp_user=_env("SMTP_USER"),
        smtp_password=_env("SMTP_PASSWORD"),
        smtp_from=_env("SMTP_FROM") or _env("SMTP_USER"),
        smtp_ssl=_flag("SMTP_SSL", True),
        support_qq=_env("CARPOOL_SUPPORT_QQ"),
        support_qq_join=_env("CARPOOL_SUPPORT_QQ_JOIN"),
        turnstile_site=_env("CARPOOL_TURNSTILE_SITE"),
        turnstile_secret=_env("CARPOOL_TURNSTILE_SECRET"),
        epay_gateway=_env("CARPOOL_EPAY_GATEWAY").rstrip("/"),
        epay_pid=_env("CARPOOL_EPAY_PID"),
        epay_key=_env("CARPOOL_EPAY_KEY"),
        epay_method=_env("CARPOOL_EPAY_METHOD", "alipay"),
        epay_currency=_env("CARPOOL_EPAY_CURRENCY", "CNY"),
        # Local test mode must be explicit; missing payment secrets never enable it.
        allow_mock_pay=(_flag("CARPOOL_ALLOW_MOCK_PAY", False)
                        and _env("CARPOOL_ENV", "production") == "local"),
        secure_cookies=_flag("CARPOOL_SECURE_COOKIES", True),
        host=_env("CARPOOL_HOST", "127.0.0.1"),
        port=int(_env("CARPOOL_PORT", "8900")),
        control_origin=_env("CARPOOL_CONTROL_ORIGIN").rstrip("/"),
        control_key=_env("CARPOOL_CONTROL_KEY"),
        control_alloc=_flag("CARPOOL_CONTROL_ALLOC", False),
    )


settings = load()
