"""支付配置：环境变量提供初值，后台保存的完整快照优先；不缓存密钥。"""
import json
import uuid

from utils import configs, store

KEY = 'payment:settings:v1'
FIELDS = ('payment_provider', 'payment_currency', 'payment_public_url', 'epay_url',
          'epay_pid', 'epay_key', 'epay_methods', 'epay_timezone', 'stripe_secret_key', 'stripe_webhook_secret')
SECRETS = ('epay_key', 'stripe_secret_key', 'stripe_webhook_secret')


class SettingsError(ValueError):
    pass


class SettingsConflict(SettingsError):
    pass


def _record():
    store.init_db()
    raw = store.get_meta(KEY, strict=True)
    if raw is None:
        return {k: '' if k == 'epay_timezone' else getattr(configs, k) for k in FIELDS}, '', raw
    try:
        record = json.loads(raw)
        values = record['values']
        if isinstance(values, dict) and set(values) == set(FIELDS) - {'epay_timezone'}:
            values = {**values, 'epay_timezone': ''}
        if set(values) != set(FIELDS) or not isinstance(record['revision'], str):
            raise ValueError()
        if any(not isinstance(values[k], str) for k in FIELDS if k != 'epay_methods'):
            raise ValueError()
        if not isinstance(values['epay_methods'], list) or not all(isinstance(m, str) for m in values['epay_methods']):
            raise ValueError()
        return values, record['revision'], raw
    except (ValueError, TypeError, KeyError):
        raise store.StoreError('payment settings corrupted') from None


def current():
    return _record()[0]


def public():
    values, revision, _ = _record()
    return _public(values, revision)


def _public(values, revision):
    return {**{k: v for k, v in values.items() if k not in SECRETS},
            'secrets_configured': {k: bool(values[k]) for k in SECRETS},
            'revision': revision, 'source': 'database' if revision else 'environment'}


def save(payload):
    if not isinstance(payload, dict) or set(payload) - set(FIELDS) - {'revision', 'clear_secrets'}:
        raise SettingsError('支付设置格式不正确')
    values, revision, raw = _record()
    if payload.get('revision') != revision:
        raise SettingsConflict('设置已被其他管理员修改，请重新加载后再保存')
    clear = payload.get('clear_secrets', [])
    if not isinstance(clear, list) or any(k not in SECRETS for k in clear):
        raise SettingsError('清除密钥选项不正确')
    for key in FIELDS:
        if key not in payload:
            continue
        value = payload[key]
        if key == 'epay_methods':
            if not isinstance(value, list) or any(m not in ('alipay', 'wxpay') for m in value):
                raise SettingsError('请选择有效的易支付方式')
            values[key] = list(dict.fromkeys(value))
        else:
            if not isinstance(value, str) or len(value) > 2048 or any(ord(c) < 32 for c in value):
                raise SettingsError('配置内容格式不正确')
            value = value.strip()
            if key not in SECRETS or value:
                values[key] = value
    for key in clear:
        if payload.get(key):
            raise SettingsError('不能同时填写和清除同一密钥')
        values[key] = ''
    providers = [p.strip() for p in values['payment_provider'].split(',') if p.strip()]
    if any(p not in ('epay', 'stripe') for p in providers):
        raise SettingsError('后台仅支持易支付和 Stripe')
    values['payment_provider'] = ','.join(dict.fromkeys(providers))
    if values['payment_currency'] != 'CNY':
        raise SettingsError('当前商城仅支持人民币 CNY')
    from utils.payment_providers import valid_url, EpayProvider, StripeProvider
    for key in ('payment_public_url', 'epay_url'):
        values[key] = values[key].rstrip('/')
        if values[key] and not valid_url(values[key]):
            raise SettingsError('网站和网关地址须为 HTTPS 地址，不能包含查询参数或账号密码')
    for key, prefix in (('stripe_secret_key', ('sk_', 'rk_')), ('stripe_webhook_secret', ('whsec_',))):
        if values[key] and not values[key].startswith(prefix):
            raise SettingsError('Stripe API 密钥或 Webhook 签名密钥格式不正确')
    for name, cls, label in (('epay', EpayProvider, '易支付'), ('stripe', StripeProvider, 'Stripe')):
        if name in providers and not cls(values).configured():
            raise SettingsError(f'启用{label}前，请填写网站地址、商户配置及至少一种支付方式')
    if values['epay_timezone']:
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
        try:
            ZoneInfo(values['epay_timezone'])
        except (ValueError, ZoneInfoNotFoundError):
            raise SettingsError('请填写有效的 IANA 时区，例如 Asia/Shanghai；不确定时请留空') from None
    next_revision = uuid.uuid4().hex
    updated = json.dumps({'revision': next_revision, 'values': values}, ensure_ascii=False)
    if not store.compare_and_set_meta(KEY, raw, updated):
        raise SettingsConflict('设置已被其他管理员修改，请重新加载后再保存')
    return _public(values, next_revision)
