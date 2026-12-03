#!/usr/bin/env python3
"""支付切生产演练：在本地隔离环境跑完整渠道链路，不需要任何真实商户凭据。

为什么需要它：切生产的真正卡点是「拿到商户凭据」，而不是「改一行配置」。凭据到手当天
才开始踩坑，代价是当天才发现某些代码路径从来没被真实走过。本脚本把**除了凭据之外**
的每一段都跑一遍 —— 配置写入、下单签名、回调验签、重放拒绝、掉单对账、退款 —— 让
「填值 + 切开关」成为剩下唯一的动作。

隔离保证（与生产环境完全无关）：
  * 独立的工作目录与 SQLite 文件（``FLEET_DB_PATH`` / ``AUDIT_DB_PATH`` 指向临时目录）；
  * 独立进程的环境变量，不读取也不写入仓库里的 ``.env``；
  * 渠道地址指向本脚本自己起的**本地回环 HTTPS 网关**，不产生任何真实订单或扣款；
  * 凭据是脚本内合成的假值（``drill-only``），全程不打印密钥原文。

退出码 0 = 全部通过；1 = 有阶段失败（失败阶段即上线前的待修清单）。

用法（在仓库根目录执行）::

    PYTHONPATH=<repo> <venv>/bin/python scripts/payment_switchover_drill.py
"""
from __future__ import annotations

import http.server
import json
import os
import ssl
import subprocess
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

# 演练专用的合成凭据。它们不是任何真实商户的值，也不会被打印。
DRILL_EPAY_PID = 'drill-only-pid'
DRILL_EPAY_KEY = 'drill-only-merchant-key'


# --------------------------------------------------------------------- 本地网关

class FakeEpayGateway:
    """一个最小的易支付网关替身：实现 ``/submit.php``、``api.php?act=order`` 与 ``act=refund``。

    它只回答「渠道侧事实」，不做任何裁决 —— 这正是真实网关所处的位置。``orders`` 由
    演练脚本按阶段改写，用来模拟「用户付了 / 没付」这些情形。
    """

    def __init__(self):
        self.orders: dict = {}
        self.refunds: list = []
        self.submissions: list = []
        self.refund_ok = True
        self._requests: list = []
        self._server = None

    def __enter__(self):
        workspace = Path(tempfile.mkdtemp(prefix='payment-drill-tls-'))
        cert, key = workspace / 'cert.pem', workspace / 'key.pem'
        subprocess.run(
            ['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes',
             '-keyout', str(key), '-out', str(cert), '-days', '2',
             '-subj', '/CN=localhost',
             '-addext', 'subjectAltName=DNS:localhost,IP:127.0.0.1'],
            check=True, capture_output=True,
        )
        handler = _GatewayHandler
        handler.gateway = self
        self._server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), handler)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(str(cert), str(key))
        self._server.socket = context.wrap_socket(self._server.socket, server_side=True)
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        # curl_cffi 走 libcurl，让它信任这个自签 CA 的唯一方式是标准 curl 环境变量。
        os.environ['CURL_CA_BUNDLE'] = str(cert)
        return self

    def __exit__(self, *exc_info):
        if self._server:
            self._server.shutdown()
        return False

    @property
    def url(self) -> str:
        return f'https://localhost:{self._server.server_address[1]}'

    def requests_for(self, act: str) -> list:
        return [r for r in self._requests if r.get('act') == act]

    def record(self, params: dict) -> None:
        self._requests.append({**params, 'at': time.time()})

    def set_paid(self, order_id: str, *, trade_no: str, money: str, method: str = 'alipay') -> None:
        self.orders[order_id] = {'class': 'paid', 'trade_no': trade_no, 'money': money,
                                 'method': method, 'paid_at': int(time.time())}

    def set_unpaid(self, order_id: str) -> None:
        self.orders[order_id] = {'class': 'unpaid'}


