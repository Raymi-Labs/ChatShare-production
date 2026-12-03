"""Bounded merchant query; no redirects, URL logging or browser-supplied facts."""
import json
import time
from urllib.parse import urlsplit

import httpx

from . import epay, requestctx


class QueryError(Exception):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def event(name, order_id='', reason='', **metrics):
    # All callers supply fixed classifications, never upstream exception text.
    print(json.dumps(dict(_time=time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
                         service='commercial-site', layer='site', kind='payment',
                         event=name, order_id=order_id, reason=reason,
                         request_id=requestctx.peek(), **metrics), separators=(',', ':')), flush=True)


def verified_result(settings, order, data):
    if not isinstance(data, dict):
        raise QueryError('invalid_response')
    if type(data.get('code')) is not int or data['code'] != 1:
        raise QueryError('order_not_found' if data.get('code') == -1 else 'provider_rejected')
    if str(data.get('pid')) != settings.epay_pid or data.get('out_trade_no') != order['id']:
        raise QueryError('identity_mismatch')
    if data.get('type') != settings.epay_method:
        raise QueryError('method_mismatch')
    try:
        amount = epay.cents(data.get('money'))
    except ValueError:
        raise QueryError('invalid_amount') from None
    if amount != order['price_cents']:
        raise QueryError('amount_mismatch')
    status = data.get('status')
    if type(status) not in (int, str):
        raise QueryError('invalid_status')
    if status in (0, '0'):
        return None
    if status not in (1, '1'):
        raise QueryError('payment_not_successful')
    txn = data.get('trade_no')
    if not isinstance(txn, str) or not txn or len(txn) > 128:
        raise QueryError('invalid_transaction')
    return txn, amount


class PaymentQuery:
    def __init__(self, settings):
        self.settings = settings

    async def query(self, order):
        cfg = self.settings
        url = urlsplit(cfg.epay_url)
        if url.scheme != 'https' or not url.hostname or url.username or url.password or url.query or url.fragment:
            raise QueryError('invalid_provider_url')
        # Use HTTPX's public transport interface directly: AsyncClient logs the
        # full credential-bearing query URL at INFO. Transport has no URL log,
        # proxy environment, cookies or redirect handling. TLS remains verified.
        request = httpx.Request('GET', cfg.epay_url.rstrip('/')+'/api.php',
            params=dict(act='order',pid=cfg.epay_pid,key=cfg.epay_key,out_trade_no=order['id']),
            headers={'Accept':'application/json'},
            extensions={'timeout':dict(connect=3,read=5,write=5,pool=3)})
        try:
            async with httpx.AsyncHTTPTransport(retries=0) as transport:
                response = await transport.handle_async_request(request)
                try:
                    if response.status_code != 200:
                        raise QueryError('provider_http_error')
                    raw = bytearray()
                    async for chunk in response.aiter_raw():
                        raw.extend(chunk)
                        if len(raw)>65536:raise QueryError('response_too_large')
                finally:
                    await response.aclose()
            try:
                data = json.loads(raw)
            except (ValueError, UnicodeError):
                raise QueryError('invalid_response') from None
            return verified_result(cfg, order, data)
        except httpx.HTTPError:
            raise QueryError('provider_unavailable') from None
