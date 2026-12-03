"""支付结果页与订单详情页（INTERFACE_DESIGN §3.1 / §3.3，验收 A3 / A4 / A7）。

这三份规格是这一组用例的唯一来源：

  * §3.1 支付结果页三态表（标题 / 正文 / 操作），以及「结算页必须明示
    『一次付费，到期不自动扣费』」；
  * §3.1「待支付订单可恢复：``/orders/{id}`` 与 ``/payment/result`` 都能带出待支付
    订单继续支付」——聚合支付形态下没有「卡」这个对象，这张单能不能接着付就是
    支付方式管理的替代品；
  * §3.3 订单详情六项信息 + 可打印凭证；
  * §2.2 设计系统硬约束（单色主题、锐利直角、零外链）；
  * BROWSER_ACCEPTANCE A3 / A4 / A7：URL 落点、三态文案、恢复支付入口、打印入口、
    客服入口、页面上不出现 token / 账号标识。

用例刻意**不**从模板反推：断言的是页面文本与可访问的入口，不是某个 class 名或
DOM 结构。模板长什么样都可以，如上表成立即可。
"""
import re
import time
from pathlib import Path

import pytest
from test_memory_fixture_support import prepared_memory_off
from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from fastapi.testclient import TestClient

from gateway import saas
from utils import configs, store

TEMPLATES_DIR = Path(__file__).resolve().parents[1] / "templates"

_EMAIL = "buyer@example.com"
_OTHER = "someone-else@example.com"


# --------------------------------------------------------------------------- 夹具

def _build_client(monkeypatch, email=_EMAIL):
    """只挂被测路由的最小应用（与 test_user_page_csrf 同一套路）。

    用 ``app.templates`` 这个对象本身，所以线上那套 CSRF 注入 / 模板全局函数
    在这里同样成立 —— 断言的是线上会跑的那条渲染路径。

    登录态在 ``page_auth`` 这一层给：它是页面侧唯一的会话出口（会话过期跳 /signin
    这件事另有 test_user_page_csrf 覆盖），本组用例关心的是页面内容与恢复支付。
    """
    monkeypatch.setattr(saas, "_current_email", lambda request: email)
    monkeypatch.setattr(saas, "page_auth", lambda request: (email, None))
    api = FastAPI()
    api.add_api_route("/payment/result", saas.payment_result_page, methods=["GET"],
                      response_class=HTMLResponse)
    api.add_api_route("/payment/result/{order_id}", saas.payment_result_page,
                      methods=["GET"], response_class=HTMLResponse)
    api.add_api_route("/orders/{order_id}", saas.order_detail_page, methods=["GET"],
                      response_class=HTMLResponse)
    api.add_api_route("/api/payment/resume", saas.api_payment_resume, methods=["POST"])
    api.add_api_route("/api/order/cancel", saas.api_order_cancel, methods=["POST"])
    api.add_api_route("/help", saas.help_page, methods=["GET"], response_class=HTMLResponse)
    return api


@pytest.fixture(autouse=True)
def _templates_resolve_to_the_repo(monkeypatch):
    """conftest 把 cwd 挪进临时目录，而 loader 用的是相对路径 ``templates``。"""
    from app import templates
    monkeypatch.setattr(templates.env.loader, "searchpath", [str(TEMPLATES_DIR)])
    templates.env.cache.clear()


@pytest.fixture
def client(db, monkeypatch):
    """已登录的浏览器；CSRF 校验照常生效（用例从这个页面里取真 token）。"""
    monkeypatch.setattr(configs, "order_pending_ttl", 1800)
    monkeypatch.setattr(configs, "max_shared_seeds_per_account", 5)
    store.upsert_account("payment-fixture", plan_type="plus", status="healthy")
    prepared_memory_off("payment-fixture")
    with TestClient(_build_client(monkeypatch)) as c:
        yield c


