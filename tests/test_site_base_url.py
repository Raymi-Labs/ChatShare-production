"""B11 · 邮件里的验证 / 重置链接必须指向**这个实例实际在跑的地址**。

实测现象（2026-09-14）：注册后收到的邮件里，验证链接是
``http://127.0.0.1:5005/verify-email?token=…``，而实例跑在别的端口，点开是
``ERR_CONNECTION_REFUSED``。同一个基址还用于找回密码 —— 那是账号进不去的用户
唯一的路。

根因：``configs.site_base_url`` 有一个写死的默认值 ``http://127.0.0.1:5005``，
链接不是从请求 Host 派生的，而且「没配」既不报错也看不见。

这里钉住四件事：
  * 未设 ``SITE_BASE_URL`` → 链接用请求的 Host（scheme 只认可信反代透传的那个）；
  * 显式设置 → 一律以它为准，即使请求 Host 是别的；
  * 伪造头（X-Forwarded-Host / 不可信来源的 X-Forwarded-Proto）不能改变链接指向；
  * 启动日志里打得出 ``SITE_BASE_URL`` 的取值（漏配要看得见）。
"""
import os
import subprocess
import sys
from pathlib import Path

import pytest
from starlette.requests import Request

from utils import configs, mailer

ROOT = Path(__file__).resolve().parents[1]


def _request(host='shop.example.test:8443', scheme='http', peer='203.0.113.9',
             extra_headers=None):
    """最小可用的 ASGI 请求。``peer`` 是 TCP 对端 —— 可信反代判定看的就是它。"""
    raw = []
    if host is not None:
        raw.append((b'host', host.encode('latin-1')))
    for name, value in (extra_headers or {}).items():
        raw.append((name.lower().encode('latin-1'), value.encode('latin-1')))
    scope = {
        'type': 'http', 'http_version': '1.1', 'method': 'POST', 'path': '/register',
        'raw_path': b'/register', 'query_string': b'', 'scheme': scheme,
        'headers': raw, 'client': (peer, 41234), 'server': ('testserver', 80),
    }
    return Request(scope)


@pytest.fixture
def sent(monkeypatch):
    """拦下真正发信这一步，只留下渲染好的 HTML。"""
    captured = []

    async def _fake_send(to, subject, html):
        captured.append({'to': to, 'subject': subject, 'html': html})
        return True

    monkeypatch.setattr(mailer, 'send_email', _fake_send)
    return captured


@pytest.fixture
def unset_base_url(monkeypatch):
    monkeypatch.setattr(configs, 'site_base_url', '')


# ------------------------------------------------------------------ 未设 · 用 Host

async def test_verify_link_follows_the_request_host(sent, unset_base_url):
    await mailer.send_verify_email('user@example.test', 'tok-verify', _request())
    assert sent and 'http://shop.example.test:8443/verify-email?token=tok-verify' in sent[0]['html']


async def test_reset_link_follows_the_request_host(sent, unset_base_url):
    """找回密码走的是同一个基址 —— 那条路断了，账号就真的进不去了。"""
    await mailer.send_reset_email('user@example.test', 'tok-reset', _request(host='127.0.0.1:8123'))
    assert sent and 'http://127.0.0.1:8123/reset-password?token=tok-reset' in sent[0]['html']


async def test_the_port_in_the_host_is_kept(sent, unset_base_url):
    """端口是这次缺陷的正题：实例跑在别的端口，链接就必须带那个端口。"""
    await mailer.send_verify_email('user@example.test', 'tok', _request(host='127.0.0.1:5010'))
    assert ':5010/verify-email' in sent[0]['html']
    assert '5005' not in sent[0]['html']


# --------------------------------------------------------------- 显式设置 · 以它为准

async def test_explicit_config_wins_over_the_request_host(sent, monkeypatch):
    monkeypatch.setattr(configs, 'site_base_url', 'https://portal.example.test')
    await mailer.send_verify_email('user@example.test', 'tok', _request(host='shop.example.test'))
    assert 'https://portal.example.test/verify-email?token=tok' in sent[0]['html']
    assert 'shop.example.test' not in sent[0]['html']


async def test_explicit_config_is_used_even_without_a_request(sent, monkeypatch):
    """没有请求的调用方（脚本、后台任务）不该被推导路径影响。"""
    monkeypatch.setattr(configs, 'site_base_url', 'https://portal.example.test')
    await mailer.send_reset_email('user@example.test', 'tok', None)
    assert 'https://portal.example.test/reset-password?token=tok' in sent[0]['html']


