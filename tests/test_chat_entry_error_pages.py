"""B2 · 付费用户解析失败时不能落到运营者的 token 入口页。

实测现象（2026-09-14，4/4 复现）：Dashboard 显示「服务正常 · 有效期至 · 进入 ChatGPT」，
点进去屏幕上出现 ``RefreshToken / AccessToken / SeedToken`` 三个输入框和「非 RT 与 AT
的输入，将作为 Seed 随机抽取后台账号」——**0 个站内链接、无任何返回入口**，只能靠浏览器
后退。

根因：``gateway/chatgpt.py`` 在 ``build_session(access_token)`` 为空时
``return await login_html(request)``，回落到运营者登录页。

这里钉住修复后的口径：
  * 两种失败（seed 无上游绑定 / 绑定账号的会话解析失败）都不再回落登录页；
  * 两者各自渲染面向付费用户的中文错误页，且**说得出区别**；
  * 页面上必须有站内出口（返回 Dashboard / 重试），不能只有两行字；
  * 正常路径一个字都没动（反证：没有过度拦截）。
"""
import pathlib

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from fastapi.testclient import TestClient

from gateway import chatgpt
from gateway.frontend_sync import FrontendSessionError

TEMPLATES_DIR = pathlib.Path(__file__).resolve().parents[1] / 'templates'

# 运营者入口页（templates/login.html）的独有文案。任何用户侧出口都不该出现它们。
_OPERATOR_MARKERS = ('RefreshToken', 'SeedToken', '随机抽取后台账号', '开 始')


@pytest.fixture(autouse=True)
def _templates_resolve_to_the_repo(monkeypatch):
    """conftest 把 cwd 挪进临时目录，而 loader 用的是相对路径 ``templates``。"""
    from app import templates
    monkeypatch.setattr(templates.env.loader, 'searchpath', [str(TEMPLATES_DIR)])
    templates.env.cache.clear()


def _client(monkeypatch, resolve=None, verify=None, template=None, session=None):
    """挂上真实路由的最小应用；三个上游调用按需要替换。

    ``resolve`` / ``verify`` 是 async 函数；``session`` 省略时用**真的**
    ``build_session`` —— 「解析失败」这条正是要证明的行为，不能拿假的替掉。
    """
    async def _resolve(_token):
        return 'acct-token'

    async def _verify(_token):
        return 'access-token'

    async def _template(_req, _access, _fp):
        return ('<html><head><script type="application/json" id="client-bootstrap">'
                '{"authStatus":"logged_out","session":{}}</script></head><body></body></html>')

    monkeypatch.setattr(chatgpt, '_entitled', lambda _seed: True)
    monkeypatch.setattr(chatgpt, 'get_real_req_token', resolve or _resolve)
    monkeypatch.setattr(chatgpt, 'verify_token', verify or _verify)
    monkeypatch.setattr(chatgpt, 'get_fp', lambda _t: {})
    monkeypatch.setattr(chatgpt, 'get_frontend_template', template or _template)
    monkeypatch.setattr(chatgpt, 'get_cached_frontend', lambda _a, _b: None)
    if session is not None:
        monkeypatch.setattr(chatgpt, 'build_session', session)

    page = FastAPI()
    page.add_api_route('/', chatgpt.chatgpt_html, methods=['GET'],
                       response_class=HTMLResponse)
    return TestClient(page)


def _jwt_verify(make_access_token):
    """让流程走到「拿到官网页面」那一步：access_token 必须是真能解出身份的 JWT。"""
    async def _verify(_token):
        return make_access_token()
    return _verify


def _get(client, token='seed-paid-1'):
    return client.get('/', params={'token': token})


# --------------------------------------------------------- 失败一：seed 无上游绑定

def test_a_seed_without_an_upstream_account_never_lands_on_the_operator_page(monkeypatch):
    """401（这个 seed 没有账号可解析）以前会落到 login_html。"""
    async def _resolve(_token):
        raise HTTPException(401, 'No account available')

    response = _get(_client(monkeypatch, resolve=_resolve))

    assert response.status_code == 503
    assert response.headers['content-type'].startswith('text/html')
    for marker in _OPERATOR_MARKERS:
        assert marker not in response.text, f'运营者入口页的文案泄漏给了付费用户：{marker}'
    assert 'RefreshToken / AccessToken / SeedToken' not in response.text


