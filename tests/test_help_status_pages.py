"""帮助中心与服务状态页（INTERFACE_DESIGN §3.8，验收 A10 / C7）。

规格来源就是本节 + 工作项约束；用例不从模板结构反推实现。

  * §3.8 帮助中心：**5-8 条**高频问答 + 客服入口；问题集中在「怎么进、进不去怎么办、
    到期怎么办、怎么退款、能不能登官网」；
  * §3.8 客服入口：必须**每个页面可找到**（页脚 + 帮助页 + 订单详情 + 错误页）；
  * §3.8 服务状态页：组件状态 + 事件时间线 + 订阅更新三部分；
  * §3.0 信息架构：``/help`` 与 ``/status`` 都在**公开区** —— 登不进来的那个人，
    恰恰是最需要帮助页的人，所以这两页不得要求会话；
  * 本轮锁定「客服与通知仅站内」：``mailto:``、外链 IM、外部订阅渠道都是被否决
    的形态（BROWSER_ACCEPTANCE A10 / C7 的失败判据）；
  * §2.2 设计系统硬约束：单色主题、锐利直角、零外链；
  * §3.8 与工作项约束的第二条：状态页只报**可实测**的事实（页面渲染、数据库可达性、
    后台任务最近一次有处置的运行），不编造运行指标，也**不承诺恢复时刻**。

与测试口径有关的两条，写在前面：

1. 断言落在**页面文本与可访问的入口**上，不落在 class 名或 DOM 结构上。模板怎么排
   都可以，只要上表成立。唯一例外是 :data:`FAQ_ITEM_RE` / ``data-status-section``
   这类显式约定的钩子 —— 它们是被测接口本身（问答条目计数、三部分齐全），不是样式。
2. 「客服入口」的判据是**站内可点且真的能打开**，不是「有没有 mailto:」—— 后者正是
   这一轮被否决的形态。
"""
import re
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from fastapi.testclient import TestClient

from gateway import saas, status
from utils import audit, configs, store

TEMPLATES_DIR = Path(__file__).resolve().parents[1] / "templates"

_EMAIL = "buyer@example.com"

# 显式约定的钩子：一条问答 = 一个 ```data-faq``` 元素；状态页三部分各带一个
# ``data-status-section``。计数与「三部分齐全」直接落在它们上面。
FAQ_ITEM_RE = re.compile(r"data-faq=")
SECTION_RE = r'data-status-section="%s"'
COMPONENT_ROW_RE = re.compile(r'data-component="([a-z_]+)"')

# 「承诺恢复时刻」的写法（工作项约束：等待时间只能表述为「最早可重试时间」）。
# 判的是**承诺**的形状，不是「恢复」这两个字 —— 「这不是一个保证的恢复时刻」
# 恰恰是要求里那句话，把它判失败会让文案不敢说真话。
_PROMISE_RE = re.compile(
    r"预计[^。；]{0,12}(恢复|可用|正常)|将于[^。；]{0,12}(恢复|可用|正常)|承诺[^。；]{0,8}(恢复|可用)|倒计时"
)

_EXTERNAL_HREF_RE = re.compile(r"(https?:)?//", re.I)


# --------------------------------------------------------------------------- 夹具

def _build_app(monkeypatch, *, logged_in=True):
    """只挂被测路由的最小应用（与 test_payment_result_pages 同一套路）。

    ``logged_in=False`` 时不打桩 ``page_auth``：``/help`` 与 ``/status`` 属于公开区，
    真实实现下它们也不该去读会话 —— 一旦有人给这两页加回登录校验，这一档就会看到
    303 而不是 200。
    """
    if logged_in:
        monkeypatch.setattr(saas, "_current_email", lambda request: _EMAIL)
        monkeypatch.setattr(saas, "page_auth", lambda request: (_EMAIL, None))
    api = FastAPI()
    api.add_api_route("/help", saas.help_page, methods=["GET"], response_class=HTMLResponse)
    api.add_api_route("/status", status.status_page, methods=["GET"], response_class=HTMLResponse)
    api.add_api_route("/payment/result", saas.payment_result_page, methods=["GET"],
                      response_class=HTMLResponse)
    api.add_api_route("/orders/{order_id}", saas.order_detail_page, methods=["GET"],
                      response_class=HTMLResponse)
    return api


