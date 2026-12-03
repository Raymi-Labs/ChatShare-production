"""渠道适配层自检 —— 把切生产演练的 S0 编成单元测试。

S0 抓到的是一类 CI 看不见的缺陷：**模块级名字缺失**（``NameError``）与**调用点签名
不匹配**（``TypeError``）都只在运行到那一行时才炸。静态检查（ruff）只报得出前者，
而既有测试两个都没覆盖到 —— 于是它们在生产里活了一整轮，落在**对账兜底**与**退款**
这两条路径上，也就是「回调丢了才会走到」的那两条。真炸过两次：

* ``_http_get_json`` 用了没导入的 ``configs``；
* ``_stripe_client`` 要求一个必填的 ``settings``，而两个调用点都不传。

这里把它们钉住。判据是非空洞的：把导入删掉、或把 ``settings=None`` 改回必填，
下面这两组都会变红。
"""
import pytest

from utils import payment_providers as pp
from utils import payment_settings

_SETTINGS = {
    'payment_provider': 'epay',
    'payment_currency': 'CNY',
    'payment_public_url': 'https://example.test',
    'epay_url': 'https://epay.example.test',
    'epay_pid': '1000',
    'epay_key': 'k' * 32,
    'epay_methods': ['alipay'],
    'stripe_secret_key': 'sk_test_placeholder',
    'stripe_webhook_secret': 'whsec_placeholder',
}


@pytest.fixture
def settings(monkeypatch):
    monkeypatch.setattr(payment_settings, 'current', lambda: dict(_SETTINGS))


class _Response:
    def __init__(self, status_code=200, body=None):
        self.status_code = status_code
        self._body = {'ok': True} if body is None else body

    def json(self):
        return self._body


def _patch_transport(monkeypatch, response):
    import curl_cffi.requests as cffi_requests
    monkeypatch.setattr(cffi_requests, 'get', lambda *a, **k: response)


# --------------------------------------------------------------------- 出站 HTTP

def test_http_get_json_resolves_the_timeout_from_configs(monkeypatch, settings):
    """``configs`` 必须是模块级可见的名字，且超时确实取自它。

    这一条在修复前直接抛 ``NameError: name 'configs' is not defined``。
    """
    seen = {}
    import curl_cffi.requests as cffi_requests

    def fake_get(url, params=None, timeout=None, **kwargs):
        seen['timeout'] = timeout
        return _Response()

    monkeypatch.setattr(cffi_requests, 'get', fake_get)
    assert pp._http_get_json('https://epay.example.test/api.php', {'act': 'order'}) == {'ok': True}
    assert seen['timeout'] == pp.configs.payment_query_timeout_seconds


def test_http_get_json_raises_provider_unavailable_on_non_200(monkeypatch, settings):
    """非 200 降级成「渠道无响应」，由调用方转成「未知」—— 不能让异常逃出去。"""
    _patch_transport(monkeypatch, _Response(status_code=502))
    with pytest.raises(pp.PaymentError) as excinfo:
        pp._http_get_json('https://epay.example.test/api.php', {'act': 'order'})
    assert excinfo.value.reason == 'provider_unavailable'


# ------------------------------------------------------------------ Stripe 客户端

def test_stripe_client_is_constructible_without_arguments(settings):
    """两个调用点（``_find_intent`` / ``refund``）都不传参，签名必须允许零参。

    这一条在修复前抛 ``TypeError: missing 1 required positional argument``。
    """
    assert pp._stripe_client() is not None


def test_stripe_client_accepts_explicit_settings(settings):
    """同时保留显式传入的形式，便于调用方在已解析设置时复用。"""
    assert pp._stripe_client(dict(_SETTINGS)) is not None


def test_stripe_client_signature_has_no_required_parameter():
    """不依赖具体实现：签名里不得出现无默认值的参数。"""
    import inspect
    required = [
        name for name, param in inspect.signature(pp._stripe_client).parameters.items()
        if param.default is inspect.Parameter.empty
        and param.kind in (param.POSITIONAL_OR_KEYWORD, param.POSITIONAL_ONLY)
    ]
    assert required == []
