"""管理后台加固：IP 白名单（复用统一真实 IP 解析）与密码登录。

两条硬要求，测试逐条钉住：

  1. **向后兼容**：白名单为空、Turnstile 未配置时，后台行为与加固前完全一致。
  2. **配置即生效**：配了白名单，非白名单来源 403；管理员不加载 Turnstile，用户侧配置不改变后台登录。

白名单这一组特别针对旧的 ``ADMIN_TRUST_PROXY`` 实现：它取 ``X-Forwarded-For`` 最左段，
而最左段是客户端可写的 —— 自带一个白名单内的 IP 就能穿过去。现在后台与用户侧限流共用
``utils.client_ip``，所以「伪造 XFF 不能绕过」和「反代后拿到真实客户端 IP」都要被证明。
"""
from pathlib import Path

import logging

import pytest
from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from fastapi.testclient import TestClient
from fastapi.templating import Jinja2Templates

from app import app  # Initialize route owners before importing a mounted router.
from gateway import admin
from utils import client_ip as client_ip_mod
from utils import configs, turnstile

TEMPLATES_DIR = str(Path(__file__).resolve().parents[1] / "templates")
ADMIN_PASSWORD = "test-admin-password"
PROXY_IP = "64.83.9.190"          # 转发层 nginx（生产 USER_TRUSTED_PROXIES 里的那一台）
CLIENT_IP = "203.0.113.9"         # 真实客户端
STRANGER_IP = "198.51.100.7"      # 不在任何白名单里的来源


def _app():
    """只挂后台登录两条路由的最小应用，外加一个「谁是对端」的测试开关。

    TestClient 0.41 不接受 ``client=`` 参数，所以对端 IP 通过中间件写进
    ``scope["client"]`` —— 这正是 ``request.client.host`` 的来源。
    """
    api = FastAPI()

    @api.middleware("http")
    async def _set_peer(request, call_next):
        request.scope["client"] = (request.headers.get("x-test-peer", CLIENT_IP), 51000)
        return await call_next(request)

    api.add_api_route("/admin/login", admin.routing_admin_login_page,
                      methods=["GET"], response_class=HTMLResponse)
    api.add_api_route("/admin/login", admin.routing_admin_login_submit, methods=["POST"])
    return api


@pytest.fixture
def api_client(monkeypatch):
    monkeypatch.setattr(admin, "templates", Jinja2Templates(directory=TEMPLATES_DIR))
    monkeypatch.setattr(admin, "admin_password", ADMIN_PASSWORD)
    # 默认：两条加固都关着 = 加固前的状态
    monkeypatch.setattr(admin, "admin_ip_whitelist", [])
    # 旁路文件默认指向一个不存在的路径 —— 真正的默认值 /tmp/admin-ipwl-bypass 只要在
    # 这台机器上被人 touch 过，白名单那组测试就会静默变成 fail-open。
    monkeypatch.setattr(admin, "admin_ip_whitelist_bypass_file", "")
    monkeypatch.setattr(admin, "admin_ip_whitelist_dryrun", False)
    monkeypatch.setattr(configs, "user_trusted_proxies", [])
    monkeypatch.setattr(configs, "turnstile_site_key", "")
    monkeypatch.setattr(configs, "turnstile_secret_key", "")
    admin.rate_limit_buckets.clear()
    admin.failed_login_buckets.clear()
    # follow_redirects=False：登录成功的证据是那个 302 + Set-Cookie，不是跳过去的页面
    with TestClient(_app(), follow_redirects=False) as c:
        yield c
    admin.rate_limit_buckets.clear()
    admin.failed_login_buckets.clear()


def get_login(client, peer=CLIENT_IP, xff=None):
    headers = {"x-test-peer": peer}
    if xff is not None:
        headers["x-forwarded-for"] = xff
    return client.get("/admin/login", headers=headers)


def post_login(client, password, peer=CLIENT_IP, xff=None, turnstile_token=None):
    headers = {"x-test-peer": peer}
    if xff is not None:
        headers["x-forwarded-for"] = xff
    data = {"password": password}
    if turnstile_token is not None:
        data[turnstile.FORM_FIELD] = turnstile_token
    return client.post("/admin/login", data=data, headers=headers)


class _StubRequest:
    """只够 ``require_admin_auth`` / ``get_client_key`` 用的最小请求对象。"""

    def __init__(self, peer):
        self.client = type("C", (), {"host": peer})()
        self.headers = {}
        self.cookies = {}