@pytest.fixture
def payment_settings(db, monkeypatch):
    """支付渠道快照：``payment_settings`` 的数据库记录优先于环境变量。"""
    def _settings(provider="epay", methods=("alipay", "wxpay")):
        monkeypatch.setattr(saas.payment.payment_settings, "_record", lambda: (
            {"payment_provider": provider, "payment_currency": "CNY",
             "payment_public_url": "https://pay.example.test", "epay_url": "",
             "epay_pid": "", "epay_key": "", "epay_methods": list(methods),
             "stripe_secret_key": "", "stripe_webhook_secret": ""},
            "rev-1", "{}",
        ))
    return _settings


def _pending_order(order_id="ord_pending", email=_EMAIL, plan="plus-shared-1m",
                   amount="39", age_seconds=60, method="alipay", provider="epay"):
    store.create_order(order_id, email, plan, amount, status="pending",
                       payment_provider=provider, payment_method=method, currency="CNY")
    if age_seconds:
        _backdate(order_id, age_seconds)
    return order_id


def _paid_order(order_id="ord_paid", email=_EMAIL, plan="plus-shared-1m",
                amount="39", days=30):
    store.create_order(order_id, email, plan, amount, status="pending",
                       payment_provider="epay", payment_method="alipay", currency="CNY")
    store.settle_order(order_id)
    return order_id


def _backdate(order_id, seconds):
    """把 ``created_at`` 往前挪，模拟一张已经存在了一段时间的单。

    超时口径（``order_pending_ttl``）是按 ``created_at`` 算的，所以这是构造
    「快到期」「已超时」两种状态的唯一手段 —— 不等待真实时间流过。
    """
    with store._WRITE_LOCK, store._connect() as conn:
        conn.execute("UPDATE orders SET created_at = created_at - ? WHERE order_id = ?",
                     (int(seconds), order_id))


def _body(client, url):
    response = client.get(url, headers={"accept": "text/html"})
    return response


_FORM_RE = re.compile(r"<form\b[^>]*>.*?</form>", re.S | re.I)


def _form_containing(html, needle):
    for form in _FORM_RE.findall(html):
        if needle in form:
            return form
    raise AssertionError(f"页面里找不到含 {needle!r} 的表单")


def _csrf_of(html, needle):
    match = re.search(r'name=["\']csrf_token["\']\s+value=["\']([^"\']*)["\']',
                      _form_containing(html, needle), re.I)
    assert match, "表单缺少 CSRF 隐藏域"
    return match.group(1)


# ------------------------------------------------------ A4 · 支付结果页：成功态

def test_a_paid_order_renders_the_success_state(client, db):
    order_id = _paid_order()
    page = _body(client, f"/payment/result?order_id={order_id}")

    assert page.status_code == 200
    assert "支付成功" in page.text
    assert order_id in page.text, "成功态正文必须含订单号"
    assert "Plus" in page.text and "拼车" in page.text, "成功态正文必须含套餐"
    assert re.search(r"20\d{2}-\d{2}-\d{2}", page.text), "成功态正文必须含有效期"


def test_the_success_state_offers_chat_and_order_actions(client, db):
    order_id = _paid_order()
    page = _body(client, f"/payment/result?order_id={order_id}")

    assert "进入 ChatGPT" in page.text
    assert f'href="/orders/{order_id}"' in page.text, "「查看订单」必须落到订单详情页"


def test_the_legacy_path_form_of_the_result_url_works(client, db):
    order_id = _paid_order()
    page = _body(client, f"/payment/result/{order_id}")

    assert page.status_code == 200
    assert "支付成功" in page.text


# -------------------------------------------------- A4 · 支付结果页：待支付态

def test_a_pending_order_renders_the_waiting_state_with_amount_and_time(client, db):
    order_id = _pending_order()
    page = _body(client, f"/payment/result?order_id={order_id}")

    assert page.status_code == 200
    assert "等待支付" in page.text
    assert order_id in page.text
    assert "39" in page.text, "待支付态正文必须含金额"
    assert "剩余有效时间" in page.text, "待支付态必须显示剩余有效时间"
    assert re.search(r"\d+\s*(分|小时|时)", page.text), "剩余时间要是可读的时长"


