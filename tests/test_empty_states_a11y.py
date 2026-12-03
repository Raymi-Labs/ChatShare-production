"""空状态 / 首次引导 / 移动端与无障碍底线（W5-F）。

规格来源只有设计文档与验收文档，用例不从模板反推：

  * ``INTERFACE_DESIGN.md`` §3.11：三类空状态必须有（从未购买 → 引导去超市；
    使用记录为空 → 说明何时会有数据；查询失败 → 明确告知是故障而非「没有数据」）；
    首次引导放在首次会话内的提示里、3 步以内、不做独立引导页；
  * §3.2：Dashboard 的空状态含「从未购买」与「数据库故障」两态，故障必须明确告知；
  * §3.12：6 条链路手机可用、触控目标 ≥44px、正文对比度 4.5:1、键盘可达且焦点可见、
    状态用文字而非仅靠颜色；
  * §2.2：零外链、无渐变、锐利直角、无字符图标；
  * ``BROWSER_ACCEPTANCE.md`` A11（空状态）与 C 组工程约束。

判据落在**页面文本、可点入口与声明式 CSS**上，不绑定 DOM 结构。两处例外都有明确
理由：引导那一段要数步骤条数（≤3 步），用 ``[data-first-run-guide]`` 圈定计数范围；
触控尺寸在没有浏览器的 pytest 里只能读声明（``min-height: 44px``），所以用一个小
CSS 规则扫描器读「页面是否**声明**了这个下界」——渲染后的真实高度由
``BROWSER_ACCEPTANCE.md`` 的浏览器验收负责。

文件末尾两条「查询失败」用例曾以 ``xfail`` 记录一个真实缺口：``/usage`` 与 ``/wallet``
走非 strict 读，DAO 把读库失败吞成空列表，页面把故障渲染成「你还没有记录」。缺口已补
（路由层 ``strict=True`` 读 + ``StoreError`` 时渲染故障态并返回 503），``xfail`` 标记
已撤——留着它会让这两条断言在实现坏掉时也不变红，那是把一个真缺陷变成永久盲区。
"""
import re
import time
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from fastapi.testclient import TestClient

from gateway import saas, website_assets
from gateway import usage_details as usage_details_page
from gateway import user
from utils import plans, store

TEMPLATES_DIR = Path(__file__).resolve().parents[1] / "templates"

_EMAIL = "newcomer@example.com"
_PW = "pbkdf2_sha256$1$00$00"
_SEED = "seed-empty-states"

NOW = int(time.time())
DAY = 86400


# --------------------------------------------------------------------------- 夹具

def _build_client(monkeypatch, email=_EMAIL):
    """只挂被测路由的最小应用（与 test_subscriptions_page 同一套路）。

    用 ``app.templates`` 这个对象本身，所以线上那套 CSRF 注入 / 模板全局函数在这里
    同样成立——断言的是线上会跑的那条渲染路径。登录态在 ``page_auth`` 这一层给。
    """
    monkeypatch.setattr(saas, "page_auth", lambda request: (email, None))
    monkeypatch.setattr(usage_details_page, "page_auth", lambda request: (email, None))
    api = FastAPI()
    # Include registered public script routes: page behavior may be externalized.
    from app import app as website_app
    api.router.routes.extend(route for route in website_app.routes
        if getattr(route, "path", "").startswith("/website-assets/")
        and getattr(route, "path", "").endswith(".js"))
    api.add_api_route("/website-assets/theme-{version}.css", website_assets.website_theme,
                      methods=["GET"])
    api.add_api_route("/dashboard", saas.dashboard_page, methods=["GET"],
                      response_class=HTMLResponse)
    api.add_api_route("/usage", saas.usage_page, methods=["GET"], response_class=HTMLResponse)
    api.add_api_route("/wallet", saas.wallet_page, methods=["GET"], response_class=HTMLResponse)
    api.add_api_route("/store", saas.store_page, methods=["GET"], response_class=HTMLResponse)
    api.add_api_route("/help", saas.help_page, methods=["GET"], response_class=HTMLResponse)
    # 登录 / 注册不在本工作项的文件范围内，但它们的页面同样是布局基类的继承者：
    # 「手机可用」这条要连着验，否则六条链路里有两条的底线没人看。
    api.add_api_route("/signin", user.signin_page, methods=["GET"], response_class=HTMLResponse)
    api.add_api_route("/register", user.register_page, methods=["GET"],
                      response_class=HTMLResponse)
    return api