def test_a_registered_seed_without_capacity_gets_the_same_user_page(monkeypatch):
    """已注册的付费 seed 没绑上账号时，get_real_req_token 抛的是 503（无容量）。"""
    async def _resolve(_token):
        raise HTTPException(503, 'No eligible account capacity available')

    response = _get(_client(monkeypatch, resolve=_resolve))

    assert response.status_code == 503
    assert '重试分配' in response.text


# ------------------------------------------------- 失败二：绑定账号的会话解析失败

def test_a_bound_account_with_an_unparsable_session_gets_the_session_page(monkeypatch):
    """账号解析出来了，但它的凭据解不出会话 —— 以前这里也回落 login_html。

    ``build_session`` 用的是真实现：喂一个非 JWT 的 access_token，它返回 ``{}``。
    """
    async def _verify(_token):
        return 'not-a-jwt'

    response = _get(_client(monkeypatch, verify=_verify))

    assert response.status_code == 503
    assert '账号会话暂时不可用' in response.text
    for marker in _OPERATOR_MARKERS:
        assert marker not in response.text


def test_an_empty_access_token_is_reported_as_no_account(monkeypatch):
    """解析成功但没换来 access_token（无绑定）—— 归到「没有账号」而不是「会话坏了」。"""
    async def _verify(_token):
        return None

    response = _get(_client(monkeypatch, verify=_verify))
    assert response.status_code == 503
    assert '还没有可用账号' in response.text


def test_the_two_failures_say_different_things(monkeypatch):
    """两种失败必须说得出区别 —— 否则用户和客服都无从判断该做什么。"""
    async def _no_account(_token):
        raise HTTPException(401, 'No account available')

    async def _broken_session(_token):
        return 'not-a-jwt'

    first = _get(_client(monkeypatch, resolve=_no_account)).text
    second = _get(_client(monkeypatch, verify=_broken_session)).text
    assert first != second
    assert '还没有可用账号' in first and '还没有可用账号' not in second
    assert '账号会话暂时不可用' in second and '账号会话暂时不可用' not in first


# ------------------------------------------------------------ 页面上必须有出路

@pytest.mark.parametrize('failure', ['no_account', 'broken_session', 'upstream'])
def test_every_dead_end_page_keeps_in_site_navigation(monkeypatch, make_access_token, failure):
    """「页面上不能只有两行字、没有出路」——每个死路页面都要有站内链接。"""
    if failure == 'no_account':
        async def _resolve(_token):
            raise HTTPException(401, 'No account available')
        client = _client(monkeypatch, resolve=_resolve)
    elif failure == 'broken_session':
        async def _verify(_token):
            return 'not-a-jwt'
        client = _client(monkeypatch, verify=_verify)
    else:
        async def _template(_req, _access, _fp):
            raise FrontendSessionError('Website context needs revalidation')
        client = _client(monkeypatch, verify=_jwt_verify(make_access_token), template=_template)

    response = _get(client)
    assert response.status_code == 503
    assert 'href="/dashboard"' in response.text, '没有回 Dashboard 的路'
    assert 'href="/?token=seed-paid-1"' in response.text, '没有重试的路'
    # base.html 的站内导航（选购套餐 / 使用记录 / 钱包 / 设置）也在
    for link in ('href="/store"', 'href="/usage"', 'href="/wallet"', 'href="/settings"'):
        assert link in response.text


def test_the_retry_link_re_encodes_the_token(monkeypatch):
    """链接的值来自地址栏，必须以查询参数的身份出现，不能原样拼进 href。"""
    async def _resolve(_token):
        raise HTTPException(401, 'No account available')

    response = _get(_client(monkeypatch, resolve=_resolve), token='a b&c')
    assert 'href="/?token=a+b%26c"' in response.text