def test_the_remaining_time_shrinks_as_the_order_ages(client, db):
    fresh = _pending_order("ord_fresh", age_seconds=60)
    old = _pending_order("ord_old", age_seconds=25 * 60)
    fresh_page = _body(client, f"/payment/result?order_id={fresh}")
    old_page = _body(client, f"/payment/result?order_id={old}")

    def minutes(html):
        match = re.search(r"(\d+)\s*分", html)
        assert match, "页面上要有以分钟计的剩余时间"
        return int(match.group(1))

    assert minutes(old_page.text) < minutes(fresh_page.text), \
        "剩余有效时间必须随时间递减，不是一句写死的文案"


def test_the_waiting_state_offers_resume_and_cancel(client, db):
    order_id = _pending_order()
    page = _body(client, f"/payment/result?order_id={order_id}")

    assert "继续支付" in page.text
    assert "取消订单" in page.text
    assert "resume" in _form_containing(page.text, "继续支付"), \
        "「继续支付」必须是一个真的提交入口，不是一个死链接"


# ---------------------------------------------------- A4 · 支付结果页：失败态

def test_a_failed_order_renders_a_bounded_reason_not_raw_upstream_text(client, db):
    store.create_order("ord_failed", _EMAIL, "plus-shared-1m", "39", status="failed",
                       payment_provider="epay", payment_method="alipay", currency="CNY")
    page = _body(client, "/payment/result?order_id=ord_failed")

    assert page.status_code == 200
    assert "支付未完成" in page.text
    assert "ord_failed" in page.text, "失败态正文必须含订单号"
    assert "重新支付" in page.text
    assert "联系客服" in page.text
    # 原因是有界枚举：不得把上游原文 / HTTP 错误码回显到**用户看得见的内容**里。
    # 判据必须剔除 <style>/<script>：主题样式里的 font-weight: 400/500 是合法 CSS
    # 数值，不是错误码 —— 拿整页文本去匹配会把「设计系统没被污染」误报成泄漏。
    visible = re.sub(r"<style\b.*?</style>|<script\b.*?</script>", "", page.text,
                     flags=re.S | re.I)
    assert not re.search(r"\b(4\d\d|5\d\d)\b", visible), "用户可见内容不得出现原始错误码"


def test_an_expired_order_still_has_a_result_page(client, db):
    """超时单是「待支付」的另一面 —— 用户回到这一页时不能看到空白或 500。"""
    order_id = _pending_order("ord_stale", age_seconds=configs.order_pending_ttl + 60)
    page = _body(client, f"/payment/result?order_id={order_id}")

    assert page.status_code == 200
    assert "支付未完成" in page.text
    assert "重新支付" in page.text


def test_a_dead_order_page_is_not_a_dead_end(client, db):
    """已结束的订单必须给出**可点**的下一步。

    「重新支付」会被服务端拒绝（数据层的已结束订单不会被复活：结算只接受待支付单），
    拒绝文案写着「请重新下单」。如果页面上没有重新下单的落点，用户就被困在这里 ——
    提示指向一个不存在的动作。
    """
    order_id = _pending_order("ord_dead_end", age_seconds=configs.order_pending_ttl + 60)
    page = _body(client, f"/payment/result?order_id={order_id}")

    assert "重新下单" in page.text, "已结束的订单页必须给出重新下单的落点"
    assert re.search(r'href="/checkout\?plan=[^"]+"', page.text), \
        "重新下单必须指向结算页，并带上原套餐"


def test_a_stale_order_is_not_revived_by_the_resume_endpoint(client, db):
    """超时单不能再进「继续支付」——继续支付一张永远不会被回调结算的单是骗人。"""
    order_id = _pending_order("ord_stale2", age_seconds=configs.order_pending_ttl + 60)
    page = _body(client, f"/payment/result?order_id={order_id}")
    token = client.cookies.get(configs.user_csrf_cookie)

    response = client.post("/api/payment/resume", data={"order_id": order_id, "csrf_token": token},
                           headers={"accept": "text/html"}, follow_redirects=False)

    assert response.status_code == 200, "超时单不该被送去渠道收银台"
    assert "支付时限已过" in response.text
    assert store.get_order(order_id)["status"] == "pending", "被拒的续付不得改动订单"