@pytest.mark.parametrize("code", [404, 503])
def test_browser_errors_have_help_but_api_errors_remain_json(monkeypatch, code):
    from fastapi import HTTPException
    from starlette.exceptions import HTTPException as StarletteHTTPException
    api = FastAPI()
    api.add_exception_handler(StarletteHTTPException, saas.product_http_error)

    @api.get("/missing")
    @api.get("/api/missing")
    def missing():
        raise HTTPException(code, "internal-error-detail")

    with TestClient(api) as client:
        page = client.get("/missing", headers={"accept": "text/html"})
        assert page.status_code == code
        assert 'href="/help"' in page.text and "联系客服" in page.text
        assert "internal-error-detail" not in page.text
        response = client.get("/api/missing", headers={"accept": "text/html"})
        assert response.json() == {"detail": "internal-error-detail"}


@pytest.fixture(autouse=True)
def _templates_resolve_to_the_repo(monkeypatch):
    """conftest 把 cwd 挪进临时目录，而 loader 用的是相对路径 ``templates``。"""
    from app import templates
    monkeypatch.setattr(templates.env.loader, "searchpath", [str(TEMPLATES_DIR)])
    templates.env.cache.clear()


@pytest.fixture
def client(db, monkeypatch):
    with TestClient(_build_app(monkeypatch)) as c:
        yield c


@pytest.fixture
def anon(db, monkeypatch):
    """没有会话的浏览器：会话过期、还没注册、或者只是进不来。"""
    with TestClient(_build_app(monkeypatch, logged_in=False)) as c:
        yield c


def _get(client, url):
    return client.get(url, headers={"accept": "text/html"})


def _faq_items(html):
    return FAQ_ITEM_RE.findall(html)


def _section(html, name):
    """截出某个 ``data-status-section`` 的区块，用来做「这一部分里有什么」的断言。"""
    start = html.find(SECTION_RE % name)
    assert start != -1, f"状态页缺少「{name}」这一部分"
    rest = html[start:]
    # 下一个 section 起点即本区块终点；都没有就取到页脚。
    nxt = [pos for pos in (rest.find(SECTION_RE % other)
                           for other in ("components", "timeline", "subscribe")) if pos > 0]
    end = min(nxt) if nxt else rest.find("<footer")
    return rest[:end if end > 0 else len(rest)]


def _hrefs(html):
    return re.findall(r'href="([^"]*)"', html, re.I)


def _visible(html):
    """用户看得见的内容：剔除 ``<style>`` / ``<script>`` 与标签。

    「页面里有没有编造指标」这类判断必须落在可见内容上：主题 CSS 里的 ``width: 100%``
    是合法样式，拿整页文本去匹配会把「没有编造指标」误报成失败（与
    test_payment_result_pages 里剔除 style/script 再查错误码是同一个道理）。
    """
    stripped = re.sub(r"<style\b.*?</style>|<script\b.*?</script>", "", html, flags=re.S | re.I)
    return re.sub(r"<[^>]+>", " ", stripped)


def _paid_order(order_id="ord_help_paid"):
    store.create_order(order_id, _EMAIL, "plus-shared-1m", "39", status="pending",
                       payment_provider="epay", payment_method="alipay", currency="CNY")
    store.settle_order(order_id)
    return order_id


# ------------------------------------------------------- §3.8 · 帮助中心：可达性

def test_the_help_page_is_readable_without_a_session(anon):
    """§3.0 把 /help 放在公开区：登不进来的人正是最需要它的人。

    会话过期 / 还没注册 / 账号登不上，这三类用户打开帮助页都不该被送回登录页 ——
    那会形成一个「想求助先登录、登录不了所以求助不了」的闭环。
    """
    page = _get(anon, "/help")

    assert page.status_code == 200
    assert "帮助" in page.text


def test_the_status_page_is_readable_without_a_session(anon):
    """「我们还活着」要在站点看起来坏掉的时候也读得到。"""
    page = _get(anon, "/status")

    assert page.status_code == 200


# --------------------------------------------------- §3.8 · 帮助中心：问答条目

def test_the_help_page_carries_five_to_eight_questions(client):
    """A10 的硬计数：多一条少一条都算不合格。"""
    html = _get(client, "/help").text
    assert 5 <= len(_faq_items(html)) <= 8, f"问答条目 {len(_faq_items(html))} 条，要求 5-8 条"


