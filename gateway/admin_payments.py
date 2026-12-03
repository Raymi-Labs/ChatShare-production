"""后台支付设置：管理员认证、CSRF 和脱敏响应。"""
import hashlib
import hmac
import secrets
import time

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse

from utils import audit, payment_settings, store


def _auth(request):
    from gateway import admin
    admin.require_admin_auth(request)
    return admin.get_current_admin_token(request)


def _csrf(secret):
    payload = f'{int(time.time())}.{secrets.token_hex(16)}'
    signature = hmac.new(secret.encode(), ('payment-settings:' + payload).encode(), hashlib.sha256).hexdigest()
    return payload + '.' + signature


def _check_csrf(secret, token):
    try:
        stamp, nonce, signature = token.split('.')
        expected = hmac.new(secret.encode(), ('payment-settings:' + stamp + '.' + nonce).encode(), hashlib.sha256).hexdigest()
        valid = 0 <= time.time() - int(stamp) <= 3600 and hmac.compare_digest(expected, signature)
    except (ValueError, TypeError):
        valid = False
    if not valid:
        raise HTTPException(403, '页面验证已过期，请重新加载后保存')


def _response(data, secret):
    return JSONResponse({**data, 'csrf_token': _csrf(secret)}, headers={'Cache-Control': 'no-store'})


async def page(request: Request):
    from app import templates
    from gateway import admin
    try:
        _auth(request)
    except HTTPException as exc:
        if exc.status_code == 401:
            return RedirectResponse(admin.admin_login_path(), status_code=302)
        raise
    return templates.TemplateResponse('admin_payments.html',
                                      {'request': request, 'api_prefix': admin.api_prefix},
                                      headers={'Cache-Control': 'no-store'})


async def data(request: Request):
    secret = _auth(request)
    try:
        return _response(payment_settings.public(), secret)
    except store.StoreError:
        raise HTTPException(503, '支付设置读取失败，请稍后重试') from None


async def save(request: Request):
    secret = _auth(request)
    _check_csrf(secret, request.headers.get('x-payment-csrf', ''))
    if request.headers.get('content-type', '').split(';')[0] != 'application/json':
        raise HTTPException(400, '请以 JSON 格式提交设置')
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > 16384:
            raise HTTPException(413, '支付设置内容过大')
    try:
        import json
        payload = json.loads(body)
    except (ValueError, UnicodeError):
        raise HTTPException(400, '支付设置格式不正确') from None
    try:
        result = payment_settings.save(payload)
    except payment_settings.SettingsConflict as exc:
        raise HTTPException(409, str(exc)) from None
    except payment_settings.SettingsError as exc:
        raise HTTPException(400, str(exc)) from None
    except store.StoreError:
        raise HTTPException(503, '保存失败，原配置未变，请稍后重试') from None
    audit.record('payment.settings_updated', detail={'providers': result['payment_provider']})
    return _response(result, secret)