def test_a_paid_order_never_reaches_the_provider_again(client, db, payment_settings, monkeypatch):
    """已支付的单不能再进渠道：resume 的下游是 ``provider.begin``，那是真实收款。

    页面不展示入口不等于端点不可达 —— 手工构造一个 POST 就能打到，所以判据必须
    落在服务端。这里断言的是最坏后果：**一次重复扣款**。
    """
    payment_settings(provider="epay", methods=("alipay", "wxpay"))
    order_id = _paid_order("ord_paid_resume")
    calls = []

    class _Provider:
        name = "epay"
        is_mock = False

        def begin(self, order):
            calls.append(order["order_id"])
            return {"provider": "epay", "redirect_url": "https://pay.example.test/again"}

    monkeypatch.setattr(saas.payment, "provider_for_order", lambda order: _Provider())

    page = _body(client, f"/payment/result?order_id={order_id}")
    # 已支付页没有任何 POST 表单，所以从双重提交 cookie 里取会话 CSRF —— 这正是
    # 页面渲染时用的那一枚值，服务端校验的是同一对 (cookie, form)。
    token = client.cookies.get(configs.user_csrf_cookie)
    assert token, "前提：页面已经下发 CSRF cookie"
    response = client.post("/api/payment/resume", data={"order_id": order_id, "csrf_token": token},
                           headers={"accept": "text/html"}, follow_redirects=False)

    assert calls == [], "已支付的订单绝不能再次调用 provider.begin（重复扣款）"
    assert response.status_code == 200
    assert "已经支付完成" in response.text
    assert store.get_order(order_id)["status"] == "paid"


@pytest.mark.parametrize("status", ["refunding", "refunded"])
def test_refund_states_are_not_described_as_unpaid(client, db, status):
    """退款族收过钱，不能被说成「没有收到付款」，也不能引导重新下单。"""
    order_id = f"ord_{status}"
    store.create_order(order_id, _EMAIL, "plus-shared-1m", "39", status=status,
                       payment_provider="epay", payment_method="alipay", currency="CNY")

    for url in (f"/payment/result?order_id={order_id}", f"/orders/{order_id}"):
        page = _body(client, url)
        assert page.status_code == 200
        assert "没有收到付款" not in page.text, f"{url}：退款态不得说成未付款"
        assert "重新支付" not in page.text, f"{url}：退款态不得提供重新支付入口"


def test_an_unknown_status_is_not_described_as_unpaid(client, db):
    """数据层出现表外状态时，既不能说成成功，也不能说成未付款。"""
    order_id = "ord_mystery"
    store.create_order(order_id, _EMAIL, "plus-shared-1m", "39", status="weird_state",
                       payment_provider="epay", payment_method="alipay", currency="CNY")
    page = _body(client, f"/payment/result?order_id={order_id}")

    assert page.status_code == 200
    assert "weird_state" not in page.text, "表外状态不得原样回显"
    assert "没有收到付款" not in page.text
    assert "重新支付" not in page.text


def test_the_support_entry_points_at_a_live_page(client, db):
    """客服入口必须可达：退款与未知态把用户唯一的出口放在这里。

    指向一个不存在的路径比没有入口更糟 —— 卡片上写着客服，点下去是 404，
    而最需要它的正是这两类用户。
    """
    order_id = "ord_refunded_help"
    store.create_order(order_id, _EMAIL, "plus-shared-1m", "39", status="refunded",
                       payment_provider="epay", payment_method="alipay", currency="CNY")
    page = _body(client, f"/payment/result?order_id={order_id}")
    assert 'href="/help"' in page.text

    helped = client.get("/help", headers={"accept": "text/html"})
    assert helped.status_code == 200, "客服入口不能指向 404"
    assert "客服" in helped.text


