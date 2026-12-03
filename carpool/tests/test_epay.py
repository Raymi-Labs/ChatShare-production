"""易支付：签名、验签、金额。

这一份**不出网**：签名和验签都是纯函数，跳转地址是拼出来的字符串。
真机上那一步（网关真的收钱）不在这里，也不可能在这里。

签名口径是**双方共同的口径**，所以下面的断言里有一半是「不能变的东西」：
参数怎么拼、按什么顺序、大小写、参与不参与。改一个字符网关那边就验不过，
而症状是「回调一律失败」——最难看出来的那种坏法。
"""
from __future__ import annotations

import dataclasses
import hashlib

import pytest
from carpool.config import settings
from carpool.errors import PaymentRejected

from carpool import epay

KEY = "test-key-not-a-real-secret"
PID = "1005"

# 一笔典型的回调体（金额、订单号都是编的）。`sign` 由下面现算。
CALLBACK = {
    "pid": PID,
    "trade_no": "2026101522001400000000001",
    "out_trade_no": "ord-abc123",
    "type": "alipay",
    "name": "plus-3-30d",
    "money": "31.00",
    "trade_status": "TRADE_SUCCESS",
}


@pytest.fixture(autouse=True)
def configured(monkeypatch):
    monkeypatch.setattr(epay, "settings", dataclasses.replace(
        settings, epay_gateway="https://epay.example.com", epay_pid=PID,
        epay_key=KEY, epay_method="alipay", epay_currency="CNY"))


def _signed(**over) -> dict:
    payload = {**CALLBACK, **over}
    return {**payload, "sign": epay.sign(payload, KEY), "sign_type": "MD5"}


# ---------------------------------------------------------------- 签名口径


def test_签名按字典序拼_末尾追加密钥():
    """口径写死成一个字符串比对：**它就是协议本身**。

    字面量的 md5 不是「实现细节」，而是「我们和网关之间的约定」。
    以后谁改了拼接方式，这条会红，而它应该红。
    """
    params = {"b": "2", "a": "1"}
    assert epay.sign(params, "k") == hashlib.md5(b"a=1&b=2k").hexdigest()


def test_空值不参与签名():
    """网关那边也会跳过空值。跟着跳过，否则双方算出来的串不一样。"""
    assert epay.sign({"a": "1", "b": ""}, "k") == epay.sign({"a": "1"}, "k")


def test_签名和签名方式自己不参与签名():
    """否则就是「用签名算签名」，算不出来。"""
    base = {"a": "1"}
    with_extra = {**base, "sign": "deadbeef", "sign_type": "MD5"}
    assert epay.sign(with_extra, "k") == epay.sign(base, "k")


def test_密钥变了签名就变():
    assert epay.sign({"a": "1"}, "k1") != epay.sign({"a": "1"}, "k2")


# ---------------------------------------------------------------- 金额


def test_分和元的来回():
    assert epay.money_to_minor("31.00") == 3100
    assert epay.money_to_minor("31.5") == 3150
    assert epay.money_to_minor("0.01") == 1
    assert epay.minor_to_money(3100) == "31.00"
    assert epay.minor_to_money(1) == "0.01"


def test_金额永远带两位小数():
    """网关按字符串收。`31.0` 和 `31.00` 在我们这边是同一个数，
    在它那边不一定是——所以拼出去的时候只有一种写法。"""
    assert epay.minor_to_money(3100) == "31.00"
    assert epay.minor_to_money(3000) == "30.00"


@pytest.mark.parametrize("bad", ["31.000", "31元", "-1", "1e3", "", "abc",
                                 "31,00", "1000000000", "+1", "31."])
def test_奇怪的金额一律拒绝(bad):
    """宽松地解析金额字段，就是给「用奇怪写法绕过金额校验」留门。"""
    with pytest.raises(PaymentRejected):
        epay.money_to_minor(bad)


def test_前后空白容忍():
    """**只容忍空白，不容忍别的写法。**

    签名算的是网关发来的那个原样字符串，所以「带空格的 31.00」如果签名对得上，
    它就是网关真的发出来的。为这个拒绝一笔真钱，比多去两个空格糟得多。
    """
    assert epay.money_to_minor(" 31.00 ") == 3100


# ---------------------------------------------------------------- 跳转收银台


def test_跳转地址带齐参数并且签了名():
    url = epay.begin_url(order_id="ord-1", title="plus-3-30d", amount_minor=3100,
                         notify_url="https://x/pay/epay/notify",
                         return_url="https://x/orders/ord-1")
    assert url.startswith("https://epay.example.com/submit.php?")
    for bit in ("pid=1005", "type=alipay", "out_trade_no=ord-1",
                "money=31.00", "sign_type=MD5", "sign="):
        assert bit in url, bit
    # 通知地址和返回地址都要按原样带过去，而且必须是我们自己的公网地址——
    # 拼错了的话回调打不到我们这儿，而钱已经收了。
    assert "notify_url=https%3A%2F%2Fx%2Fpay%2Fepay%2Fnotify" in url
    assert "return_url=https%3A%2F%2Fx%2Forders%2Ford-1" in url


