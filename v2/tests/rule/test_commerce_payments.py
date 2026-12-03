"""易支付的签名与验签（方案 5.2）。全部离线，不发任何请求。"""
from dataclasses import replace

import pytest

from chatshare import config
from chatshare.commerce import payments
from chatshare.errors import PaymentRejected

PID = "1001"
KEY = "testkey"


@pytest.fixture
def epay(monkeypatch, frozen_time):
    monkeypatch.setattr(config, "settings", replace(
        config.settings, epay_url="https://pay.example", epay_pid=PID, epay_key=KEY))
    return config.settings


def notify(**overrides) -> dict:
    payload = {"pid": PID, "type": "alipay", "out_trade_no": "o_1", "trade_no": "T-1",
               "money": "31.00", "trade_status": "TRADE_SUCCESS", "name": "plus-5-30d"}
    payload.update(overrides)
    payload["sign"] = payments.sign(payload, KEY)
    payload["sign_type"] = "MD5"
    return payload


def test_签名口径为字典序非空拼接():
    """a=1&b=2 追加密钥，排除 sign / sign_type，空值不参与。"""
    expected = payments.sign({"b": "2", "a": "1", "sign": "x", "sign_type": "MD5", "c": ""}, KEY)
    import hashlib
    assert expected == hashlib.md5(f"a=1&b=2{KEY}".encode()).hexdigest()


def test_验签通过给出付款事实(epay):
    callback = payments.verify(notify())
    assert callback.order_id == "o_1"
    assert callback.provider_txn == "T-1"
    assert callback.amount_minor == 3100
    assert callback.method == "alipay"
    assert callback.raw_digest


def test_付款时间取本方验证时刻(epay, frozen_time):
    """易支付回调体里没有可信的付款时刻，只用服务器自己的时钟。"""
    assert payments.verify(notify()).paid_at == frozen_time


def test_金额篡改后验签失败(epay):
    payload = notify()
    payload["money"] = "0.01"
    with pytest.raises(PaymentRejected, match="验签失败"):
        payments.verify(payload)


def test_商户号不符被拒(epay):
    payload = notify()
    payload["pid"] = "9999"
    payload["sign"] = payments.sign(payload, KEY)
    with pytest.raises(PaymentRejected, match="商户号"):
        payments.verify(payload)


def test_非成功状态被拒(epay):
    payload = notify(trade_status="WAIT_BUYER_PAY")
    payload["sign"] = payments.sign(payload, KEY)
    with pytest.raises(PaymentRejected, match="交易状态"):
        payments.verify(payload)


def test_支付方式不在名单里被拒(epay):
    payload = notify(type="qqpay")
    payload["sign"] = payments.sign(payload, KEY)
    with pytest.raises(PaymentRejected, match="支付方式"):
        payments.verify(payload)


def test_签名方式不是MD5被拒(epay):
    payload = notify()
    payload["sign_type"] = "RSA"
    with pytest.raises(PaymentRejected, match="签名方式"):
        payments.verify(payload)


def test_签名字段形状不对被拒(epay):
    payload = notify()
    payload["sign"] = "ZZZZ"
    with pytest.raises(PaymentRejected, match="签名字段"):
        payments.verify(payload)


def test_缺少渠道流水号被拒(epay):
    payload = notify(trade_no="")
    payload["sign"] = payments.sign(payload, KEY)
    with pytest.raises(PaymentRejected, match="缺少订单号"):
        payments.verify(payload)


@pytest.mark.parametrize("money", ["", "abc", "-1.00", "12.345", "1e3", "31.000"])
def test_金额格式不可信被拒(epay, money):
    payload = notify(money=money)
    payload["sign"] = payments.sign(payload, KEY)
    with pytest.raises(PaymentRejected):
        payments.verify(payload)


@pytest.mark.parametrize("text,minor", [("31", 3100), ("31.0", 3100), ("31.05", 3105),
                                        ("0.01", 1), ("1904.00", 190400)])
def test_金额转分(text, minor):
    assert payments.money_to_minor(text) == minor
    assert payments.minor_to_money(minor) == f"{minor // 100}.{minor % 100:02d}"


def test_下单参数可被自己验证(epay):
    params = payments.begin_params(order_id="o_1", offer_id="plus-5-30d", amount_minor=3100,
                                   method="alipay", notify_url="https://s/n",
                                   return_url="https://s/r")
    assert params["sign_type"] == "MD5"
    assert params["money"] == "31.00"
    assert params["sign"] == payments.sign(params, KEY)
    assert payments.begin_url(order_id="o_1", offer_id="plus-5-30d", amount_minor=3100,
                              method="alipay", notify_url="https://s/n",
                              return_url="https://s/r").startswith("https://pay.example/submit.php?")


def test_配置不全时明确报错(epay, monkeypatch):
    monkeypatch.setattr(config, "settings", replace(config.settings, epay_key=""))
    with pytest.raises(PaymentRejected, match="配置不完整"):
        payments.begin_params(order_id="o_1", offer_id="plus-5-30d", amount_minor=3100,
                              method="alipay", notify_url="https://s/n", return_url="https://s/r")