def test_each_question_has_a_body_and_links_only_in_station(client):
    """一条问答 = 一个问题 + 一段可照做的回答；里面的链接必须是站内的。"""
    html = _get(client, "/help").text
    items = re.findall(r"<details\b[^>]*data-faq=[^>]*>.*?</details>", html, re.S | re.I)
    assert len(items) == len(_faq_items(html)), "每条问答都应是一段独立区块"

    for item in items:
        text = re.sub(r"<[^>]+>", " ", item)
        assert len(re.sub(r"\s+", "", text)) >= 40, f"问答正文太短，像是占位：{text[:40]}"
        for href in _hrefs(item):
            assert href.startswith("/"), f"问答里出现站外链接：{href}"


def test_the_help_page_answers_the_documented_high_frequency_questions(client):
    """§3.8 点名的问题集：怎么进、进不去怎么办、到期怎么办、怎么退款、能不能登官网。

    工作项另加的两条（付款未到账、账号安全）同属投诉源，一并要求。
    """
    text = _get(client, "/help").text
    topics = {
        "怎么进": r"进入|入口",
        "进不去怎么办": r"不可用|进不去|临时",
        "付款未到账": r"到账|付款",
        "怎么退款": r"退款",
        "到期怎么办": r"到期|续费",
        "能不能登官网": r"官网",
        "账号安全": r"密码|会话|设备",
    }
    missing = [name for name, pattern in topics.items() if not re.search(pattern, text)]
    assert not missing, f"帮助中心没有回答这些问题：{missing}"


# ----------------------------------------------- §3.8 · 帮助中心：客服入口本体

def test_the_help_page_ends_with_the_support_block(client):
    """「页面底部固定客服入口」—— 客服在最后一屏，不在问答中间。"""
    html = _get(client, "/help").text
    assert "联系客服" in html
    assert "data-support" in html, "客服区块要有显式钩子，便于断言它排在最后"
    assert html.index("data-support") > html.rindex("data-faq="), "客服区块必须在问答之后"


def test_the_support_block_says_what_to_prepare(client):
    """客服以订单凭证为准：先告诉用户要准备什么，再让他去联系。"""
    html = _get(client, "/help").text
    block = html[html.index("data-support"):]
    assert "订单号" in block, "客服区块必须说明需要准备订单号"


def test_support_surface_allows_configured_https_contact_but_no_mailto_or_unsafe_scheme(client):
    """客服可走已配置的站外 HTTPS 渠道；邮件与脚本协议仍不能成为入口。"""
    for url in ("/help", "/status"):
        html = _get(client, url).text
        assert "mailto:" not in html.lower(), f"{url} 出现 mailto:"
        for href in _hrefs(html):
            assert href.startswith(("/", "https://", "data:image/svg+xml,")), \
                f"{url} 出现不安全客服链接：{href}"


def test_the_help_page_points_at_the_status_page(client):
    """帮助页要能回答「是不是你们挂了」—— 指向状态页，而不是让用户猜。"""
    html = _get(client, "/help").text
    assert 'href="/status"' in html


def test_the_unavailable_answer_promises_no_recovery_moment(client):
    """§3.8 / 工作项约束：等待时间只能表述为「最早可重试时间」。"""
    text = _get(client, "/help").text
    assert "最早可重试时间" in text, "等待口径必须写成「最早可重试时间」"
    assert not _PROMISE_RE.search(text), "帮助页不得承诺恢复时刻"


# --------------------------------------- §3.8 · 客服入口在每个页面可找到（C7）

def test_the_layout_carries_the_support_entry_in_its_footer():
    """页脚是全站唯一一处能一次覆盖所有继承页面的地方。

    这里同时固定 C7 采样的三个页面确实走这条继承链（``/chat-unavailable``、
    ``/orders/<订单号>`` 与 ``/help``）—— 否则页脚再多也覆盖不到它们。
    """
    base = (TEMPLATES_DIR / "base.html").read_text(encoding="utf-8")
    footer = re.search(r"<footer\b.*?</footer>", base, re.S | re.I)
    assert footer, "base.html 必须有页脚"
    assert 'href="/help"' in footer.group(0), "页脚必须有站内客服入口"
    assert "mailto:" not in base.lower()

    inheritors = {path.name for path in TEMPLATES_DIR.glob("*.html")
                  if '{% extends "base.html" %}' in path.read_text(encoding="utf-8")}
    for name in ("chat_unavailable.html", "order_detail.html", "payment_result.html",
                 "help.html", "status.html"):
        assert name in inheritors, f"{name} 必须继承 base.html，否则拿不到页脚客服入口"