class _GatewayHandler(http.server.BaseHTTPRequestHandler):
    gateway: FakeEpayGateway = None  # type: ignore[assignment]

    def _send(self, payload, *, status=200, content_type='application/json'):
        body = payload.encode() if isinstance(payload, str) else json.dumps(payload).encode()
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self._dispatch(self.path, parse_qs(urlsplit(self.path).query))

    def do_POST(self):
        length = int(self.headers.get('Content-Length') or 0)
        raw = self.rfile.read(length).decode() if length else ''
        form = (parse_qs(raw) if 'application/x-www-form-urlencoded'
                in (self.headers.get('Content-Type') or '') else {})
        self._dispatch(self.path, {**parse_qs(urlsplit(self.path).query), **form})

    def _dispatch(self, path, params):
        flat = {k: (v[0] if isinstance(v, list) and v else v) for k, v in params.items()}
        self.gateway.record(flat)
        if path.startswith('/submit.php'):
            self.gateway.submissions.append(flat)
            self._send('<html>fake checkout</html>', content_type='text/html')
            return
        if not path.startswith('/api.php'):
            self._send({'code': 0, 'msg': 'not found'}, status=404)
            return
        act = flat.get('act', '')
        if act == 'order':
            self._send(self._answer_order(flat))
        elif act == 'refund':
            self.gateway.refunds.append(flat)
            if self.gateway.refund_ok:
                self._send({'code': 1, 'msg': '退款成功', 'refund_no': 'drill-refund-1'})
            else:
                self._send({'code': 0, 'msg': '退款失败'})
        else:
            self._send({'code': 0, 'msg': 'unsupported act'})

    def _answer_order(self, params):
        order_id = params.get('out_trade_no', '')
        known = self.gateway.orders.get(order_id)
        if not known:
            return {'code': 0, 'msg': '订单不存在'}
        if known['class'] == 'unpaid':
            return {'code': 1, 'status': 0, 'out_trade_no': order_id,
                    'pid': params.get('pid'), 'trade_status': 'WAIT_BUYER_PAY'}
        return {'code': 1, 'status': 1, 'out_trade_no': order_id, 'pid': params.get('pid'),
                'trade_no': known['trade_no'], 'money': known['money'],
                'endtime': datetime.fromtimestamp(known['paid_at'], timezone.utc).strftime('%Y-%m-%d %H:%M:%S'),
                'type': known['method'], 'trade_status': 'TRADE_SUCCESS'}

    def log_message(self, *args):  # 静音请求日志（请求参数含商户密钥，绝不外泄）
        pass


# --------------------------------------------------------------------- 演练框架

class Drill:
    """按定义顺序执行各阶段，任何异常都记为该阶段失败，不中断后续阶段。

    全部跑完而不是遇到第一个错误就退出：上线前的待修清单需要一次看全。
    """

    def __init__(self):
        self.results: list = []
        self._stages: list = []

    def stage(self, name):
        def decorator(func):
            self._stages.append((name, func))
            return func
        return decorator

    def run(self) -> "Drill":
        for name, func in self._stages:
            try:
                detail = func()
                self.results.append((name, True, detail or ''))
            except Exception as exc:
                self.results.append((name, False, f'{type(exc).__name__}: {exc}'))
        return self


def isolated_environment(workspace: Path, epay_url: str) -> None:
    """在导入任何项目模块之前钉住环境变量与工作目录 —— ``configs`` 在 import 时读 env。

    ``app`` 与 ``gateway.gpts`` 会用**相对路径**打开 ``templates/`` 与 ``version.txt``，
    所以工作目录必须能看到它们。这里把仓库的 ``templates/`` 软链进隔离目录，而不是
    让演练在仓库根目录下跑 —— 后者意味着任何一次误写都会落进仓库的 ``data/``。
    """
    repo_root = Path(__file__).resolve().parent.parent
    os.makedirs(workspace / 'data', exist_ok=True)
    (workspace / 'templates').symlink_to(repo_root / 'templates', target_is_directory=True)
    (workspace / 'version.txt').write_text('drill\n', encoding='utf-8')
    os.chdir(workspace)
    os.environ.update({
        'PYTHON_DOTENV_DISABLED': '1',
        'FLEET_DB_PATH': str(workspace / 'data' / 'chat2api.db'),
        'SESSION_DB_PATH': str(workspace / 'data' / 'sessions.db'),
        'AUDIT_DB_PATH': str(workspace / 'data' / 'audit.db'),
        # 模拟生产语义：mock 渠道在整个演练里必须不可达。
        'APP_ENV': 'production',
        'ENABLE_GATEWAY': 'true',
        'ENABLE_ANTIBAN': 'false',
        'ENABLE_SESSION_STICKY': 'false',
        'SCHEDULED_REFRESH': 'false',
        'RANDOM_TOKEN': 'false',
        'AUTO_SEED': 'false',
        'PAYMENT_PROVIDER': '',
        'PAYMENT_CURRENCY': 'CNY',
        'PAYMENT_PUBLIC_URL': 'https://shop.drill-only.example',
        'EPAY_URL': epay_url,
        'EPAY_PID': DRILL_EPAY_PID,
        'EPAY_KEY': DRILL_EPAY_KEY,
        'EPAY_METHODS': 'alipay,wxpay',
        'STRIPE_SECRET_KEY': '',
        'STRIPE_WEBHOOK_SECRET': '',
        'ORDER_PENDING_TTL': '1800',
        'PAYMENT_RECONCILE_ENABLED': 'false',
        'PAYMENT_RECONCILE_GRACE_SECONDS': '0',
        'PAYMENT_RECONCILE_BATCH': '50',
        'PAYMENT_QUERY_TIMEOUT_SECONDS': '5',
    })