def enable_turnstile(monkeypatch, verdict=None):
    monkeypatch.setattr(configs, "turnstile_site_key", "1x00000000000000000000AA")
    monkeypatch.setattr(configs, "turnstile_secret_key", "1x0000000000000000000000000000000AA")
    calls = []

    def fake_siteverify(secret, response, remoteip):
        calls.append({"response": response, "remoteip": remoteip})
        if verdict is None:
            return {"success": True}
        return verdict

    monkeypatch.setattr(turnstile, "_siteverify_sync", fake_siteverify)
    return calls


# --------------------------------------------------------------- IP 白名单

def test_whitelist_disabled_behaves_exactly_as_before(api_client):
    """未配置白名单 = 谁都能看到登录页（与加固前一致）。"""
    assert get_login(api_client, peer=STRANGER_IP).status_code == 200


def test_whitelist_rejects_source_outside_the_list(api_client, monkeypatch):
    monkeypatch.setattr(admin, "admin_ip_whitelist", ["10.0.0.0/8"])
    response = get_login(api_client, peer=STRANGER_IP)
    assert response.status_code == 403


def test_whitelist_allows_exact_ip_and_cidr(api_client, monkeypatch):
    monkeypatch.setattr(admin, "admin_ip_whitelist", [CLIENT_IP, "10.0.0.0/8"])
    assert get_login(api_client, peer=CLIENT_IP).status_code == 200
    assert get_login(api_client, peer="10.1.2.3").status_code == 200
    assert get_login(api_client, peer="11.1.2.3").status_code == 403


def test_whitelist_allows_ipv6_rule(api_client, monkeypatch):
    monkeypatch.setattr(admin, "admin_ip_whitelist", ["2001:db8::/32"])
    assert get_login(api_client, peer="2001:db8::1").status_code == 200
    assert get_login(api_client, peer="2001:dead::1").status_code == 403


def test_forged_xff_cannot_walk_through_the_whitelist(api_client, monkeypatch):
    """回归：旧实现取 XFF 最左段，攻击者自带一个白名单内的 IP 即可穿过。

    这里显式把废弃的 ``ADMIN_TRUST_PROXY`` 打开 —— 旧实现只要开着它就采信 XFF 最左段，
    于是 ``XFF: <白名单 IP>`` 直接放行。新实现不再看这个开关：对端不是
    ``USER_TRUSTED_PROXIES`` 里声明过的反代，XFF 整条丢弃，认对端 IP -> 403。
    """
    monkeypatch.setattr(admin, "admin_ip_whitelist", [CLIENT_IP])
    monkeypatch.setattr(admin, "admin_trust_proxy", True)
    response = get_login(api_client, peer=STRANGER_IP, xff=CLIENT_IP)
    assert response.status_code == 403


def test_whitelist_sees_real_client_behind_the_trusted_proxy(api_client, monkeypatch):
    """反代后：白名单比的是真实客户端，不是反代出口 IP（否则所有人共用一个判定）。"""
    monkeypatch.setattr(configs, "user_trusted_proxies", [PROXY_IP])
    monkeypatch.setattr(admin, "admin_ip_whitelist", [CLIENT_IP])
    # 对端是可信反代，XFF 里的客户端在白名单内 -> 放行
    assert get_login(api_client, peer=PROXY_IP, xff=CLIENT_IP).status_code == 200
    # 同一台反代，客户端换一个不在白名单里的 -> 拒绝（说明比的不是反代 IP）
    assert get_login(api_client, peer=PROXY_IP, xff=STRANGER_IP).status_code == 403


def test_whitelist_takes_rightmost_untrusted_hop(api_client, monkeypatch):
    """CF -> nginx -> app（追加语义）：最左段是攻击者写的，必须被剥掉。

    CF 与 nginx 都是 ``$proxy_add_x_forwarded_for``（追加而非覆盖），所以 XFF 的右侧
    才是各级反代自己追加、伪造不了的部分。链是 ``<伪造>, <真实客户端>, <CF 出口>``，
    取最左段等于让攻击者用一行请求头把自己认成白名单里的 IP。
    """
    cf_egress = "172.71.0.1"
    forged = "1.2.3.4"
    monkeypatch.setattr(configs, "user_trusted_proxies", [PROXY_IP, cf_egress])
    xff = f"{forged}, {CLIENT_IP}, {cf_egress}"

    # 真实客户端（从右往左第一个不可信跳）在白名单内 -> 放行
    monkeypatch.setattr(admin, "admin_ip_whitelist", [CLIENT_IP])
    assert get_login(api_client, peer=PROXY_IP, xff=xff).status_code == 200

    # 白名单里只有攻击者伪造的那个最左段 -> 依然拒绝
    monkeypatch.setattr(admin, "admin_ip_whitelist", [forged])
    assert get_login(api_client, peer=PROXY_IP, xff=xff).status_code == 403


