"""B10 · ``/account`` 与 ``/dashboard`` 对同一个用户必须说同一件事。

实测现象（复现 2/2，两个不同付费 seed 均如此，同一分钟内）：

    /dashboard ：「PRO · 拼车 · 月卡」「服务正常」「有效期至 2026-10-14 · 剩 30 天」
    /account   ：「档位 | 免费」「额度 | 18 / 50」

根因是两条取数路径：Dashboard 从**订单**推导（``entitlements.effective_tier_for_email``
与 ``_user_subscriptions``），``/account`` 读 ``user_auth.tier_id`` —— 而那一列从来
没有人写过：注册走 ``store.create_user_with_trial``，它的 INSERT 不含该列；支付也不
回写（订单才是唯一真相源）。``normalize_tier_id(None)`` 于是把**每一个**用户都回落成
free，付费用户也不例外。

额度那一行是同一类错误的第二个面：分子 ``user_usage_total(seed, "free")`` 是近 24
小时的请求数（与买没买无关），分母是**免费档**的 50 次/日；而付费档在
``utils.tiers.enforce_tier`` 里按有效期放行、不按次数计费。两个数都不是用户实际买到的
东西，所以现在按权益性质给一句话：付费=有效期内不限次，试用=剩余次数，两者都没有=—。

本文件固定：档位以订单为准、额度与权益同源、故障时不编造。
"""
import re
import time
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from fastapi.testclient import TestClient

from gateway import saas, user
from utils import configs, entitlements, store
from utils.store import StoreError

TEMPLATES_DIR = Path(__file__).resolve().parents[1] / "templates"

_EMAIL = "buyer@example.com"
_SEED = "seed-b10-0001"
_PLAN = "plus-shared-1m"      # 「Plus · 拼车 · 月卡」—— B10 实测里 Dashboard 显示的那一档
_NOW = int(time.time())

# 额度那一行的值。断言必须落在这一行上：整页里 "50" 到处都是（"font-weight:500"），
# 整页搜字符串既会漏判也会误判。
_QUOTA_ROW_RE = re.compile(r'<span class="k">额度</span>\s*<span class="v">(.*?)</span>', re.S)
_TIER_ROW_RE = re.compile(r'<span class="k">档位</span>.*?<span class="tag">(.*?)</span>', re.S)


def _quota(text: str) -> str:
    m = _QUOTA_ROW_RE.search(text)
    assert m, "页面上没有额度行"
    return " ".join(m.group(1).split())


def _tier(text: str) -> str:
    m = _TIER_ROW_RE.search(text)
    assert m, "页面上没有档位行"
    return m.group(1).strip()


@pytest.fixture(autouse=True)
def _templates_resolve_to_the_repo(monkeypatch):
    from app import templates
    monkeypatch.setattr(templates.env.loader, "searchpath", [str(TEMPLATES_DIR)])
    templates.env.cache.clear()


def _make_user(email=_EMAIL, seed=_SEED, status="active", tier_total=3):
    store.create_user_with_trial(
        email, password_hash="synthetic", seed=seed, status=status,
        trial_tier="plus", trial_total=tier_total,
    )


def _make_paid_order(order_id="ord_b10", *, email=_EMAIL, plan=_PLAN, days=30):
    """已支付且未过期的订单 —— 权益层的唯一真相源。"""
    store.create_order(order_id, email, plan, "99", status="paid",
                       payment_provider="epay", payment_method="alipay", currency="CNY")
    with store._connect() as conn:
        conn.execute("UPDATE orders SET expires_at=? WHERE order_id=?", (_NOW + days * 86400, order_id))
    return store.get_order(order_id, strict=True)


def _mount():
    api = FastAPI()
    api.add_api_route("/account", user.account_page, methods=["GET"], response_class=HTMLResponse)
    api.add_api_route("/dashboard", saas.dashboard_page, methods=["GET"], response_class=HTMLResponse)
    return api


@pytest.fixture
def signed_in(db):
    def _build(email=_EMAIL):
        _make_user(email)
        c = TestClient(_mount())
        c.cookies.set(configs.user_session_cookie, user._issue_session(email))
        return c
    return _build


# ------------------------------------------------- 付费用户：两页必须一致

def test_a_paid_user_sees_their_real_tier_on_the_account_page(signed_in):
    """缺陷的核心断言：付费用户的 /account 必须显示真实档位，不能是「免费」。"""
    client = signed_in()
    _make_paid_order()

    page = client.get("/account")

    assert page.status_code == 200
    assert "免费" not in page.text
    assert _tier(page.text) == "Plus"
    assert entitlements.effective_tier_for_email(_EMAIL) == "plus"