def test_the_website_template_failure_no_longer_shows_operator_language(monkeypatch,
                                                                       make_access_token):
    """原来那条 503 裸 HTML 对着付费用户说「请运营者检查该账号的会话配置」。"""
    async def _template(_req, _access, _fp):
        raise FrontendSessionError('Website context needs revalidation')

    client = _client(monkeypatch, verify=_jwt_verify(make_access_token), template=_template)
    response = _get(client)
    assert response.status_code == 503
    assert '请运营者' not in response.text
    assert '官网会话暂时不可用' in response.text


# ------------------------------------------------------------------ 反证：没拦过头

def test_a_resolved_session_still_renders_the_live_page(monkeypatch, make_access_token):
    """正常路径一个字都不能动。用的是真 JWT（``build_session`` 也是真实现）。"""
    response = _get(_client(monkeypatch, verify=_jwt_verify(make_access_token)))
    assert response.status_code == 200
    assert 'localStorage.clear()' in response.text
    assert 'client-bootstrap' in response.text


# ------------------------------------------------------- 结构保证：够不到那一页

def test_the_chat_module_has_no_handle_on_the_operator_login_page():
    """不变量比注释可靠：这个模块**够不到**运营者入口页，就没法再回落过去。

    按 AST 查 import，而不是 grep 源码 —— 注释里会（也应该）写明这段历史，
    字符串匹配会把说明文字本身当成违规。
    """
    import ast
    import inspect

    assert not hasattr(chatgpt, 'login_html'), '模块级还留着运营者入口页的句柄'
    tree = ast.parse(inspect.getsource(chatgpt))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            imported.add(node.module or '')
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
    assert not any('login' in name for name in imported), f'又导入了运营者登录页：{imported}'


# ------------------------------------------------- 同一个不变量的其余入口

def test_the_gizmo_data_route_answers_with_data_not_the_operator_page(monkeypatch):
    """``/g/g-{id}`` 是数据加载端点，匿名访问不该换来一本登录页。

    它此前在无 seed cookie 时 ``return await login_html(request)`` —— 与 B2 同一处
    错误。当初写它的目的只是「别 500」，但答案是另一个 401，不该是运营者的页面：
    那一页 0 个站内链接，摆给匿名访客既没有出口，又等于把内部门户当成产品的一部分。
    """
    from pathlib import Path

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    # gpts 在 import 期用相对路径读 `templates/gpts_context.json`，而 conftest 把 cwd
    # 挪进了临时目录。（那个相对读本身是个隐患：cwd 不是仓库根时整个模块导不进来。
    # 这里只解决测试环境，不动产品行为。）
    monkeypatch.chdir(Path(__file__).resolve().parents[1])
    from gateway import gpts

    app = FastAPI()
    app.get("/g/g-{gizmo_id}")(gpts.get_gizmo_json)
    client = TestClient(app)

    response = client.get("/g/g-abc", params={"_routes": "routes/g.$gizmoId._index"})

    assert response.status_code == 401
    assert response.headers["content-type"].startswith("application/json")
    assert not any(marker in response.text for marker in _OPERATOR_MARKERS)


def test_no_module_in_the_gateway_reaches_the_operator_login_page():
    """不变量比注释可靠：够不到那一页，就没法再回落过去。

    按 AST 查 import 而不是 grep 源码 —— 注释里会（也应该）写明这段历史，
    字符串匹配会把说明文字本身当成违规。

    2026-09-14 补齐：这条原先只钉 ``gateway/chatgpt.py`` 一个模块，而
    ``gateway/gpts.py`` 同样在回落 —— 逐点钉的写法漏掉了它。改成扫全目录，
    下一个入口就没法再悄悄接上去。
    """
    import ast
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    offenders = []
    for path in sorted((root / "gateway").rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                imported.update(alias.name for alias in node.names)
            elif isinstance(node, ast.Import):
                imported.update(alias.name for alias in node.names)
        if "login_html" in imported:
            offenders.append(str(path.relative_to(root)))

    assert offenders == [], f"这些模块仍够得到运营者入口页：{offenders}"