@pytest.fixture(autouse=True)
def _templates_resolve_to_the_repo(monkeypatch):
    """conftest 把 cwd 挪进临时目录，而 loader 用的是相对路径 ``templates``。"""
    from app import templates
    monkeypatch.setattr(templates.env.loader, "searchpath", [str(TEMPLATES_DIR)])
    templates.env.cache.clear()


@pytest.fixture
def client(db, monkeypatch):
    with TestClient(_build_client(monkeypatch)) as c:
        yield c


def _user(db, email=_EMAIL, seed=_SEED):
    db.upsert_user_auth(email, password_hash=_PW, seed=seed, status="active")


def _paid(db, order_id, plan, *, start, expires, email=_EMAIL):
    """一行已支付订单，窗口已物化——与 ``store.settle_order`` 落库的形状一致。"""
    detail = plans.plan_detail(plan)
    amount = str(detail["price"]) if detail else "0"
    db.create_order(order_id, email, plan, amount, status="pending")
    with db._WRITE_LOCK, db._connect() as conn:
        conn.execute(
            "UPDATE orders SET status='paid', expires_at=?, created_at=?, updated_at=? "
            "WHERE order_id=?",
            (int(expires), int(start), int(NOW), order_id),
        )
    return order_id


def _active_sub(db, order_id="ord_active", plan="plus-shared-1m", email=_EMAIL):
    return _paid(db, order_id, plan, start=NOW - 10 * DAY, expires=NOW + 20 * DAY, email=email)


def _body(client, url):
    return client.get(url, headers={"accept": "text/html"})


def _text_without_scripts(html):
    """页面里用户看得见的那部分：剔除 <style>/<script>，避免 CSS/JS 里的字面量
    把「文案」的断言弄假。"""
    return re.sub(r"<style\b.*?</style>|<script\b.*?</script>", "", html, flags=re.S | re.I)


# --------------------------------------------------- 声明式 CSS 的小工具（触控/对比度）

_CSS_RULE_RE = re.compile(r"([^{}]+)\{([^{}]*)\}")


def _css(html, client):
    """Read inline and same-origin linked CSS in document cascade order.

    Fetch through the real asset handler: missing/wrong-version stylesheets must
    fail the test rather than silently losing their accessibility declarations.
    Comments are removed only after all sources have been assembled.
    """
    class Styles(HTMLParser):
        def __init__(self):
            super().__init__()
            self.parts = []
            self.in_style = False

        def handle_starttag(self, tag, attrs):
            attrs = dict(attrs)
            if tag == 'style':
                self.in_style = True
            if tag == 'link' and 'stylesheet' in attrs.get('rel', '').lower().split():
                href = attrs.get('href')
                assert href, 'Stylesheet link must have a URL'
                url = urlsplit(urljoin(str(client.base_url), href))
                origin = urlsplit(str(client.base_url))
                assert (url.scheme, url.netloc) == (origin.scheme, origin.netloc), \
                    'Website styles must be served from the same origin'
                response = client.get(url.geturl())
                assert response.status_code == 200, f'Stylesheet failed: {href}'
                assert response.headers['content-type'].startswith('text/css')
                self.parts.append(response.text)

        def handle_data(self, data):
            if self.in_style:
                self.parts.append(data)

        def handle_endtag(self, tag):
            if tag == 'style':
                self.in_style = False

    parser = Styles()
    parser.feed(html)
    parser.close()
    return re.sub(r"/\*.*?\*/", " ", "\n".join(parser.parts), flags=re.S)


def _declares(html, selector, prop, value, client):
    """页面 CSS 里是否存在一条命中 ``selector`` 且把 ``prop`` 设成 ``value`` 的规则。

    嵌套的 ``@media`` 会被展平（外层花括号不是合法选择器，正则自然跳过），所以
    「声明在下界里」与「声明在全局」都能被这条判据接受——两者都满足触控底线。
    """
    for selectors, body in _CSS_RULE_RE.findall(_css(html, client)):
        names = [s.strip() for s in selectors.split(",")]
        if selector in names and re.search(rf"{prop}\s*:\s*{value}\s*[;}}]", body):
            return True
    return False


# ============================================================ §3.11 · 从未购买