def run_stages(gateway: FakeEpayGateway) -> Drill:
    """所有项目模块都必须在 :func:`isolated_environment` 之后才导入。"""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from gateway import saas
    from utils import (audit, payment, payment_providers, payment_reconcile,
                       payment_refund, payment_settings, store)
    from utils.payment_providers import EpayProvider

    drill = Drill()
    api = FastAPI()
    for path, methods in (('/api/payment/epay/notify', ['GET', 'POST']),
                          ('/api/payment/stripe/webhook', ['POST']),
                          ('/api/payment/callback', ['GET', 'POST'])):
        api.add_api_route(path, saas.api_payment_callback, methods=methods)
    client = TestClient(api)

    # Synthetic supply belongs only to the temporary drill database. Exercise
    # real allocation/Memory gates; never monkeypatch qualification to pass.
    for index in range(4):
        token = f'drill-only-account-{index}'
        store.upsert_account(token, plan_type='plus', status='healthy')
        store.set_memory_policy(token, {'status': 'ok', 'reason': 'drill_fixture_only',
            'settings': {'sunshine': False, 'moonshine': False}}, int(time.time()))

    def create_order(order_id, email):
        store.create_user_with_trial(email, password_hash='drill-only-not-a-login-hash',
                                     seed='drill-seed-' + order_id, status='active',
                                     trial_tier='plus', trial_total=0)
        store.create_order(order_id, email, 'plus-solo-1m', '99', status='pending',
                           payment_provider='epay', payment_method='alipay', currency='CNY')
        return store.get_order(order_id, strict=True)

    def signed_params(order_id, *, trade_no, money='99.00', method='alipay',
                      trade_status='TRADE_SUCCESS'):
        params = {'pid': DRILL_EPAY_PID, 'out_trade_no': order_id, 'trade_no': trade_no,
                  'type': method, 'trade_status': trade_status, 'money': money,
                  'sign_type': 'MD5'}
        params['sign'] = EpayProvider().sign(params)
        return params

    def notify(payload):
        return client.get('/api/payment/epay/notify', params=payload)

    # ---------------------------------------------------------------- S0 自检
    @drill.stage('S0  渠道适配层自检：出站 HTTP 与 Stripe 客户端可被构造')
    def _s0():
        notes = []
        for label, call in (('_http_get_json', lambda: payment_providers._http_get_json(
                                 gateway.url + '/api.php', {'act': 'order', 'out_trade_no': 'probe'})),
                            ('_stripe_client', payment_providers._stripe_client)):
            try:
                call()
                notes.append(f'{label} 正常')
            except Exception as exc:
                notes.append(f'{label} -> {type(exc).__name__}: {exc}')
        if any('正常' not in note for note in notes):
            raise AssertionError('；'.join(notes))
        return '；'.join(notes)

    # ---------------------------------------------------------------- S1 配置
    @drill.stage('S1  后台支付设置写入（真实 save 路径）并即时生效')
    def _s1():
        public = payment_settings.public()
        assert public['source'] == 'environment', public['source']
        saved = payment_settings.save({
            'revision': public['revision'],
            'payment_provider': 'epay', 'payment_currency': 'CNY',
            'payment_public_url': os.environ['PAYMENT_PUBLIC_URL'],
            'epay_url': gateway.url, 'epay_pid': DRILL_EPAY_PID, 'epay_key': DRILL_EPAY_KEY,
            'epay_methods': ['alipay', 'wxpay'],
            'epay_timezone': 'UTC',
            'stripe_secret_key': '', 'stripe_webhook_secret': '',
        })
        assert saved['source'] == 'database' and saved['revision'] != public['revision']
        methods = [m['value'] for m in payment.payment_methods()]
        assert methods == ['alipay', 'wxpay'], methods
        assert payment.get_provider('epay') is not None
        return f'配置来源 environment -> database，无重启生效；可用支付方式 {methods}'

    # ------------------------------------------------------------ S2 下单签名
    @drill.stage('S2  下单：服务端定价 + 签名 + 跳转地址可被网关复算')
    def _s2():
        order = create_order('ord_drill_buy', 'drill-buyer@example.com')
        provider = EpayProvider()
        began = provider.begin(order)
        parsed = urlsplit(began['redirect_url'])
        assert parsed.scheme == 'https' and parsed.netloc == urlsplit(gateway.url).netloc, began
        assert parsed.path == '/submit.php', parsed.path
        params = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        assert params['out_trade_no'] == 'ord_drill_buy'
        assert params['money'] == '99.00' and params['type'] == 'alipay', params
        assert params['notify_url'] == os.environ['PAYMENT_PUBLIC_URL'] + '/api/payment/epay/notify'
        assert params['sign'] == provider.sign(params), '网关无法复算跳转链接的签名'
        return f'跳转 {parsed.scheme}://{parsed.netloc}{parsed.path}，金额 {params["money"]}，签名可复算'

    # ------------------------------------------------------------ S3 回调结算
    @drill.stage('S3  回调验签通过 -> 结算 + 权益落地 + 渠道流水号落库')
    def _s3():
        gateway.set_paid('ord_drill_buy', trade_no='txn-drill-1', money='99.00')
        before = store.get_order('ord_drill_buy', strict=True)
        assert before['expires_at'] is None, '下单时不该已经算出有效期'
        response = notify(signed_params('ord_drill_buy', trade_no='txn-drill-1'))
        assert (response.status_code, response.text) == (200, 'success'), response.status_code
        after = store.get_order('ord_drill_buy', strict=True)
        assert after['status'] == 'paid', after['status']
        paid_at = gateway.orders['ord_drill_buy']['paid_at']
        assert after['verified_paid_at'] == paid_at, after['verified_paid_at']
        assert after['service_start_at'] == paid_at, after['service_start_at']
        assert after['expires_at'] == paid_at + 30 * 86400, after['expires_at']
        assert payment.settled_transaction('ord_drill_buy') == ('epay', 'txn-drill-1')
        assert [e for e in audit.recent() if e['action'] == 'payment.settled'
                and e['detail'].get('source') == 'provider_callback']
        return (f"订单 paid，有效期至 {time.strftime('%Y-%m-%d', time.localtime(after['expires_at']))}，"
                '审计记 source=provider_callback')

    @drill.stage('S4  重复回调幂等：成功返回且不重复延长有效期')
    def _s4():
        expiry = store.get_order('ord_drill_buy', strict=True)['expires_at']
        for _ in range(3):
            response = notify(signed_params('ord_drill_buy', trade_no='txn-drill-1'))
            assert (response.status_code, response.text) == (200, 'success'), response.status_code
            assert store.get_order('ord_drill_buy', strict=True)['expires_at'] == expiry
        settled = [e for e in audit.recent() if e['action'] == 'payment.settled']
        assert len(settled) == 1, f'payment.settled 记了 {len(settled)} 条'
        return '3 次重投全部 200 success，有效期不变，payment.settled 仅 1 条'

    @drill.stage('S5  重放防护：同一渠道流水号不能激活第二张单')
    def _s5():
        create_order('ord_drill_replay', 'drill-replay@example.com')
        response = notify(signed_params('ord_drill_replay', trade_no='txn-drill-1'))
        assert (response.status_code, response.text) == (400, 'fail'), response.status_code
        assert store.get_order('ord_drill_replay', strict=True)['status'] == 'pending'
        assert payment.settled_transaction('ord_drill_replay') is None
        reasons = [e['detail'].get('reason') for e in audit.recent()
                   if e['action'] == 'payment.callback_rejected']
        assert 'transaction_replay' in reasons, reasons
        return '第二张单保持 pending，流水号未绑定，审计 reason=transaction_replay'

    @drill.stage('S6  篡改 / 伪造签名 / 错商户号 / 未付款状态一律拒绝')
    def _s6():
        create_order('ord_drill_tamper', 'drill-tamper@example.com')
        honest = signed_params('ord_drill_tamper', trade_no='txn-drill-9')
        cases = {
            '伪造签名': {**honest, 'sign': '0' * 32},
            '事后篡改金额': {**honest, 'money': '1.00'},
            '事后篡改流水号': {**honest, 'trade_no': 'txn-drill-9x'},
            '别人的商户号': {**honest, 'pid': '999'},
            '未付款状态': {**honest, 'trade_status': 'WAIT_BUYER_PAY'},
        }
        observed = {}
        for label, payload in cases.items():
            observed[label] = notify(payload).status_code
        assert set(observed.values()) == {400}, observed
        assert store.get_order('ord_drill_tamper', strict=True)['status'] == 'pending'
        assert payment.settled_transaction('ord_drill_tamper') is None
        return '；'.join(f'{label} -> HTTP {code}' for label, code in observed.items())

    # ---------------------------------------------------- S7 掉单恢复（对账兜底）
    @drill.stage('S7  掉单恢复：回调丢失后由对账兜底主动查询渠道并补结算')
    def _s7():
        create_order('ord_drill_lost', 'drill-lost@example.com')
        gateway.set_paid('ord_drill_lost', trade_no='txn-drill-lost', money='99.00')
        summary = payment_reconcile.reconcile_pending_orders()
        assert summary['settled'] == 1, f'对账摘要 {summary}'
        order = store.get_order('ord_drill_lost', strict=True)
        assert order['status'] == 'paid'
        assert order['verified_paid_at'] == gateway.orders['ord_drill_lost']['paid_at']
        assert order['service_start_at'] == gateway.orders['ord_drill_lost']['paid_at']
        assert order['expires_at'] == order['service_start_at'] + 30 * 86400
        assert payment.settled_transaction('ord_drill_lost') == ('epay', 'txn-drill-lost')
        queries = gateway.requests_for('order')
        assert queries, '对账没有向渠道发起任何查询'
        return f'对账摘要 {summary}；渠道侧收到 act=order 查询 {len(queries)} 次'

    # ---------------------------------------------------------------- S8 退款
    @drill.stage('S8  退款：渠道确认退款成功 -> 权益回收 -> 订单置 refunded')
    def _s8():
        outcome = payment_refund.refund_order('ord_drill_buy', actor='drill')
        assert outcome['status'] == payment_refund.STATUS_REFUNDED, \
            f"{outcome['status']}: {outcome['reason']}"
        assert store.get_order('ord_drill_buy', strict=True)['status'] == 'refunded'
        assert gateway.refunds, '退款请求没有到达渠道'
        sent = gateway.refunds[-1]
        assert sent['money'] == '99.00' and sent['out_trade_no'] == 'ord_drill_buy', sent
        assert sent['sign'] == EpayProvider().sign(sent), '网关无法复算退款请求的签名'
        return (f"refund_no={outcome['refund_id']}，订单 refunded，"
                f'渠道侧收到 {len(gateway.refunds)} 笔退款请求且签名可复算')

    # ------------------------------------------------------ S9 密钥不落日志/审计
    @drill.stage('S9  凭据不泄漏：日志与审计中不出现商户密钥')
    def _s9():
        import contextlib
        import io
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer), contextlib.redirect_stderr(buffer):
            payment_reconcile.reconcile_pending_orders()
        leaked = [where for where, text in
                  (('audit', json.dumps(audit.recent(), ensure_ascii=False)),
                   ('stdout/stderr', buffer.getvalue()))
                  if DRILL_EPAY_KEY in text]
        assert not leaked, f'密钥出现在 {leaked}'
        return f'审计 {len(audit.recent())} 条记录与运行输出中均无密钥原文'

    return drill.run()


def main() -> int:
    workspace = Path(tempfile.mkdtemp(prefix='payment-switchover-drill-'))
    with FakeEpayGateway() as gateway:
        isolated_environment(workspace, gateway.url)
        drill = run_stages(gateway)

    print()
    print('=' * 78)
    print('支付切生产演练结果（本地隔离环境，未接触任何真实商户）')
    print('=' * 78)
    failed = 0
    for index, (name, ok, detail) in enumerate(drill.results, start=1):
        print(f'  [{"PASS" if ok else "FAIL"}] {index:>2}. {name}')
        if detail:
            print(f'          {detail}')
        failed += 0 if ok else 1
    print('-' * 78)
    print(f'  通过 {len(drill.results) - failed} / {len(drill.results)}'
          f'{"" if not failed else "   <- 失败阶段即上线前的待修清单"}')
    print(f'  隔离工作目录：{workspace}')
    return 1 if failed else 0


if __name__ == '__main__':
    raise SystemExit(main())
