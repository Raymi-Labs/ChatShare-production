import os
import re
from dataclasses import dataclass, fields
from urllib.parse import urlsplit


@dataclass(frozen=True)
class Settings:
    database_path: str = '/state/business.sqlite3'
    base_url: str = ''
    session_secret: str = ''
    epay_url: str = ''
    epay_pid: str = ''
    epay_key: str = ''
    epay_method: str = 'alipay'
    mirror_url: str = ''
    mirror_entry_origin: str = ''
    mirror_client_id: str = ''
    mirror_secret: str = ''
    smtp_host: str = ''
    smtp_port: int = 465
    smtp_user: str = ''
    smtp_password: str = ''
    smtp_from: str = ''
    smtp_ssl: bool = True
    secure_cookies: bool = True
    testing: bool = False
    reconcile_interval: int = 15
    payment_query_enabled: bool = True
    admin_emails: str = ''
    # Logging v2 acceptance only: GET /__fault/500 raises, to prove the error
    # page shows a number that finds the full trace. Refused outside acceptance.
    fault_probe: bool = False
    # Logging v2 append-only audit file; default: audit.sqlite3 next to the business DB.
    audit_path: str = ''
    management_commercial_url: str = ''
    management_commercial_key: str = ''
    management_public_url: str = ''
    management_public_key: str = ''
    management_public_read_key: str = ''
    management_public_write_key: str = ''
    management_bot_token_sha256: str = ''
    management_disabled_identity_ids: str = ''
    management_skill_operator_ids: str = ''
    management_qa_enabled: bool = False
    ops_report_dir: str = ''
    qa_seat_offer_file: str = ''
    qa_seat_subject: str = ''
    public_signin_origin: str = ''
    public_signin_key: str = ''
    public_signin_quota: bool = False

    @classmethod
    def load(cls, values=None):
        if isinstance(values, cls):
            values.validate();return values
        if values is None:
            values = {}
            for f in fields(cls):
                raw=os.environ.get('CHATSHARE_'+f.name.upper())
                if raw is not None:
                    values[f.name]=raw.lower() in ('1','true','yes') if f.type is bool else int(raw) if f.type is int else raw
        allowed={f.name for f in fields(cls)}
        result=cls(**{k:v for k,v in values.items() if k in allowed})
        result.validate()
        return result

    def validate(self):
        if self.management_public_write_key and (len(self.management_public_write_key)<32
                or self.management_public_write_key in (self.management_public_key,self.management_public_read_key)):
            raise ValueError('distinct public writer key required')
        if self.management_qa_enabled and not self.testing and self.base_url.rstrip('/')!='https://chatshare.tv':
            raise ValueError('QA runner is only called from the commercial owner')
        if self.management_bot_token_sha256 and not re.fullmatch(r'[a-f0-9]{64}',self.management_bot_token_sha256):
            raise ValueError('invalid management bot token digest')
        disabled = self.identity_ids(self.management_disabled_identity_ids)
        operators = self.identity_ids(self.management_skill_operator_ids)
        if disabled & operators:
            raise ValueError('disabled management identity cannot be a skill operator')
        if self.qa_seat_offer_file or self.qa_seat_subject:
            if (self.base_url!='https://site.acceptance.chat.chatshare.tv'
                    or self.qa_seat_offer_file!='/run/chatshare-qa/offer.json'
                    or not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', self.qa_seat_subject)):
                raise ValueError('QA seat is only available on the exact acceptance origin')
        if self.public_signin_origin or self.public_signin_key:
            u=urlsplit(self.public_signin_origin)
            if (u.scheme!='https' or not u.hostname or u.username or u.password
                    or self.public_signin_origin!='https://'+u.netloc
                    or self.public_signin_origin==self.base_url.rstrip('/')
                    or len(self.public_signin_key.encode())<32):
                raise ValueError('invalid public sign-in configuration')
        if len(self.session_secret)<32: raise ValueError('session_secret must contain at least 32 characters')
        if not self.base_url or urlsplit(self.base_url).scheme not in ('http','https'): raise ValueError('base_url required')
        if self.epay_method not in ('alipay','wxpay'): raise ValueError('unsupported epay method')
        if self.fault_probe and not self.testing and 'acceptance' not in (urlsplit(self.base_url).hostname or ''):
            raise ValueError('fault_probe is only allowed on an acceptance host')
        if not self.testing:
            if not self.secure_cookies or urlsplit(self.base_url).scheme!='https': raise ValueError('HTTPS and secure cookies required')
            for name in ('mirror_url','mirror_entry_origin','mirror_client_id','mirror_secret','epay_url','epay_pid','epay_key','smtp_host','smtp_from'):
                if not getattr(self,name): raise ValueError(name+' is required')
            for name in ('epay_url','mirror_entry_origin'):
                value=getattr(self,name)
                if value and urlsplit(value).scheme!='https': raise ValueError(name+' must use HTTPS')

    @staticmethod
    def identity_ids(value):
        ids = frozenset(value.split(',')) if value else frozenset()
        if any(not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', x) for x in ids):
            raise ValueError('invalid management identity list')
        return ids