def test_a_never_purchased_dashboard_explains_the_state_instead_of_staying_blank(client, db):
    """A11-2/3：从未购买 → 空状态有解释，且给出指向超市的下一步。"""
    _user(db)

    page = _body(client, "/dashboard")

    assert page.status_code == 200
    visible = _text_without_scripts(page.text)
    assert "还没有套餐" in visible, "空状态必须说清现在的状态"
    assert 'href="/store"' in page.text, "空状态必须给出指向超市的入口"
    assert "口令" in visible, "解释要说明产品的进入方式，而不是只报一句「无数据」"
    assert "暂无数据" not in visible and "无数据" not in visible, \
        "契约里禁止的正是这种无信息的空态文案"


def test_the_dashboard_empty_state_leads_into_a_working_store(client, db):
    """A11-4：点该入口真的能进超市。"""
    _user(db)
    dashboard = _body(client, "/dashboard")
    links = re.findall(r'href="(/[^"]*)"', dashboard.text)
    assert "/store" in links, "前提：空状态里有超市入口"

    store_page = _body(client, "/store")

    assert store_page.status_code == 200
    assert "ChatGPT Plus / Pro 套餐价格" in store_page.text
    assert "data-axis" in store_page.text, "超市页的三列点选要在"


def test_a_registered_account_with_a_trial_grant_still_gets_a_store_entry(client, db):
    """A11 用的 F2 就是这个形状：注册即带试用额度（``store.create_user_with_trial``，
    见 ``gateway.user.register``）。

    所以「从未购买」在页面上落进的往往是**试用卡**而不是那张空态卡片。判据因此不能
    绑在某一处 DOM 上，而是「页面正文里有指向超市的入口」——取导航之外的正文来断言，
    因为导航条上的「选购套餐」在改造之前就已经存在，用它当判据等于什么都没验。
    """
    db.create_user_with_trial(_EMAIL, password_hash=_PW, seed=_SEED, status="active",
                              trial_tier="plus", trial_total=3)

    page = _body(client, "/dashboard")
    body = re.sub(r"<nav\b.*?</nav>", "", page.text, flags=re.S | re.I)

    assert page.status_code == 200
    assert 'href="/store' in body, "试用态也必须给出超市入口，不能只给「开始试用」"
    assert "data-first-run-guide" in page.text, "第一次进入仍要有 3 步引导"


def test_a_purchase_free_wallet_explains_both_empty_sections(client, db):
    """钱包有三块内容（套餐 / 兑换码 / 订单），每块都不能留空白。"""
    _user(db)

    page = _body(client, "/wallet")

    assert page.status_code == 200
    visible = _text_without_scripts(page.text)
    assert "还没有套餐" in visible
    assert "还没有订单" in visible, "订单区也要有自己的空态，不能只留一句「还没有订单」以外的空白"
    assert 'href="/store"' in page.text
    assert "继续支付" in visible, "订单空态要说明以后在这里能做什么（待支付可以接着付）"
    # §3.4 点名过这一处：兑换码「现在只有一句功能即将开放」。功能确实没开放，
    # 所以判据不是「有没有兑换表单」，而是「拿着兑换码的人知道去哪问」。
    redeem = page.text.split("兑换码")[-1].split("订单历史")[0]
    assert 'href="/help"' in redeem, "兑换码空态要给出站内客服，而不是只报一句「即将上线」"


def test_a_purchase_free_usage_page_says_why_there_is_nothing_to_count(client, db):
    """从未购买的使用记录页：说明「为什么现在是空的」+ 去超市。"""
    _user(db)

    page = _body(client, "/usage")

    assert page.status_code == 200
    visible = _text_without_scripts(page.text)
    assert "还没有符合条件的记录" in visible
    assert 'href="/store"' in page.text
    assert "会话数" not in visible, "空态下不该留下只有表头的空表"


# ==================================================== §3.11 · 记录为空（有套餐）

def test_an_active_subscription_without_records_says_when_data_will_appear(client, db):
    """A11-5：有套餐但还没用过 → 说明何时会有数据，并指向真正能产生数据的动作。"""
    _user(db)
    _active_sub(db)

    page = _body(client, "/usage")

    visible = _text_without_scripts(page.text)
    assert "开始聊天后会显示记录" in visible, "要说明数据从哪来（何时会有数据）"
    assert "去超市选购" not in visible, "已经有套餐的人不该被送去超市（那是另一种空态）"
    assert "/dashboard" in page.text, "下一步要落在能进入聊天的地方"
    assert "会话数" not in visible, "空态下不该渲染空表"