def test_没配渠道就不拼地址(monkeypatch):
    monkeypatch.setattr(epay, "settings", dataclasses.replace(
        settings, epay_gateway="", epay_pid="", epay_key=""))
    assert not epay.ready()
    with pytest.raises(PaymentRejected):
        epay.begin_url(order_id="ord-1", title="t", amount_minor=100,
                       notify_url="https://x/n", return_url="https://x/r")


def test_支付方式不在名单里就不拼地址(monkeypatch):
    """名单是「我们开了什么渠道」的事实，不是网关的能力清单。

    基准同上：取夹具设好的那一份，否则它会因为「没配渠道」而通过。
    """
    monkeypatch.setattr(epay, "settings", dataclasses.replace(
        epay.settings, epay_method="paypal"))
    with pytest.raises(PaymentRejected):
        epay.begin_url(order_id="ord-1", title="t", amount_minor=100,
                       notify_url="https://x/n", return_url="https://x/r")


def test_金额为零的订单不拼地址():
    with pytest.raises(PaymentRejected):
        epay.begin_url(order_id="ord-1", title="t", amount_minor=0,
                       notify_url="https://x/n", return_url="https://x/r")


# ---------------------------------------------------------------- 验回调


def test_正常的回调验得过():
    got = epay.verify(_signed())
    assert got.order_id == "ord-abc123"
    assert got.provider_txn == "2026101522001400000000001"
    assert got.amount_minor == 3100
    assert got.method == "alipay"


def test_签名不对就拒():
    payload = _signed()
    payload["sign"] = "0" * 32
    with pytest.raises(PaymentRejected):
        epay.verify(payload)


def test_改了金额签名就对不上():
    """**这是最关键的一条。** 攻击者若能在签名之后改金额，
    一笔 1 分钱的付款就能换到一张 30 天的票。"""
    payload = _signed()
    payload["money"] = "0.01"
    with pytest.raises(PaymentRejected):
        epay.verify(payload)


def test_换了商户号就拒(monkeypatch):
    """基准取**夹具设好的那一份**，不是模块里那份真的 settings。

    踩过一次：原来写的是 `dataclasses.replace(settings, epay_pid="9999")`，
    而那份真 settings 的 `epay_key` 是空的（测试进程里没有那个环境变量）。
    于是 verify 在「没配密钥」那一道就拒了——**测试通过了，但拒的理由不是
    商户号**。变异测试把这个假通过照出来了：去掉商户号检查之后它还是绿的。
    """
    base = epay.settings
    monkeypatch.setattr(epay, "settings", dataclasses.replace(base, epay_pid="9999"))
    with pytest.raises(PaymentRejected):
        epay.verify(_signed())


def test_没有签名就拒():
    payload = dict(CALLBACK)
    with pytest.raises(PaymentRejected):
        epay.verify(payload)


@pytest.mark.parametrize("bad", ["not-hex-and-32-chars-long-00000000000",
                                 "ABC" + "0" * 29, "", "0" * 31, "0" * 33])
def test_签名字段本身不合法就拒(bad):
    """格式检查在验签之前：一个长度都不对的字段不可能通过验签。"""
    payload = _signed()
    payload["sign"] = bad
    with pytest.raises(PaymentRejected):
        epay.verify(payload)


def test_交易没成功就拒():
    """`WAIT_BUYER_PAY` 之类的状态是「还没给钱」，不是「给过了」。"""
    with pytest.raises(PaymentRejected):
        epay.verify(_signed(trade_status="WAIT_BUYER_PAY"))


def test_别人家的支付方式不认():
    with pytest.raises(PaymentRejected):
        epay.verify(_signed(type="paypal"))


def test_缺订单号或流水号就拒():
    with pytest.raises(PaymentRejected):
        epay.verify(_signed(out_trade_no=""))
    with pytest.raises(PaymentRejected):
        epay.verify(_signed(trade_no=""))


def test_回调体里有非字符串字段就拒():
    """表单永远是字符串。别的东西说明这不是网关发的（或者中间被改过）。"""
    payload = _signed()
    payload["extra"] = {"nested": 1}
    with pytest.raises(PaymentRejected):
        epay.verify(payload)


def test_没配密钥时什么都不认(monkeypatch):
    monkeypatch.setattr(epay, "settings", dataclasses.replace(settings, epay_key=""))
    with pytest.raises(PaymentRejected):
        epay.verify(_signed())
