"""易支付：签名、验签、收银台地址。**纯函数，不出网。**

## 签名口径是抄来的，因为它是一个双方共同的口径

把非空参数按字典序拼成 `a=1&b=2`，追加商户密钥，取 MD5 小写十六进制；
`sign` / `sign_type` 不参与。这个口径来自 V2（`v2/chatshare/commerce/payments.py`，
再往上是 `utils/payment_providers.py`），而它是**跑通过真钱的**。
自己重写一个「等价」的签名是最容易犯的那种错：看起来一样，只在某些参数上不一样，
而症状是网关那边一律验不过——一个没人会去读的失败。

## 回调体里没有可信的付款时间

V2 那边核实过（标注 R4）：这个协议的回调里没有可信的「付款成功时刻」。
所以 `paid_at` 用**服务器自己的时钟**——验证通过的那一刻。
信回调里的字段等于让用户自己挑生效日期，而到期时间是从 `paid_at` 算的。

## 金额按分比，格式不对的一律拒绝

网关给的是 `"31.00"` 这种十进制字符串，而订单里存的是分。先转成整数分再比，
**并且要求格式严格**：`31.0`、`31.000`、`31元`、`-1`、`1e3` 全部拒绝。
宽松地解析一个金额字段，就是在给「用奇怪写法绕过金额校验」留门。

## 这一层不做任何网络请求

出网点只有镜像那个闸口（方案 1.3）。这里拼地址、验签、算钱，
把「跳过去」和「收通知」留给路由。
"""
from __future__ import annotations

import hashlib
import hmac
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

from .config import settings
from .errors import PaymentRejected

SIGN_TYPE = "MD5"
TRADE_SUCCESS = "TRADE_SUCCESS"

# 网关支持的方式。我们只开了支付宝，但验签时按这张名单认——
# 名单外的 `type` 是「这个回调不是我们开的那个渠道」的证据。
CHANNELS = ("alipay", "wxpay")

# 金额：最多 9 位整数 + 最多两位小数。见模块文档。
_MONEY = re.compile(r"^\d{1,9}(\.\d{1,2})?$")


@dataclass(frozen=True)
class Callback:
    """验签通过的付款事实。金额一律分，时间一律 UTC 秒。"""

    order_id: str
    provider_txn: str
    amount_minor: int
    method: str


def money_to_minor(text: str) -> int:
    """`"31.00"` → `3100`。格式不对就拒绝（见模块文档）。"""
    if not isinstance(text, str) or not _MONEY.match(text.strip()):
        raise PaymentRejected("金额格式不可信")
    whole, dot, frac = text.strip().partition(".")
    return int(whole) * 100 + (int(frac.ljust(2, "0")) if dot else 0)


def minor_to_money(minor: int) -> str:
    """`3100` → `"31.00"`。**永远带两位小数**：网关那边按字符串收。"""
    return f"{minor // 100}.{minor % 100:02d}"


def sign(params: Mapping[str, Any], key: str) -> str:
    text = "&".join(f"{name}={params[name]}" for name in sorted(params)
                    if name not in ("sign", "sign_type") and params[name] != "")
    return hashlib.md5((text + key).encode("utf-8")).hexdigest()


def ready() -> bool:
    """三个参数齐了才算配好。少一个就该在启动日志里看得见（`describe`）。"""
    return bool(settings.epay_gateway and settings.epay_pid and settings.epay_key)


def begin_params(*, order_id: str, title: str, amount_minor: int,
                 notify_url: str, return_url: str) -> dict[str, str]:
    """跳转收银台的参数（含签名）。**不发起任何请求。**"""
    if not ready():
        raise PaymentRejected("支付渠道未配置")
    if amount_minor <= 0:
        raise PaymentRejected("订单金额非法")
    if settings.epay_method not in CHANNELS:
        raise PaymentRejected("支付方式不在名单里")
    params = {
        "pid": settings.epay_pid,
        "type": settings.epay_method,
        # `out_trade_no` 就是我们的订单号：回调靠它找到那一笔。
        "out_trade_no": order_id,
        "name": title,
        "money": minor_to_money(amount_minor),
        "notify_url": notify_url,
        "return_url": return_url,
        "currency": settings.epay_currency,
    }
    params["sign"] = sign(params, settings.epay_key)
    params["sign_type"] = SIGN_TYPE
    return params


def begin_url(*, order_id: str, title: str, amount_minor: int,
              notify_url: str, return_url: str) -> str:
    params = begin_params(order_id=order_id, title=title, amount_minor=amount_minor,
                          notify_url=notify_url, return_url=return_url)
    return settings.epay_gateway.rstrip("/") + "/submit.php?" + urlencode(params)


def verify(payload: Mapping[str, Any]) -> Callback:
    """验签 + 核商户号 + 核交易状态。**任何一条不成立就拒绝。**

    这是唯一一道「钱真的到了」的门。所以它按顺序把每一件事都查一遍，
    而且**不区分失败原因地对外说同一句话**——调用方记日志时能拿到具体的，
    但回给渠道的只有 `fail`。

    签名比较用 `hmac.compare_digest`：`==` 会在第一个不同的字符处提前返回，
    这个时间差能被用来逐字节试出签名。
    """
    if not isinstance(payload, Mapping):
        raise PaymentRejected("回调体不是表单")
    if not all(isinstance(name, str) and isinstance(value, str)
               for name, value in payload.items()):
        raise PaymentRejected("回调体含非字符串字段")
    if not settings.epay_key:
        raise PaymentRejected("支付渠道未配置")

    provided = payload.get("sign", "")
    if len(provided) != 32 or any(c not in "0123456789abcdef" for c in provided):
        raise PaymentRejected("签名字段不合法")
    if payload.get("sign_type", SIGN_TYPE) != SIGN_TYPE:
        raise PaymentRejected("签名方式不是 MD5")
    if not hmac.compare_digest(sign(payload, settings.epay_key), provided):
        raise PaymentRejected("验签失败")
    if not settings.epay_pid or payload.get("pid") != settings.epay_pid:
        raise PaymentRejected("商户号不符")
    if payload.get("trade_status") != TRADE_SUCCESS:
        raise PaymentRejected(f"交易状态不是成功: {payload.get('trade_status')!r}")
    if payload.get("type") not in CHANNELS:
        raise PaymentRejected(f"支付方式不在名单里: {payload.get('type')!r}")

    order_id = str(payload.get("out_trade_no", "")).strip()
    provider_txn = str(payload.get("trade_no", "")).strip()
    if not order_id or not provider_txn:
        raise PaymentRejected("回调缺少订单号或渠道流水号")

    return Callback(
        order_id=order_id[:64],
        provider_txn=provider_txn[:64],
        amount_minor=money_to_minor(str(payload.get("money", ""))),
        method=str(payload["type"]),
    )
