import asyncio
import smtplib
import ssl
import time
from email.message import EmailMessage

import httpx

from . import reqlog
from .requestctx import current_request_id
from .tracecontext import outbound_headers


class MirrorError(Exception):
    def __init__(self,code,status=503):self.code=code;self.status=status;super().__init__(code)

class MirrorClient:
    def __init__(self,settings):
        self.http=httpx.AsyncClient(base_url=settings.mirror_url.rstrip('/'),headers={'x-mirror-client':settings.mirror_client_id,'Authorization':'Bearer '+settings.mirror_secret},timeout=httpx.Timeout(15,connect=5),follow_redirects=False,trust_env=False)
    async def close(self):await self.http.aclose()
    async def call(self,method,path,**kwargs):
        # One request number from browser to control: forward the current one.
        headers={**kwargs.pop('headers',{}),**outbound_headers(current_request_id())}
        started=time.monotonic()
        try:r=await self.http.request(method,path,headers=headers,**kwargs)
        except httpx.HTTPError as exc:
            reqlog.note_upstream(0,int((time.monotonic()-started)*1000));raise MirrorError('mirror_unavailable') from exc
        # Control echoes which account/seat/slot served this call (logging v2); ids only, no secrets.
        reqlog.note_upstream(r.status_code,int((time.monotonic()-started)*1000),
            account_id=r.headers.get('x-cs-account-id',''),seat=r.headers.get('x-cs-seat',''),slot_id=r.headers.get('x-cs-slot-id',''))
        if r.status_code>=400:
            # Never forward upstream bodies or authentication details.
            if r.status_code==409 and path.endswith('/renewal-reservations'):
                try:code=r.json().get('detail')
                except (ValueError,AttributeError):code=None
                if code in ('renewal_original_account_occupied','renewal_requires_review','grant_changed'):
                    raise MirrorError(code,409)
            raise MirrorError('capacity_unavailable' if r.status_code==409 else 'mirror_rejected',r.status_code)
        try:return r.json()
        except ValueError as exc:raise MirrorError('mirror_invalid_response') from exc
    async def capacity(self,tier,pool_policy):return await self.call('GET','/v1/capacity',params=dict(tier=tier,pool_policy=pool_policy))
    async def reserve(self,subject_ref,tier,pool_policy,duration_seconds,request_key):return await self.call('POST','/v1/reservations',json=dict(subject_ref=subject_ref,tier=tier,pool_policy=pool_policy,duration_seconds=duration_seconds,request_key=request_key))
    async def activate(self,reservation_id,request_key):return await self.call('POST',f'/v1/reservations/{reservation_id}/activate',json=dict(request_key=request_key))
    async def renew(self,grant_id,duration_seconds,expected_expires_at,request_key):return await self.call('POST',f'/v1/grants/{grant_id}/renew',json=dict(duration_seconds=duration_seconds,expected_expires_at=expected_expires_at,request_key=request_key))
    async def compensate(self,grant_id,seconds,expected_expires_at,request_key,operator,reason):return await self.call('POST',f'/v1/grants/{grant_id}/compensate',json=dict(seconds=seconds,expected_expires_at=expected_expires_at,request_key=request_key,operator=operator,reason=reason))
    async def get_reservation(self,reservation_id):return await self.call('GET',f'/v1/reservations/{reservation_id}')
    async def get_renewal(self,grant_id,request_key):return await self.call('GET',f'/v1/grants/{grant_id}/renewals/{request_key}')
    async def get_grant(self,grant_id):return await self.call('GET',f'/v1/grants/{grant_id}')
    async def renewal_availability(self,grant_id):return await self.call('GET',f'/v1/grants/{grant_id}/renewal-availability')
    async def reserve_renewal(self,grant_id,duration_seconds,expected_expires_at,request_key):return await self.call('POST',f'/v1/grants/{grant_id}/renewal-reservations',json=dict(duration_seconds=duration_seconds,expected_expires_at=expected_expires_at,request_key=request_key))
    async def health(self,grant_id):return await self.call('GET',f'/v1/grants/{grant_id}/health')
    async def entry(self,grant_id):return await self.call('POST',f'/v1/grants/{grant_id}/entry')
    async def cancel(self,reservation_id):return await self.call('DELETE',f'/v1/reservations/{reservation_id}')
    async def ban_subject(self,subject,request_key):return await self.call('POST',f'/v1/subjects/{subject}/ban',json={'request_key':request_key})

class SMTPMailer:
    def __init__(self,settings):self.settings=settings
    async def send_code(self,email,code,purpose):
        s=self.settings
        if not s.smtp_host or not s.smtp_from:raise RuntimeError('mail_not_configured')
        msg=EmailMessage();msg['Subject']='ChatShare 邮箱验证码';msg['From']=s.smtp_from;msg['To']=email
        msg.set_content(f'你的验证码是：{code}\n10分钟内有效，仅用于本次身份验证。请勿向任何人透露。\n如果不是本人操作，请忽略。')
        def send():
            cls=smtplib.SMTP_SSL if s.smtp_ssl else smtplib.SMTP
            with cls(s.smtp_host,s.smtp_port,timeout=15) as client:
                if not s.smtp_ssl:client.starttls(context=ssl.create_default_context())
                if s.smtp_user:client.login(s.smtp_user,s.smtp_password)
                client.send_message(msg)
        await asyncio.to_thread(send)