# ------------------------------------------------------------------- 伪造头不改变指向

async def test_x_forwarded_host_cannot_redirect_the_link(sent, unset_base_url):
    """X-Forwarded-Host 会**原样穿过**本仓的 nginx（它只设 Host / XFF / XFP）。

    认它等于让一行请求头决定「重置邮件里的链接指向谁」，而链接里带着一次性 token。
    """
    request = _request(extra_headers={'x-forwarded-host': 'evil.example.test'})
    await mailer.send_verify_email('user@example.test', 'tok', request)
    assert 'shop.example.test:8443/verify-email?token=tok' in sent[0]['html']
    assert 'evil.example.test' not in sent[0]['html']


async def test_forwarded_proto_is_ignored_from_an_untrusted_peer(sent, unset_base_url,
                                                                monkeypatch):
    monkeypatch.setattr(configs, 'user_trusted_proxies', [])
    request = _request(scheme='http', extra_headers={'x-forwarded-proto': 'https'})
    await mailer.send_verify_email('user@example.test', 'tok', request)
    assert 'http://shop.example.test:8443/verify-email' in sent[0]['html']


async def test_forwarded_proto_is_honoured_from_a_declared_proxy(sent, unset_base_url,
                                                                 monkeypatch):
    """反代场景：app 看到的是 http，外面是 https，链接必须是 https。"""
    monkeypatch.setattr(configs, 'user_trusted_proxies', ['203.0.113.9'])
    request = _request(scheme='http', extra_headers={'x-forwarded-proto': 'https'})
    await mailer.send_verify_email('user@example.test', 'tok', request)
    assert 'https://shop.example.test:8443/verify-email' in sent[0]['html']


async def test_a_malformed_host_is_refused_rather_than_assembled(sent, unset_base_url):
    """畸形 Host（注入载荷 / 带路径）拼不出链接，退回兜底并留下 warning。"""
    for host in ('evil.test/../x', 'a b', 'x@evil.test', 'evil.test?x=1', '', 'a,b'):
        sent.clear()
        await mailer.send_verify_email('user@example.test', 'tok', _request(host=host))
        assert mailer._FALLBACK_BASE_URL + '/verify-email?token=tok' in sent[0]['html'], host


async def test_a_missing_host_falls_back_without_raising(sent, unset_base_url):
    await mailer.send_verify_email('user@example.test', 'tok', _request(host=None))
    assert mailer._FALLBACK_BASE_URL in sent[0]['html']


# ----------------------------------------------------------------- 基址函数本身的口径

def test_link_base_url_prefers_the_explicit_config(monkeypatch):
    monkeypatch.setattr(configs, 'site_base_url', 'https://portal.example.test')
    assert mailer.link_base_url(_request(host='shop.example.test')) == 'https://portal.example.test'


def test_link_base_url_strips_no_path_from_the_host(monkeypatch):
    monkeypatch.setattr(configs, 'site_base_url', '')
    assert mailer.request_origin(_request(host='chatshare.tv')) == 'http://chatshare.tv'


def test_ipv6_literals_are_assembled_correctly(monkeypatch):
    monkeypatch.setattr(configs, 'site_base_url', '')
    assert mailer.request_origin(_request(host='[::1]:8000')) == 'http://[::1]:8000'


# ------------------------------------------------------------------ 启动日志要看得见

def _startup_log(extra_env):
    env = dict(os.environ)
    env.pop('SITE_BASE_URL', None)
    env.update(extra_env)
    result = subprocess.run(
        [sys.executable, '-c', 'import utils.configs'],
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, 'configuration import failed (output withheld)'
    return result.stdout + result.stderr


def _site_base_url_log_line(output):
    lines = [ln for ln in output.splitlines() if 'SITE_BASE_URL:' in ln]
    assert len(lines) == 1, '启动日志必须（且只能）打一行 SITE_BASE_URL'
    return lines[0].split('SITE_BASE_URL:', 1)[1].strip()


def test_startup_log_shows_an_explicit_site_base_url():
    line = _site_base_url_log_line(_startup_log({'SITE_BASE_URL': 'https://portal.example.test'}))
    assert line == 'https://portal.example.test'


def test_startup_log_says_so_when_site_base_url_is_unset():
    """漏配必须看得见 —— 以前它不在日志里，只能在用户点开报错后才发现。"""
    line = _site_base_url_log_line(_startup_log({}))
    assert line.startswith('(unset')
    assert 'request Host' in line