def test_resume_failures_render_a_page_instead_of_a_traceback(client, db, payment_settings,
                                                              monkeypatch):
    """渠道停用 / 渠道报错两条路径都必须渲染出页面。

    它们曾经把 ``error=`` 传给只接受 ``failure=`` 的 ``_result_page`` —— 一个
    TypeError，用户看到的是 500 而不是「渠道暂时不可用」。
    """
    payment_settings(provider="epay", methods=("alipay", "wxpay"))
    order_id = _pending_order("ord_resume_fail")
    page = _body(client, f"/payment/result?order_id={order_id}")
    token = _csrf_of(page.text, "继续支付")

    def _failing_lookup(reason):
        """渠道**查不到**（停用）：在 provider_for_order 这一步就抛。"""
        def _provider(order):
            raise saas.payment.PaymentError("upstream raw detail", reason)
        return _provider

    class _FailingBegin:
        """渠道查得到，但发起收银台时失败。"""
        name = "epay"
        is_mock = False

        def begin(self, order):
            raise saas.payment.PaymentError("upstream raw detail", "upstream_unavailable")

    cases = (
        ("provider_disabled", _failing_lookup("provider_disabled"), "原支付方式已不可用"),
        ("upstream_unavailable", lambda order: _FailingBegin(), "支付渠道暂时不可用"),
    )
    for reason, patched, expected in cases:
        monkeypatch.setattr(saas.payment, "provider_for_order", patched)
        response = client.post("/api/payment/resume",
                               data={"order_id": order_id, "csrf_token": token},
                               headers={"accept": "text/html"}, follow_redirects=False)
        assert response.status_code == 200, f"{reason}: 渲染应当成功，而不是抛异常"
        assert expected in response.text
        assert "upstream raw detail" not in response.text, "上游原文不得回显"


# ---------------------------------------------------------------- 归属与鉴权

def test_another_users_order_is_not_readable(client, db):
    store.create_order("ord_theirs", _OTHER, "plus-shared-1m", "39", status="pending",
                       payment_provider="epay", payment_method="alipay", currency="CNY")
    page = _body(client, "/payment/result?order_id=ord_theirs")

    assert page.status_code == 404
    assert "ord_theirs" not in page.text, "别人的订单号不得出现在页面文本里"
    assert "支付成功" not in page.text and "等待支付" not in page.text
    assert _body(client, "/orders/ord_theirs").status_code == 404


def test_an_unknown_order_gets_a_page_not_a_traceback(client, db):
    page = _body(client, "/payment/result?order_id=ord_does_not_exist")

    assert page.status_code == 404
    assert page.headers["content-type"].startswith("text/html")
    assert '{"detail"' not in page.text


def test_a_missing_order_id_does_not_blow_up(client, db):
    page = _body(client, "/payment/result")
    assert page.status_code in (400, 404)
    assert page.headers["content-type"].startswith("text/html")


# ------------------------------------------------------------------ 恢复支付

def test_a_pending_order_can_be_resumed_from_the_result_page(client, db, payment_settings,
                                                             monkeypatch):
    """§3.1 的关键行为：待支付订单要能接着付。

    A4 的判据是「点主按钮之后回到支付流程（URL 或状态变化）」。这里用一个能给出
    跳转地址的渠道来断言那个跳转确实发生；mock 渠道的「立即结算」在另一条用例里。
    """
    payment_settings(provider="epay", methods=("alipay", "wxpay"))
    order_id = _pending_order()
    calls = []

    class _Provider:
        name = "epay"
        is_mock = False

        def begin(self, order):
            calls.append(order["order_id"])
            return {"provider": "epay", "redirect_url": "https://pay.example.test/submit"}

    monkeypatch.setattr(saas.payment, "provider_for_order", lambda order: _Provider())

    page = _body(client, f"/payment/result?order_id={order_id}")
    token = _csrf_of(page.text, "继续支付")
    response = client.post("/api/payment/resume", data={"order_id": order_id, "csrf_token": token},
                           headers={"accept": "text/html"}, follow_redirects=False)

    assert calls == [order_id], "恢复支付必须复用同一张订单，而不是再开一张"
    assert response.status_code == 303
    assert response.headers["location"] == "https://pay.example.test/submit"