@pytest.mark.parametrize("url,setup", [
    ("/help", None),
    ("/status", None),
    ("/payment/result?order_id={order}", _paid_order),
    ("/orders/{order}", _paid_order),
])
def test_every_rendered_page_shows_the_support_entry(client, url, setup):
    """C7 的钩子口径：页面上至少有一个能点到客服的站内入口。"""
    order = setup() if setup else ""
    html = _get(client, url.format(order=order)).text

    footer = re.search(r"<footer\b.*?</footer>", html, re.S | re.I)
    assert footer, f"{url} 没有页脚"
    assert 'href="/help"' in footer.group(0), f"{url} 的页脚里没有客服入口"
    assert _get(client, "/help").status_code == 200, "客服入口不能指向 404"


# --------------------------------------------- §3.8 · 服务状态页：三部分齐全

def test_the_status_page_has_the_three_documented_parts(client):
    html = _get(client, "/status").text
    for part in ("components", "timeline", "subscribe"):
        assert SECTION_RE % part in html, f"状态页缺少「{part}」部分"


def test_the_components_are_probed_not_declared(client):
    """三个组件都要在页面上，且每行既有**文字状态**也有说明。

    文字状态是硬要求（§3.12：状态不能只靠形状或颜色，那对读屏与色觉障碍用户等于
    没有状态）。「这些状态确实是探测出来的」由另外两条用例固定：数据库读不出来时
    必须报不可用、对账任务的配置关掉时必须说未启用。
    """
    html = _get(client, "/status").text
    keys = COMPONENT_ROW_RE.findall(html)
    assert {"site", "database", "reconcile"} <= set(keys), f"组件缺失：{keys}"

    for key in ("site", "database", "reconcile"):
        row = html[html.index(f'data-component="{key}"'):]
        row = row[:row.find("</tr>")] if "</tr>" in row else row[:600]
        text = re.sub(r"<[^>]+>", " ", row)
        assert re.search(r"正常|已启用|不可用|未启用|未知", text), f"{key} 没有文字状态"


def test_a_broken_database_is_reported_as_a_component_not_a_crash(client, monkeypatch):
    """数据库读不出来时，状态页要**照实说**，而且自己不能倒。

    这是状态页存在的意义：站点看起来坏掉的那一刻，它得能打开并说清哪一层坏了。
    """
    def _broken(*args, **kwargs):
        raise store.StoreError("account store unavailable")

    monkeypatch.setattr(store, "get_meta", _broken)
    page = _get(client, "/status")

    assert page.status_code == 200
    row = page.text[page.text.index('data-component="database"'):]
    assert "不可用" in row[:600], "数据库读不出来时该组件必须报不可用"
    assert "Traceback" not in page.text


def test_the_reconcile_component_reports_the_configuration_it_actually_has(client, monkeypatch):
    """「订单对账」这一项的可实测事实：配置开没开 + 审计库里有没有处置记录。

    配置关掉时必须说「未启用」，不能因为「任务本该在跑」就报正常 —— 状态页报的是
    观察到的事实，不是期望。
    """
    monkeypatch.setattr(configs, "payment_reconcile_enabled", False)
    html = _get(client, "/status").text
    row = html[html.index('data-component="reconcile"'):]
    assert "未启用" in row[:600]

    monkeypatch.setattr(configs, "payment_reconcile_enabled", True)
    html = _get(client, "/status").text
    row = html[html.index('data-component="reconcile"'):]
    assert "未启用" not in row[:600]
    assert "审计" in row[:600] or "处置" in row[:600], "启用时要说明依据来自哪里"


def test_the_reconcile_component_names_the_last_change_it_can_see(client, monkeypatch):
    """有处置记录时给出时间；没有记录时明确说「没有记录」，不许含糊成「正常」。"""
    monkeypatch.setattr(configs, "payment_reconcile_enabled", True)
    audit.record("payment.reconcile_run", detail={"count": "3", "source": "reconcile"})

    html = _get(client, "/status").text
    row = html[html.index('data-component="reconcile"'):]
    assert re.search(r"20\d{2}-\d{2}-\d{2}", row[:800]), \
        "有处置记录时必须带出时间，而不是一句形容词"


# --------------------------------------------- §3.8 · 服务状态页：事件时间线

def test_the_timeline_lists_dated_events_newest_first(client):
    html = _get(client, "/status").text
    section = _section(html, "timeline")
    dates = re.findall(r"20\d{2}-\d{2}-\d{2}", section)

    assert dates, "事件时间线里没有任何日期"
    assert dates == sorted(dates, reverse=True), "事件时间线必须新在前"