def test_an_empty_order_history_is_not_an_empty_blank(client, db):
    """订单为空要说明什么时候会有单，而不是一行字都没有。"""
    _user(db)

    page = _body(client, "/wallet")

    visible = _text_without_scripts(page.text)
    assert "还没有订单" in visible
    assert "下单" in visible or "购买" in visible, "空态要说明订单从哪来"


# ============================================================ §3.11 · 查询失败

def test_a_database_failure_is_reported_as_a_fault_not_as_a_missing_plan(client, db, monkeypatch):
    """§3.11 的第三类：故障必须说成故障。

    Dashboard 有现成的失败信号（``trials.trial_state(strict=True)`` 抛 ``StoreError``
    时页面拿到 ``trial_db_ok=False``），所以这一类在模板层就能说清——判据是
    「不得把读不到说成没有」，而不是某一句固定文案。

    故障的造法就是真实故障：连接层整个断掉。DAO 对**非** strict 读的吞异常行为
    （``list_orders`` 返回空列表）因此被如实复现——页面看到的正是线上那次故障会
    看到的东西，而不是一个被测试改过形状的假输入。
    """
    _user(db)
    _active_sub(db, order_id="ord_paid_before_outage")

    def _boom(*args, **kwargs):
        raise OSError("database is locked")

    monkeypatch.setattr(store, "_connect", _boom)

    page = _body(client, "/dashboard")

    visible = _text_without_scripts(page.text)
    assert "还没有套餐" not in visible, "故障态不得伪装成「从未购买」"
    assert "暂时读取失败" in visible or "暂时无法读取" in visible, "必须明确说是读不到"


def test_the_dashboard_fault_state_is_not_a_dead_end(client, db, monkeypatch):
    """故障态同样要给可点的下一步（刷新 + 客服），否则只剩一句报错。"""
    _user(db)

    def _boom(*args, **kwargs):
        raise OSError("database is locked")

    monkeypatch.setattr(store, "_connect", _boom)

    page = _body(client, "/dashboard")

    assert 'href="/help"' in page.text, "故障态的出口之一是站内客服"
    assert "刷新" in _text_without_scripts(page.text), "要给出重试动作"


# ====================================================== §3.11 · 首次会话内引导

def test_the_first_run_guide_has_at_most_three_steps(client, db):
    """§3.11：第一次进入需要 3 步以内说明，不做独立引导页。"""
    _user(db)

    page = _body(client, "/dashboard")
    guide = re.search(r'<details[^>]*data-first-run-guide[^>]*>(.*?)</details>',
                      page.text, re.S)
    assert guide, "首次进入要在页面内给出引导"

    steps = re.findall(r"<li\b", guide.group(1))
    assert len(steps) == 3, f"引导必须是 3 步以内，实际 {len(steps)} 步"


def test_the_first_run_guide_explains_the_unusual_entry_and_the_seat_semantics(client, db):
    """引导要讲清「点按钮直进」与「车位有并发语义」这两件非常规的事。"""
    _user(db)

    page = _body(client, "/dashboard")
    guide = re.search(r'<details[^>]*data-first-run-guide[^>]*>(.*?)</details>',
                      page.text, re.S).group(1)

    assert "口令" in guide, "要说明进入方式：点按钮直进，不记口令"
    assert "续费" in guide and "自动扣费" in guide, "要说明付费与到期规则"
    assert re.search(r"并发|排队|同时", guide), "拼车档的并发语义必须写出来"
    assert 'href="/store"' in guide, "第 1 步要能点进超市"


def test_a_paying_user_does_not_get_the_first_run_guide(client, db):
    """引导只属于「还没开始用的人」——已经在用的用户不该被教程占屏。"""
    _user(db)
    _active_sub(db)

    page = _body(client, "/dashboard")

    assert "data-first-run-guide" not in page.text


# ========================================== §3.12 · 键盘可达 / 状态不靠颜色

