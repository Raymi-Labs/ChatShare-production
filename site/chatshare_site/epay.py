"""Old commercial ePay canonical signing protocol, isolated from old settings."""
import hashlib
import hmac
import re
from urllib.parse import urlencode


class PaymentRejected(ValueError):
    def __init__(self,reason):self.reason=reason;super().__init__('payment_rejected')

def sign(params,key):
    text='&'.join(f'{name}={params[name]}' for name in sorted(params) if name not in ('sign','sign_type') and params[name]!='')
    return hashlib.md5((text+key).encode()).hexdigest()

def money(cents):return f'{cents//100}.{cents%100:02d}'
def cents(text):
    # ePay drops trailing zeroes in callbacks; verify signs the original text.
    if not isinstance(text,str) or not re.fullmatch(r'[0-9]{1,9}(?:\.[0-9]{1,2})?',text):raise ValueError('payment_rejected')
    whole,_,frac=text.partition('.');return int(whole)*100+int(frac.ljust(2,'0'))

def payment_url(settings,order):
    if not all((settings.epay_url,settings.epay_pid,settings.epay_key)):return None
    params=dict(pid=settings.epay_pid,type=settings.epay_method,out_trade_no=order['id'],name=order['title'],money=money(order['price_cents']),currency='CNY',notify_url=settings.base_url.rstrip('/')+'/payments/epay/notify',return_url=settings.base_url.rstrip('/')+'/payments/epay/return')
    params['sign']=sign(params,settings.epay_key);params['sign_type']='MD5'
    return settings.epay_url.rstrip('/')+'/submit.php?'+urlencode(params)

def verify(settings,fields):
    if not settings.epay_key or not settings.epay_pid:raise PaymentRejected('provider_not_configured')
    if not all(isinstance(k,str) and isinstance(v,str) and len(v)<=2048 for k,v in fields.items()):raise PaymentRejected('invalid_fields')
    signature=fields.get('sign','')
    if not re.fullmatch('[0-9a-f]{32}',signature) or fields.get('sign_type','MD5')!='MD5' or not hmac.compare_digest(sign(fields,settings.epay_key),signature):raise PaymentRejected('invalid_signature')
    if fields.get('pid')!=settings.epay_pid:raise PaymentRejected('merchant_mismatch')
    if fields.get('trade_status')!='TRADE_SUCCESS':raise PaymentRejected('payment_not_successful')
    if fields.get('type')!=settings.epay_method:raise PaymentRejected('method_mismatch')
    order_id=fields.get('out_trade_no','');txn=fields.get('trade_no','')
    if not order_id or not txn or len(order_id)>128 or len(txn)>128:raise PaymentRejected('invalid_reference')
    try:amount=cents(fields.get('money',''))
    except ValueError:raise PaymentRejected('invalid_amount') from None
    return order_id,txn,amount