def test_whitelist_rejects_unresolvable_peer(api_client, monkeypatch):
    monkeypatch.setattr(admin, "admin_ip_whitelist", [CLIENT_IP])
    assert get_login(api_client, peer="unknown").status_code == 403


def test_admin_page_and_api_share_the_same_gate(api_client, monkeypatch):
    """白名单是入口级的：连登录页都看不到，更别说后台接口。"""
    monkeypatch.setattr(admin, "admin_ip_whitelist", [CLIENT_IP])
    assert get_login(api_client, peer=STRANGER_IP).status_code == 403

    with pytest.raises(Exception) as excinfo:
        admin.require_admin_auth(_StubRequest(peer=STRANGER_IP))
    assert getattr(excinfo.value, "status_code", None) == 403


# ------------------------------------------------- 白名单的「先证明、再启用」

def test_dryrun_logs_the_would_be_denial_and_blocks_nothing(api_client, monkeypatch, caplog):
    """开启白名单前必须先证明自己的出口 IP 在名单内 —— 这就是那个证明手段。

    没有它，「启用」和「把自己关在门外」是同一个动作，只能靠事后从日志里捞被拒的 IP。
    """
    monkeypatch.setattr(admin, "admin_ip_whitelist", ["10.0.0.0/8"])
    monkeypatch.setattr(admin, "admin_ip_whitelist_dryrun", True)

    with caplog.at_level(logging.WARNING):
        assert get_login(api_client, peer=STRANGER_IP).status_code == 200

    assert "DRYRUN" in caplog.text
    assert STRANGER_IP in caplog.text


def test_dryrun_logs_the_resolved_ip_for_a_would_be_allow_too(api_client, monkeypatch, caplog):
    """放行的那一档也要留痕 —— 否则「我到底会被认成谁」还是只能靠推。

    日志里必须是**解析后**的客户端 IP，而不是 TCP 对端：反代下两者不同，而白名单比的是前者。
    """
    monkeypatch.setattr(configs, "user_trusted_proxies", [PROXY_IP])
    monkeypatch.setattr(admin, "admin_ip_whitelist", [CLIENT_IP])
    monkeypatch.setattr(admin, "admin_ip_whitelist_dryrun", True)

    with caplog.at_level(logging.INFO):
        assert get_login(api_client, peer=PROXY_IP, xff=CLIENT_IP).status_code == 200

    assert CLIENT_IP in caplog.text
    # 反代出口 IP 不能出现在「你是谁」的位置上
    assert f"allow {PROXY_IP}" not in caplog.text


def test_enforce_mode_stays_quiet_about_allowed_requests(api_client, monkeypatch, caplog):
    """没开 dryrun 就不该为每次放行的请求写一行日志（入口页是会被刷的）。"""
    monkeypatch.setattr(admin, "admin_ip_whitelist", [CLIENT_IP])
    with caplog.at_level(logging.INFO):
        assert get_login(api_client, peer=CLIENT_IP).status_code == 200
    assert "admin-ipwl" not in caplog.text


def test_bypass_file_disarms_the_whitelist_and_says_so(api_client, monkeypatch, caplog, tmp_path):
    """紧急解封：不依赖后台、不依赖网络、不需要重启，但每次请求都要喊一声。"""
    bypass = tmp_path / "admin-ipwl-bypass"
    bypass.write_text("")
    monkeypatch.setattr(admin, "admin_ip_whitelist_bypass_file", str(bypass))
    monkeypatch.setattr(admin, "admin_ip_whitelist", [CLIENT_IP])

    with caplog.at_level(logging.WARNING):
        assert get_login(api_client, peer=STRANGER_IP).status_code == 200

    assert "BYPASS" in caplog.text


def test_no_bypass_file_means_the_whitelist_is_still_armed(api_client, monkeypatch, tmp_path):
    """反向钉子：旁路必须由「文件存在」触发，不能因为配了路径就默认放行。

    顺带钉住默认路径**不是**生效路径 —— 测试夹具把它置空，所以真正的默认值
    （``/tmp/admin-ipwl-bypass``）在这台机器上恰好存在时也不会污染这一组。
    """
    missing = tmp_path / "does-not-exist"
    monkeypatch.setattr(admin, "admin_ip_whitelist_bypass_file", str(missing))
    monkeypatch.setattr(admin, "admin_ip_whitelist", [CLIENT_IP])
    assert get_login(api_client, peer=STRANGER_IP).status_code == 403