def test_the_account_page_agrees_with_the_dashboard_on_the_same_user(signed_in):
    """同一分钟内两页说同一件事 —— 这就是 B10 的验收线。

    Dashboard 的档位来自订单卡片（``_user_subscriptions``），/account 的来自
    ``effective_tier_for_email``。两者都从订单推导，冲突就无处可生。
    """
    client = signed_in()
    _make_paid_order()

    account, dashboard = client.get("/account").text, client.get("/dashboard").text

    # Dashboard 与账户页都应沿用当前商品标签；月卡的 canonical 文案是「1个月」。
    assert "拼车" in dashboard and ("1 个月" in dashboard or "1个月" in dashboard)
    assert "免费" not in account, "Dashboard 说付费，/account 不能说免费"
    assert _tier(account) == "Plus"
    assert entitlements.effective_tier_for_email(_EMAIL) == "plus"


def test_a_pro_user_is_not_reported_as_plus_or_free(signed_in):
    """高档次不能被压平：Pro 用户的 /account 必须显示 Pro。"""
    client = signed_in(email="pro@example.com")
    store.create_order("ord_pro", "pro@example.com", "pro-solo-1m", "199", status="paid",
                       payment_provider="epay", payment_method="alipay", currency="CNY")
    with store._connect() as conn:
        conn.execute("UPDATE orders SET expires_at=? WHERE order_id='ord_pro'", (_NOW + 30 * 86400,))

    text = client.get("/account").text

    assert _tier(text) == "Pro"
    assert "免费" not in text
    assert entitlements.effective_tier_for_email("pro@example.com") == "pro"


def test_the_account_page_follows_the_orders_not_the_dead_tier_column(signed_in):
    """直接对根因下断言：``user_auth.tier_id`` 说什么都不算数。

    把那一列手工写成 ``free``（这正是「注册时写死」的形状），付费用户的档位仍须是
    Plus；反过来把它写成 ``pro`` 而订单已经过期，也不能凭空得到 Pro。
    """
    client = signed_in()
    _make_paid_order()
    store.upsert_user_auth(_EMAIL, tier_id="free")

    assert _tier(client.get("/account").text) == "Plus"

    # 反向：库里写着 pro、订单已过期 —— 不能凭这一列发 Pro
    store.upsert_user_auth(_EMAIL, tier_id="pro")
    with store._connect() as conn:
        conn.execute("UPDATE orders SET expires_at=? WHERE order_id='ord_b10'", (_NOW - 86400,))

    text = client.get("/account").text
    assert "Pro" not in _tier(text)
    assert _tier(text) == "无有效套餐"


# --------------------------------------------------------- 额度与权益同源

def test_a_paid_users_quota_row_is_not_the_free_daily_limit(signed_in):
    """付费用户的额度行不能说「50」—— 那是免费档的日额度，付费档不按次数计费。"""
    client = signed_in()
    _make_paid_order()

    text = client.get("/account").text

    assert _quota(text) == "有效期内不限次"
    # 分母不再出现：这一行曾经渲染成「18 / 50」那种免费档形状
    assert "/" not in _quota(text)


def test_a_trial_user_sees_the_trial_balance_rather_than_a_tier_quota(signed_in):
    """没买过但有注册试用：档位是 Plus（试用给的），额度是那三次，不是 50/日。"""
    client = signed_in()

    text = client.get("/account").text

    assert entitlements.effective_tier_for_email(_EMAIL) == "plus"
    assert _quota(text) == "试用剩余 3 次（共 3 次）"


def test_a_user_with_no_entitlement_is_told_so_instead_of_being_called_free(signed_in):
    """买过但已到期：页面既不能说「免费」（不是商品），也不能说「不限次」。"""
    client = signed_in()
    _make_paid_order(days=-1)   # 已过期的已支付订单

    text = client.get("/account").text

    assert entitlements.effective_tier_for_email(_EMAIL) == ""
    assert _tier(text) == "无有效套餐"
    assert _quota(text) == "—"


def test_an_unknown_tier_does_not_get_invented(signed_in, monkeypatch):
    """权益查不出来时页面照常开，但档位一行如实说查不到 —— 不编一个字。"""
    client = signed_in()
    _make_paid_order()

    def unavailable(*a, **kw):
        raise StoreError("entitlement lookup unavailable")

    monkeypatch.setattr(entitlements, "effective_tier_for_email", unavailable)
    page = client.get("/account")

    assert page.status_code == 200
    assert _tier(page.text) == "暂时无法查询"
    assert _quota(page.text) == "—"


def test_the_account_page_still_renders_seed_and_signout_for_a_paid_user(signed_in):
    """反向确认：改档位没有把页面改残（入口与退出表单都还在）。"""
    client = signed_in()
    _make_paid_order()

    text = client.get("/account").text

    assert f'/?token={_SEED}' in text
    assert 'action="/signout"' in text
    assert "csrf_token" in text