def test_keyboard_focus_is_visible_and_beats_the_themes_outline_reset(client, db):
    """§3.12：键盘可达且焦点可见。

    主题对输入框写了 ``outline: none``，焦点样式若在它之前声明就会被吃掉——
    所以判据不只是「存在 ``:focus-visible``」，还包括它在主题之后。
    """
    _user(db)

    page = _body(client, "/dashboard")

    css = _css(page.text, client)
    assert ":focus-visible" in css, "共享布局必须给键盘焦点一条可见样式"
    assert re.search(r":focus-visible[^{]*\{[^}]*outline\s*:\s*2px", css), \
        "焦点样式要是看得见的实线外框"
    assert css.index(":focus-visible") > css.index("outline: none"), \
        "焦点样式排在主题的 outline:none 之后才会生效"


def test_the_active_nav_item_is_exposed_to_assistive_tech(client, db):
    """§3.12：状态用文字而非仅靠颜色——导航的「当前页」不能只靠变黑。"""
    _user(db)

    page = _body(client, "/dashboard")
    current = re.search(r"<a\b[^>]*aria-current=[\"']page[\"'][^>]*>", page.text)

    assert current, "当前导航项要有 aria-current"
    assert 'href="/dashboard"' in current.group(0)


def test_the_store_option_state_is_not_conveyed_by_colour_alone(client, db):
    """§3.12 + §2.2：选中态不能只有「反白」这一个通道。

    三列点选共 7 个按钮（2 档位 × 2 密度 + 3 时长），默认每轴各有一个选中。
    """
    _user(db)

    page = _body(client, "/store")

    selects = re.findall(r'<select\b[^>]*data-axis=["\']([^"\']+)["\'][^>]*>', page.text)
    assert set(selects) == {"tier", "density", "duration"}, "三个选项轴必须是真实可操作的 select"
    assert page.text.count("aria-label=") >= 1 or page.text.count("<label") >= 3
    for axis in ("catalog-tier", "catalog-vehicle", "catalog-offer"):
        assert re.search(rf'<label[^>]+for=["\']{axis}["\']', page.text), \
            f"{axis} 要有可读的 label"
    # 点击后仍然同步：否则键盘/读屏用户看到的选中态会与画面不一致
    scripts = page.text
    for source in re.findall(r'<script\b[^>]*src=["\']([^"\']+)["\']', page.text):
        if source.startswith('/website-assets/'):
            asset = client.get(source)
            assert asset.status_code == 200, f'Page script must be loadable: {source}'
            scripts += asset.text
    assert re.search(r'addEventListener\(\s*["\']change["\']', scripts)


def test_the_store_hint_text_meets_the_contrast_floor(client, db):
    """§3.12：正文 4.5:1。``.opt`` 的右侧提示是价格信息（内容，不是装饰），
    主题给的 --gray-2 (#999) 只有 2.9:1，页面必须把它抬回 --gray。"""
    _user(db)

    page = _body(client, "/store")

    assert _declares(page.text, ".catalog-picker .hint", "color", r"var\(--gray\)", client), \
        "原生 select 旁的价格提示必须达到正文对比度"


# ======================================================== §3.12 · 触控 ≥44px

@pytest.mark.parametrize("url,selector", [
    ("/dashboard", ".btn"),             # 进入聊天 / 续费 / 客服
    ("/wallet", ".btn-sm"),             # 进入 / 续费
    ("/wallet", ".btn-ghost"),
    ("/store", ".catalog-picker select"), # 三列原生选择框
    ("/store", ".summary .btn"),        # 立即下单
])
def test_the_primary_actions_of_the_six_flows_are_touch_sized(client, db, url, selector):
    """§3.12：触控目标 ≥44px。判据是页面**声明**了这个下界（渲染高度归浏览器验收）。"""
    _user(db)
    _active_sub(db)

    page = _body(client, url)

    if url == "/store":
        assert re.search(r"\.catalog-picker\s+select\s*\{[^}]*min-height\s*:\s*(?:44|48)px", _css(page.text, client)), \
            f"{url} 的原生选择框要显式声明至少 44px 高度"
    else:
        assert _declares(page.text, selector, "min-height", "44px", client), \
            f"{url} 的 {selector} 要显式声明 min-height: 44px"


@pytest.mark.parametrize("selector", [".brand", ".nav-signout", ".site-foot-link"])
def test_the_shared_layout_keeps_its_navigation_touch_sized(client, db, selector):
    """六条链路都要经过顶部导航；窄屏下导航项与页脚客服入口同样 ≥44px。"""
    _user(db)

    page = _body(client, "/dashboard")

    assert _declares(page.text, selector, "min-height", "44px", client)