def test_denied_log_names_the_resolved_ip_so_it_can_be_recovered_from_the_server(
        api_client, monkeypatch, caplog):
    """被关在门外时后台打不开，唯一的诊断入口是服务器上的容器日志。

    所以拒绝日志必须写出**解析后**的 IP 和对端，否则运维只能靠猜。
    """
    monkeypatch.setattr(configs, "user_trusted_proxies", [PROXY_IP])
    monkeypatch.setattr(admin, "admin_ip_whitelist", [CLIENT_IP])

    with caplog.at_level(logging.WARNING):
        assert get_login(api_client, peer=PROXY_IP, xff=STRANGER_IP).status_code == 403

    assert f"拒绝 IP: {STRANGER_IP}" in caplog.text
    assert PROXY_IP in caplog.text


def test_docker_bridge_gateway_is_not_trusted_and_the_local_nginx_path_is_closed(
        api_client, monkeypatch):
    """**不要把 172.20.0.1 / 127.0.0.1 加进白名单。**

    业务服务器上另有一个 nginx（`connector_openai_deep_research.chatshare.tv`，
    Cloudflare 后的公网域名）把 `location /` 反代到同一个容器，容器看到的对端是 docker
    网桥网关 `172.20.0.1` —— 而不是发起请求的那个公网客户端。把网关或回环写进白名单，
    等于给所有公网来源开一条「看起来像本机」的后门：任何路径（含后台前缀）都进得来。

    这条测试钉住的是「网关 IP 不会被顺手当成自己人」。
    """
    monkeypatch.setattr(admin, "admin_ip_whitelist", [CLIENT_IP])
    assert get_login(api_client, peer="172.20.0.1").status_code == 403
    assert get_login(api_client, peer="127.0.0.1").status_code == 403


# --------------------------------------------------------------- Admin password-only login

def test_admin_login_never_loads_cloudflare_even_when_user_challenge_is_configured(api_client, monkeypatch):
    calls = enable_turnstile(monkeypatch)
    page = get_login(api_client)
    assert page.status_code == 200
    assert "cf-turnstile" not in page.text
    assert "challenges.cloudflare.com" not in page.text
    response = post_login(api_client, ADMIN_PASSWORD)
    assert response.status_code == 302
    assert response.cookies.get(admin.ADMIN_COOKIE_NAME) == ADMIN_PASSWORD
    assert calls == []


def test_admin_wrong_password_still_fails_without_challenge(api_client, monkeypatch):
    calls = enable_turnstile(monkeypatch)
    response = post_login(api_client, "wrong-password")
    assert response.status_code == 401
    assert admin.ADMIN_COOKIE_NAME not in response.cookies
    assert "cf-turnstile" not in response.text
    assert calls == []


def test_admin_failed_password_lockout_is_kept_with_global_turnstile(api_client, monkeypatch):
    enable_turnstile(monkeypatch)
    for _ in range(5):
        assert post_login(api_client, "wrong-password").status_code == 401
    assert post_login(api_client, ADMIN_PASSWORD).status_code == 429


# ------------------------------------------------- 共享解析本身的单元级证明

def test_shared_resolution_ignores_xff_from_an_untrusted_peer(monkeypatch):
    monkeypatch.setattr(configs, "user_trusted_proxies", [])
    request = _StubRequest(peer=STRANGER_IP)
    request.headers = {"x-forwarded-for": CLIENT_IP}
    assert client_ip_mod.client_ip(request) == STRANGER_IP


def test_shared_resolution_strips_trusted_hops_right_to_left(monkeypatch):
    monkeypatch.setattr(configs, "user_trusted_proxies", [PROXY_IP])
    request = _StubRequest(peer=PROXY_IP)
    request.headers = {"x-forwarded-for": f"1.2.3.4, {CLIENT_IP}, {PROXY_IP}"}
    assert client_ip_mod.client_ip(request) == CLIENT_IP


def test_shared_resolution_supports_cidr_rules(monkeypatch):
    monkeypatch.setattr(configs, "user_trusted_proxies", ["10.0.0.0/8"])
    request = _StubRequest(peer="10.9.9.9")
    request.headers = {"x-forwarded-for": CLIENT_IP}
    assert client_ip_mod.client_ip(request) == CLIENT_IP


def test_admin_and_user_paths_resolve_the_same_ip(monkeypatch):
    """同一个请求，后台白名单与用户侧限流必须得出同一个 IP。"""
    from gateway import user

    monkeypatch.setattr(configs, "user_trusted_proxies", [PROXY_IP])
    request = _StubRequest(peer=PROXY_IP)
    request.headers = {"x-forwarded-for": f"1.2.3.4, {CLIENT_IP}, {PROXY_IP}"}
    assert admin.get_client_key(request) == user._client_ip(request) == CLIENT_IP
