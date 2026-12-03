"""易支付（彩虹易支付 V1）的签名与验签。

纯函数，不出网：下单地址是拼出来的，回调是验出来的，网络由调用方负责
（方案 1.3：出网点只能有一个 —— 那是 upstream 闸口，这里不建任何客户端）。

签名口径（与旧实现一致，utils/payment_providers.py）：把非空参数按字典序
拼成 a=1&b=2，追加商户密钥，取 MD5 小写十六进制；sign / sign_type 不参与。

配置键沿用旧的：EPAY_URL / EPAY_PID / EPAY_KEY（chatshare/config.py）。

时间：这个协议的回调体里**没有可信的付款成功时刻**（R4 已核实）。所以
paid_at 取「本方验证通过的那一刻」——服务器自己的时钟，不是回调里的字段。
谁要是把回调里的字段当付款时间，用户就能自己挑起算点。
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import hmac
import json
import re
from typing import Any, Mapping
from urllib.parse import urlencode

from chatshare import clock, config
from chatshare.errors import PaymentRejected

SIGN_TYPE = "MD5"
TRADE_SUCCESS = "TRADE_SUCCESS"
CHANNELS = ("alipay", "wxpay")

_MONEY = re.compile(r"^\d{1,9}(\.\d{1,2})?$")


@dataclass(frozen=True)
class Callback:
    """验签通过的付款事实。金额一律分，时间一律 UTC 秒。"""

    order_id: str
    provider_txn: str
    amount_minor: int
    paid_at: int
    method: str
    raw_digest: str


def money_to_minor(text: str) -> int:
    if not isinstance(text, str) or not _MONEY.match(text.strip()):
        raise PaymentRejected(f"金额格式不可信: {text!r}")
    whole, dot, frac = text.strip().partition(".")
    return int(whole) * 100 + (int(frac.ljust(2, "0")) if dot else 0)


def minor_to_money(minor: int) -> str:
    return f"{minor // 100}.{minor % 100:02d}"


def sign(params: Mapping[str, Any], key: str) -> str:
    text = "&".join(f"{name}={params[name]}" for name in sorted(params)
                    if name not in ("sign", "sign_type") and params[name] != "")
    return hashlib.md5((text + key).encode("utf-8")).hexdigest()


def _digest(payload: Mapping[str, Any]) -> str:
    body = json.dumps({k: str(payload[k]) for k in sorted(payload)}, ensure_ascii=False)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def begin_params(*, order_id: str, offer_id: str, amount_minor: int, method: str,
                 notify_url: str, return_url: str) -> dict[str, str]:
    """拼出跳转到收银台的参数（含签名）。不发起任何请求。"""
    if method not in CHANNELS:
        raise PaymentRejected(f"不支持的支付方式: {method}")
    if amount_minor <= 0:
        raise PaymentRejected("订单金额非法")
    incomplete = [name for name, value in (("EPAY_URL", config.settings.epay_url),
                                           ("EPAY_PID", config.settings.epay_pid),
                                           ("EPAY_KEY", config.settings.epay_key)) if not value]
    if incomplete:
        raise PaymentRejected("易支付配置不完整: " + ", ".join(incomplete))
    params = {
        "pid": config.settings.epay_pid,
        "type": method,
        "out_trade_no": order_id,
        "name": offer_id,
        "money": minor_to_money(amount_minor),
        "notify_url": notify_url,
        "return_url": return_url,
    }
    params["sign"] = sign(params, config.settings.epay_key)
    params["sign_type"] = SIGN_TYPE
    return params


def begin_url(*, order_id: str, offer_id: str, amount_minor: int, method: str,
              notify_url: str, return_url: str) -> str:
    params = begin_params(order_id=order_id, offer_id=offer_id, amount_minor=amount_minor,
                          method=method, notify_url=notify_url, return_url=return_url)
    return config.settings.epay_url.rstrip("/") + "/submit.php?" + urlencode(params)


def verify(payload: Mapping[str, Any]) -> Callback:
    """验签 + 核商户号 + 核交易状态。任何一条不成立就抛 PaymentRejected。

    验不过就不许落库：这是唯一一道「钱真的到了」的门。
    """
    if not isinstance(payload, Mapping):
        raise PaymentRejected("回调体不是表单")
    if not all(isinstance(name, str) and isinstance(value, str) for name, value in payload.items()):
        raise PaymentRejected("回调体含非字符串字段")

    provided = payload.get("sign", "")
    if len(provided) != 32 or any(c not in "0123456789abcdef" for c in provided):
        raise PaymentRejected("签名字段不合法")
    if payload.get("sign_type", SIGN_TYPE) != SIGN_TYPE:
        raise PaymentRejected("签名方式不是 MD5")
    if not hmac.compare_digest(sign(payload, config.settings.epay_key), provided):
        raise PaymentRejected("验签失败")
    if not config.settings.epay_pid or payload.get("pid") != config.settings.epay_pid:
        raise PaymentRejected("商户号不符")
    if payload.get("trade_status") != TRADE_SUCCESS:
        raise PaymentRejected(f"交易状态不是成功: {payload.get('trade_status')!r}")
    if payload.get("type") not in CHANNELS:
        raise PaymentRejected(f"支付方式不在名单里: {payload.get('type')!r}")

    order_id = payload.get("out_trade_no", "").strip()
    provider_txn = payload.get("trade_no", "").strip()
    if not order_id or not provider_txn:
        raise PaymentRejected("回调缺少订单号或渠道流水号")

    return Callback(
        order_id=order_id,
        provider_txn=provider_txn,
        amount_minor=money_to_minor(payload.get("money", "")),
        paid_at=clock.now(),
        method=payload["type"],
        raw_digest=_digest(payload),
    )