def test_a_pending_order_can_be_resumed_from_the_order_detail_page(client, db, payment_settings,
                                                                   monkeypatch):
    """A4 的第二个入口：``/orders/{id}`` 上复用同一枚恢复入口。"""
    payment_settings(provider="epay", methods=("alipay", "wxpay"))
    order_id = _pending_order()
    detail = _body(client, f"/orders/{order_id}")
    assert detail.status_code == 200
    assert "继续支付" in detail.text, "订单详情页必须带出待支付入口"

    seen = []

    class _Provider:
        name = "epay"
        is_mock = False

        def begin(self, order):
            seen.append(order["order_id"])
            return {"provider": "epay", "redirect_url": "https://pay.example.test/again"}

    monkeypatch.setattr(saas.payment, "provider_for_order", lambda order: _Provider())
    token = _csrf_of(detail.text, "继续支付")
    response = client.post("/api/payment/resume", data={"order_id": order_id, "csrf_token": token},
                           headers={"accept": "text/html"}, follow_redirects=False)

    assert seen == [order_id]
    assert response.status_code == 303
    assert response.headers["location"] == "https://pay.example.test/again"


def test_a_resumed_payment_on_the_mock_channel_settles_and_lands_back_on_the_result(
        client, db, payment_settings, monkeypatch):
    """演示通道下「继续支付」要真的把单结掉，并回到结果页显示成功态。"""
    monkeypatch.setattr(configs, "app_env", "test")
    payment_settings(provider="mock", methods=())
    order_id = _pending_order("ord_mock", method="mock", provider="mock")
    page = _body(client, f"/payment/result?order_id={order_id}")
    token = _csrf_of(page.text, "继续支付")

    response = client.post("/api/payment/resume", data={"order_id": order_id, "csrf_token": token},
                           headers={"accept": "text/html"}, follow_redirects=True)

    assert store.get_order(order_id)["status"] == "paid"
    assert "支付成功" in response.text


def test_resuming_another_users_pending_order_is_refused(client, db, monkeypatch):
    order_id = _pending_order("ord_theirs2", email=_OTHER)
    monkeypatch.setattr(saas, "_verify_csrf", lambda request, token: None)
    response = client.post("/api/payment/resume", data={"order_id": order_id, "csrf_token": "x"},
                           headers={"accept": "text/html"}, follow_redirects=False)

    assert response.status_code == 404
    assert store.get_order(order_id)["status"] == "pending"


def test_resume_without_a_valid_csrf_token_is_refused(client, db):
    order_id = _pending_order("ord_csrf")
    response = client.post("/api/payment/resume",
                           data={"order_id": order_id, "csrf_token": "forged"},
                           headers={"accept": "text/html"}, follow_redirects=False)

    assert response.status_code == 403
    assert store.get_order(order_id)["status"] == "pending"


def test_cancelling_a_pending_order_closes_it(client, db):
    order_id = _pending_order("ord_cancel")
    page = _body(client, f"/payment/result?order_id={order_id}")
    token = _csrf_of(page.text, "取消订单")

    response = client.post("/api/order/cancel", data={"order_id": order_id, "csrf_token": token},
                           headers={"accept": "text/html"}, follow_redirects=False)

    assert response.status_code == 303
    assert store.get_order(order_id)["status"] != "pending"
    after = _body(client, f"/payment/result?order_id={order_id}")
    assert "等待支付" not in after.text, "取消之后不能还停在待支付态"


# ------------------------------------------------------------------ 订单详情

def test_the_order_detail_page_carries_all_six_fields(client, db):
    order_id = _paid_order()
    page = _body(client, f"/orders/{order_id}")

    assert page.status_code == 200
    for needle in (order_id, "Plus", "拼车", "39", "CNY", "支付宝"):
        assert needle in page.text, f"订单详情缺少「{needle}」"
    assert re.search(r"20\d{2}-\d{2}-\d{2}", page.text), "订单详情必须含时间"
    assert "已支付" in page.text, "订单详情必须含状态"


def test_the_order_detail_amount_matches_the_checkout_snapshot(client, db):
    """金额是下单时锁定的快照，详情页显示的必须是同一笔。"""
    order_id = _pending_order("ord_snapshot", amount="123")
    page = _body(client, f"/orders/{order_id}")
    assert "123" in page.text


def test_the_order_detail_page_is_printable(client, db):
    order_id = _paid_order("ord_print")
    page = _body(client, f"/orders/{order_id}")

    assert "打印" in page.text, "必须存在可打印凭证的入口"
    assert "@media print" in page.text, "打印形态要有对应的样式，而不是只放一个按钮"