# ================================================ §3.12 · 六条链路的页面底线

@pytest.mark.parametrize("url", ["/dashboard", "/usage", "/wallet", "/store"])
def test_every_page_in_the_shared_layout_declares_a_viewport_and_a_narrow_breakpoint(
        client, db, url):
    """手机可用的最低条件：viewport 声明 + 至少一条窄屏规则（否则三列/多列表格
    在手机上就是把页面撑破）。"""
    _user(db)

    page = _body(client, url)

    assert "width=device-width" in page.text
    assert re.search(r"@media\s*\(max-width:\s*\d+px\)", _css(page.text, client)), \
        f"{url} 缺少窄屏断点"


def test_the_login_and_register_pages_have_a_viewport_and_labelled_fields(client, db):
    """登录 / 注册两条链路（文件不在本工作项范围内，但底线要连着验）：
    viewport 声明 + 每个输入框都有 label（§3.12「表单有 label」）。"""
    for url in ("/signin", "/register"):
        page = _body(client, url)
        assert page.status_code == 200
        assert "width=device-width" in page.text, f"{url} 缺少 viewport 声明"
        inputs = re.findall(r"<input\b[^>]*>", page.text)
        typed = [i for i in inputs
                 if re.search(r'type=["\']?(email|password|text)', i)]
        assert typed, f"{url} 前提：有输入框"
        for tag in typed:
            field_id = re.search(r'id=["\']([^"\']+)["\']', tag)
            assert field_id, f"{url} 的输入框缺少 id，无法与 label 关联"
            assert re.search(rf'<label[^>]*for=["\']{re.escape(field_id.group(1))}["\']',
                             page.text), f"{url} 的 {field_id.group(1)} 缺少 label"


def test_the_tables_in_the_wallet_and_usage_flow_scroll_on_a_phone(client, db):
    """窄屏下多列表格横向可滚，而不是把整页推出视口（§3.12 移动端底线）。"""
    _user(db)
    _active_sub(db)

    wallet = _body(client, "/wallet")
    assert "table-scroll" in wallet.text
    assert _declares(wallet.text, ".table-scroll", "overflow-x", "auto", client)
    usage = _body(client, "/usage")
    assert "usage-record" in usage.text or "table-scroll" in usage.text, \
        "使用记录要提供响应式记录列表；存在历史表格时必须有滚动容器"


# ================================================================== 已知缺口

def test_usage_reports_a_read_failure_as_a_fault(client, db, monkeypatch):
    """§3.11 第三类在 /usage 上落地：读取故障必须说成故障，不得伪装成「你还没用过」。

    这里原本是 ``xfail``（当时 ``_usage_rows`` 走非 strict 读，DAO 把失败吞成空列表，
    页面分不出「没有记录」与「读不到记录」）。缺口已补：路由层 ``strict=True`` 读、
    ``StoreError`` 时渲染故障态并返回 503。

    **不要再改回 ``strict=False`` 的 xfail** —— 那样这条断言在实现坏掉时也不会红，
    等于把一个真实缺陷变成永久的盲区。
    """
    _user(db)
    _active_sub(db)

    def _boom(*args, **kwargs):
        raise store.StoreError("database is locked")

    monkeypatch.setattr(store, "_connect", _boom)

    page = _body(client, "/usage")

    visible = _text_without_scripts(page.text)
    assert "读取失败" in visible or "暂时无法读取" in visible, "故障必须说成故障"
    assert "进入一次聊天" not in visible, "故障不得伪装成「你还没用过」"


def test_wallet_reports_a_read_failure_as_a_fault(client, db, monkeypatch):
    """§3.11 第三类在 /wallet 上落地。理由与上一条相同，包括「不要再改回 xfail」。"""
    _user(db)
    _active_sub(db)

    def _boom(*args, **kwargs):
        raise OSError("database is locked")

    monkeypatch.setattr(store, "_connect", _boom)

    page = _body(client, "/wallet")

    visible = _text_without_scripts(page.text)
    assert "读取失败" in visible or "暂时无法读取" in visible
    assert "还没有套餐" not in visible, "故障不得伪装成「从未购买」"