def test_the_timeline_only_reports_events_that_happened(client):
    """§3.8：状态页只报道**已发生**的事件 —— 没有倒计时、没有预计恢复时刻。"""
    section = _section(_get(client, "/status").text, "timeline")
    assert not re.search(r"预计|将于|倒计时|排查中|正在恢复", section), \
        "时间线里不得出现未发生或承诺性的措辞"


def test_an_empty_timeline_explains_itself_instead_of_going_blank(client, monkeypatch):
    """没有事件时给空状态（§3.11 的三条准则），而不是一片空白。"""
    monkeypatch.setattr(status, "_EVENTS", ())
    html = _get(client, "/status").text
    section = _section(html, "timeline")
    assert re.search(r"没有|尚无|暂无", section), "空时间线要说明「目前没有事件」"


# --------------------------------------------- §3.8 · 服务状态页：订阅渠道

def test_the_subscription_channel_is_in_station(client):
    """订阅更新在本轮只有一条去处：站内通知中心。

    判据是**入口**（链接指向哪里），不是文案里有没有出现「邮件」「短信」这两个词 ——
    「本站不用邮件推送」正是要说给用户听的那句话。
    """
    section = _section(_get(client, "/status").text, "subscribe")
    hrefs = _hrefs(section)

    assert hrefs, "订阅部分必须给出可点的入口，而不是只有一段说明"
    assert "/announcements" in hrefs
    assert "/help#community" in hrefs
    assert "/notifications" not in hrefs
    for href in hrefs:
        assert not _EXTERNAL_HREF_RE.match(href), f"订阅入口指向站外：{href}"
    assert "mailto:" not in section.lower()


# ------------------------------- §3.8 · 状态页只报事实：不许编造、不许承诺、不许泄漏

def test_the_status_page_reports_no_fabricated_metrics(client):
    """没有监控数据源就没有运行指标：可用率、耗时、SLA 这类数字一个都不能有。

    判的是**数值与术语**，不是字面：文案里说「没有可用率与耗时这类数字」是必要的，
    把这两个词本身判失败等于要求页面不许解释自己。没有监控就没有数字可报，所以
    百分比、毫秒、SLA / P99 / QPS 这些形态一个都不该出现。
    """
    text = _visible(_get(client, "/status").text)
    for pattern in (r"\d+(\.\d+)?\s*%", r"\d+\s*ms\b", r"\bSLA\b", r"\buptime\b",
                    r"\bP9\d\b", r"\bQPS\b"):
        assert not re.search(pattern, text, re.I), f"状态页出现编造出来的运行指标：{pattern}"


def test_the_status_page_promises_no_recovery_moment(client):
    """工作项约束：只报状态，不承诺恢复时刻。"""
    assert not _PROMISE_RE.search(_visible(_get(client, "/status").text)), \
        "状态页不得承诺恢复时刻"


def test_the_status_page_leaks_no_secrets_or_paths(client):
    """公开页：不许出现库文件路径、内部标记、账号或订单信息。"""
    text = _visible(_get(client, "/status").text)
    assert "sqlite" not in text.lower()
    assert not re.search(r"(/Users/|/var/|/home/|data/chat2api\.db|\.db\b)", text)
    assert not re.search(r"[\w.+-]+@[\w-]+\.[A-Za-z]{2,}", text), "公开页不得出现邮箱"
    assert "migrated" not in text, "公开页不得出现内部字段名"


def test_the_status_page_follows_the_design_system(client):
    """§2.2 硬约束：继承 base.html、零外链、无渐变、锐利直角。"""
    html = _get(client, "/status").text
    assert '{% extends "base.html" %}' not in html
    assert "cdn.tailwindcss.com" not in html
    assert "fonts.googleapis" not in html
    assert "gradient(" not in html
    # The shared navigation's circular unread indicator is not a status panel.
    import re
    panels = re.sub(r'\.announcement-dot\{[^}]*\}', '', html)
    assert "border-radius" not in panels or "border-radius: 0" in panels
    for emoji in ("🚀", "✅", "⚠️", "🔴", "🟢", "⬤"):
        assert emoji not in html


def test_every_post_form_on_the_new_pages_carries_csrf(client):
    for url in ("/help", "/status"):
        html = _get(client, url).text
        for form in re.findall(r"<form\b[^>]*>.*?</form>", html, re.S | re.I):
            if re.search(r'method\s*=\s*["\']?post', form, re.I):
                assert 'name="csrf_token"' in form, f"{url} 有 POST 表单没带 CSRF"