def test_the_order_detail_page_has_a_support_entry(client, db):
    """§3.8：订单详情页必须能找到客服（A7 的第 4 步）。

    客服入口是**站内**页：这一轮锁定「客服与通知仅站内，不接外部渠道」，因此判据
    不是「有没有 mailto: 或外链」（那正是被否决的形态），而是「链接存在且真的能打开」。
    """
    order_id = _paid_order("ord_support")
    page = _body(client, f"/orders/{order_id}")

    assert re.search(r"客服|联系|support", page.text), "订单详情页必须有客服入口"
    links = re.findall(r'href="(/[^"]*)"', page.text)
    support = [href for href in links if href.startswith("/help")]
    assert support, "客服入口必须是站内可点的链接"
    assert client.get(support[0], headers={"accept": "text/html"}).status_code == 200, \
        "客服入口不能指向 404"


def test_the_pending_order_detail_carries_the_resume_entry_and_the_status(client, db):
    order_id = _pending_order("ord_pending_detail")
    page = _body(client, f"/orders/{order_id}")

    assert "待支付" in page.text
    assert "继续支付" in page.text


# -------------------------------------------------------------- A3 · 落点

def test_the_result_page_never_leaks_the_session_token_or_a_seed(client, db):
    """§3.1 / A4：不出现 token、不出现账号标识。"""
    order_id = _paid_order("ord_leak")
    page = _body(client, f"/payment/result?order_id={order_id}")
    detail = _body(client, f"/orders/{order_id}")

    for body in (page.text, detail.text):
        assert "token" not in body.lower() or "csrf_token" in body, \
            "页面上不得出现会话 token"
        assert "req_token" not in body
        assert "@example.com" not in body, "页面上不得出现账号邮箱"


def test_the_new_pages_follow_the_design_system(client, db):
    """§2.2 硬约束：单色主题、无外链、无新配色。"""
    _paid_order("ord_theme")
    bodies = [
        _body(client, "/payment/result?order_id=ord_theme").text,
        _body(client, "/orders/ord_theme").text,
    ]
    for body in bodies:
        assert '{% extends "base.html" %}' not in body
        assert "cdn.tailwindcss.com" not in body
        assert "fonts.googleapis" not in body
        assert "gradient(" not in body, "§2.2：渐变属禁用项"
        assert "border-radius" not in body or "border-radius: 0" in body, \
            "§2.2：锐利直角"


def test_every_post_form_on_the_new_pages_carries_csrf(client, db):
    order_id = _pending_order("ord_forms")
    for url in (f"/payment/result?order_id={order_id}", f"/orders/{order_id}"):
        html = _body(client, url).text
        for form in _FORM_RE.findall(html):
            if re.search(r'method\s*=\s*["\']?post', form, re.I):
                assert 'name="csrf_token"' in form, f"{url} 有 POST 表单没带 CSRF"


# ------------------------------------------------------------------ 价格明示

def test_the_checkout_page_states_that_nothing_auto_renews():
    """§3.1：结算页必须明示「一次付费，到期不自动扣费」（A3 的硬判据）。"""
    text = (TEMPLATES_DIR / "checkout.html").read_text(encoding="utf-8")
    assert "到期不自动续费" in text


def test_the_checkout_redirects_to_the_result_page_on_submission():
    """A3：提交后必须落在 ``/payment/result``，落到 dashboard 即视为落点缺失。"""
    source = Path(saas.__file__).read_text(encoding="utf-8")
    checkout = source.split("async def api_checkout")[1].split("\ndef ")[0]
    assert '"/payment/result' in checkout, "下单成功后必须落在支付结果页"
    assert 'RedirectResponse(url="/dashboard"' not in checkout


@pytest.mark.parametrize('path', ['/payment/result?order_id=ord_retry_link', '/orders/ord_retry_link'])
def test_failed_order_primary_retry_opens_new_checkout(client, db, path):
    store.create_order('ord_retry_link', _EMAIL, 'plus-shared-1m', '39', status='failed')
    page = _body(client, path)
    assert re.search(r'<a[^>]+href="/checkout\?plan=plus-shared-1m"[^>]*>重新支付</a>', page.text)
    assert 'action="/api/payment/resume"' not in page.text
    assert store.get_order('ord_retry_link')['status'] == 'failed'
