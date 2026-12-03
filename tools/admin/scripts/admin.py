#!/usr/bin/env python3
"""Credential-free ChatShare administrator client (Python 3.10+, stdlib only)."""
import argparse
import contextlib
import getpass
import hashlib
import http.cookiejar
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

SOURCES = ('public-business', 'public-pool', 'commercial-business', 'commercial-pool')
SECRET_KEYS = {'password', 'session_token', 'proxy_url', 'csrf_token', 'cookie', 'ticket', 'entry_url'}
# Low-impact exceptions only. Unknown actions must not inherit write access.
LEGACY_APPLY = {('accounts','note'), ('feedback','status'), ('migration','review')}

class Failure(Exception):
    pass

def emit(value):
    print(json.dumps(value, ensure_ascii=False, indent=2))

def safe(value):
    if isinstance(value, dict):
        return {k: ('[REDACTED]' if k.lower() in SECRET_KEYS else safe(v)) for k, v in value.items()}
    if isinstance(value, list):
        return [safe(v) for v in value]
    return value

def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()

def private_read(path):
    path = Path(path).expanduser()
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
        raise Failure('private_file_required: 文件须为普通文件且权限为 600')
    return path.read_text()

def private_write(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.is_symlink():
        raise Failure('symlink_rejected')
    fd, temporary = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, 'w') as stream:
            stream.write(value)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)

def origin(value):
    p = urllib.parse.urlsplit(value)
    local = p.hostname in ('127.0.0.1', 'localhost', '::1')
    if p.username or p.password or p.query or p.fragment or p.path not in ('', '/') or not p.hostname or (p.scheme != 'https' and not (p.scheme == 'http' and local)):
        raise Failure('invalid_origin: 只接受 HTTPS 站点根地址；本地测试可使用回环 HTTP')
    return value.rstrip('/')

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None

class Client:
    def __init__(self, base, directory):
        self.base = origin(base)
        self.directory = Path(directory).expanduser()
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self.directory.is_symlink() or self.directory.stat().st_mode & 0o077:
            raise Failure('private_state_directory_required: 会话目录权限须为 700')
        self.cookies_path = self.directory / 'cookies.json'
        self.jar = http.cookiejar.CookieJar()
        self.csrf = ''
        self.actor = ''
        if self.cookies_path.exists():
            saved = json.loads(private_read(self.cookies_path))
            if saved['origin'] != self.base:
                raise Failure('session_origin_mismatch: 不同环境使用不同 --state-dir')
            for item in saved['cookies']:
                self.jar.set_cookie(http.cookiejar.Cookie(**item))
        # Never follow a redirect carrying credentials. Network errors are not retried.
        self.opener = urllib.request.build_opener(NoRedirect(), urllib.request.HTTPCookieProcessor(self.jar))

    def save(self):
        names = ('version', 'name', 'value', 'port', 'port_specified', 'domain', 'domain_specified', 'domain_initial_dot', 'path', 'path_specified', 'secure', 'expires', 'discard', 'comment', 'comment_url', 'rfc2109')
        cookies = [{**{k: getattr(c, k) for k in names}, 'rest': c._rest} for c in self.jar]
        private_write(self.cookies_path, json.dumps({'origin': self.base, 'cookies': cookies}))

    def request(self, path, payload=None, binary=False, *, timeout=30):
        if not path.startswith('/api/') or path.startswith('//'):
            raise Failure('invalid_path')
        headers = {'Accept': 'application/json', 'User-Agent': 'ChatShareAdminSkill/1'}
        data = None
        if payload is not None:
            headers.update({'Content-Type': 'application/json', 'x-csrf-token': self.csrf, 'Origin': self.base})
            data = json.dumps(payload).encode()
        request = urllib.request.Request(self.base + path, data=data, headers=headers)
        try:
            with self.opener.open(request, timeout=timeout) as response:
                raw = response.read(4 * 1024 * 1024 + 1)
                if len(raw) > 4 * 1024 * 1024:
                    raise Failure('response_too_large')
                result = raw if binary else json.loads(raw)
            self.save()
            return result
        except urllib.error.HTTPError as exc:
            # Do not print response bodies, headers, URLs or secret-bearing exceptions.
            try:
                body = json.loads(exc.read(8192))
                code = body.get('error', '')
                code = code if isinstance(code, str) and re.fullmatch(r'[a-z0-9_]{1,80}', code) else 'request_rejected'
            except (ValueError, AttributeError):
                code = 'request_rejected'
            raise Failure(f'HTTP {exc.code}: {code}; 写请求结果请核对操作编号，不自动重试') from None
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            raise Failure('transport_or_response_error: 请求结果未知；检查网络并按原操作编号查询') from None

    def session(self, require_admin=True):
        value = self.request('/api/session')
        self.csrf = value['csrf_token']
        user = value.get('user')
        if require_admin and (not user or not user.get('is_admin')):
            raise Failure('administrator_login_required')
        self.actor = user['id'] if user else ''
        return value

    def login(self, username, password):
        self.session(False)
        value = self.request('/api/auth/login', {'email': username, 'password': password})
        self.csrf = value['csrf_token']
        if not value.get('user', {}).get('is_admin'):
            self.request('/api/auth/logout', {})
            raise Failure('administrator_required: 普通用户登录已退出')
        self.actor = value['user']['id']
        return {'authenticated': True, 'administrator': True, 'origin': self.base}

    def catalog(self):
        return safe(self.request('/api/manage/catalog'))

    def health_check(self, source, target):
        if source not in ('public-pool', 'commercial-pool') or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}',target):
            raise Failure('invalid_health_target')
        policy = self.catalog().get('capabilities', {})
        prefix = '/api/manage/skill' if policy.get('skill_operator') is True else '/api/manage'
        result = self.request(f'{prefix}/{source}/accounts/{target}/health-probe', {}, timeout=56)
        if (result.get('account_id') != target
                or result.get('probe_status') not in ('observed','inconclusive','not_run')):
            raise Failure('invalid_health_response')
        return {**{k: result[k] for k in ('account_id','state','probe_status','checked_at',
                  'page_status','api_status','signed_in','identity_state','tier_state') if k in result},
                'source': source}

    def support_case(self, key, hours=72):
        key = key.strip()
        if (len(key)>254 or not re.fullmatch(r'(?:[A-Za-z0-9_-]{6,128}|[^\s@]+@[^\s@]+\.[^\s@]+)',key)
                or type(hours) is not int or not 1<=hours<=336):
            raise Failure('invalid_support_lookup')
        result = self.request('/api/manage/support-case',dict(key=key,hours=hours),timeout=20)
        if not isinstance(result,dict) or not isinstance(result.get('sources'),dict):
            raise Failure('invalid_support_response')
        return result

    def qa_seat(self, action, run_id, account_id=None, credentials=None):
        if (self.base != 'https://chatshare.tv' or action not in ('open','close','status')
                or not re.fullmatch(r'[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}',run_id)):
            raise Failure('invalid_qa_request')
        if self.catalog().get('capabilities', {}).get('skill_qa_seat') is not True:
            raise Failure('qa_runner_not_enabled')
        data = {}
        if action=='open':
            if not account_id or not re.fullmatch(r'[A-Za-z0-9_-]{1,80}',account_id):
                raise Failure('exact_account_required')
            result = acceptance_password_preflight('https://site.acceptance.chat.chatshare.tv',credentials)
            if not result['borrow_subject_verified']:
                raise Failure('wy_borrow_subject_not_verified')
            data['account_id'] = account_id
        elif account_id:
            raise Failure('invalid_qa_request')
        reply = self.request(f'/api/manage/skill/qa-seat/{run_id}/{action}',data,timeout=42)
        if reply.get('run_id')!=run_id:
            raise Failure('invalid_qa_response')
        return {k:reply[k] for k in ('state','run_id','account_id','expires_at') if k in reply}

    def listing(self, source, resource, q='', page=1):
        if source not in SOURCES or not re.fullmatch(r'[a-z-]{1,40}', resource):
            raise Failure('invalid_resource')
        return self.request(f'/api/manage/{source}/data/{resource}?' + urllib.parse.urlencode({'q': q, 'page': page}))

    def record(self, source, resource, target):
        page = 1
        while page <= 100:
            data = self.listing(source, resource, target, page)
            found = [r for r in data['rows'] if r['_id'] == target]
            if len(found) == 1:
                return found[0], data
            if page * data['page_size'] >= data['total']:
                break
            page += 1
        raise Failure('exact_target_not_found: 请提供完整 ID，不能用昵称或邮箱代替目标 ID')

    def prepare(self, source, resource, target, action, reason, values, secret_files=None):
        if not isinstance(values, dict) or not reason.strip():
            raise Failure('values_object_and_reason_required')
        if SECRET_KEYS.intersection(values):
            raise Failure('secret_values_require_file: 使用 --secret-file 字段=路径，不把秘密放入参数或计划')
        row, listing = self.record(source, resource, target) if target else ({}, self.listing(source, resource))
        if action not in listing.get('actions' if target else 'create_actions', []):
            raise Failure('action_not_available: 当前服务未开放该动作')
        if action == 'compensate':
            values = {**values, 'expected_expires_at': row['expires_at']}
        refs = {}
        for key, path in (secret_files or {}).items():
            if key not in ('session_token', 'proxy_url'):
                raise Failure('unsupported_secret_field')
            content = private_read(path).strip()
            refs[key] = {'path': str(Path(path).expanduser().resolve()), 'sha256': hashlib.sha256(content.encode()).hexdigest()}
        op = uuid.uuid4().hex
        payload = dict(operation_id=op, resource=resource, target=target, action=action, reason=reason, version=row.get('_version', ''), values=values)
        plan = dict(origin=self.base, actor=self.actor, source=source, payload=payload, secret_files=refs, before=safe(row), phase='prepared')
        plan['fingerprint'] = digest({k: plan[k] for k in ('origin','actor','source','payload','secret_files')})
        private_write(self.directory / (op + '.json'), json.dumps(plan, ensure_ascii=False))
        return dict(operation_id=op, source=source, resource=resource, target=target, action=action, reason=reason, before=safe(row), values=safe(values), secret_fields=list(refs), confirmation=plan['fingerprint'])

    def plan(self, op):
        if not re.fullmatch(r'[a-f0-9]{32}', op):
            raise Failure('invalid_operation_id')
        plan = json.loads(private_read(self.directory / (op + '.json')))
        if plan['origin'] != self.base or plan['actor'] != self.actor:
            raise Failure('plan_identity_mismatch')
        if digest({k: plan[k] for k in ('origin','actor','source','payload','secret_files')}) != plan['fingerprint']:
            raise Failure('plan_changed')
        return plan

    def status(self, op):
        plan = self.plan(op)
        if self.catalog().get('capabilities', {}).get('exact_operation_status') is True:
            try:
                row = self.request(f"/api/manage/{plan['source']}/operations/{op}")
            except Failure as exc:
                if not str(exc).startswith('HTTP 404:'):
                    raise
                row = None
            evidence = None
            payload = plan['payload']
            if row and row['state'] == 'applied' and (resource := {
                    'archive': 'archived-' + payload['resource'], 'note': payload['resource'],
                    'status': payload['resource'], 'review': payload['resource']}.get(payload['action'])):
                try:
                    current = self.record(plan['source'], resource, payload['target'])[0]
                    evidence = {'readback': 'confirmed' if payload['action']=='archive' or
                                all(current.get(k)==v for k,v in payload['values'].items()) else 'target_changed'}
                except Failure:
                    evidence = {'readback': 'unavailable'}
            return {'operation_id': op, 'local_phase': plan['phase'], 'server_record': row,
                    'evidence': evidence,
                    'last_result': plan.get('result'),
                    'note': 'queued 仅代表入队；无记录或 unknown 不代表可以重发。按操作编号回查。'}
        rows = self.listing('commercial-business', 'audit', op)['rows']
        rows = [r for r in rows if r.get('operation_id') == op and r.get('actor') == 'admin:' + self.actor and r.get('source') == plan['source']]
        return {'operation_id': op, 'local_phase': plan['phase'], 'audit': rows, 'last_result': plan.get('result'), 'note': 'queued 仅代表入队；用 job_id 查询 imports/operations，或回查订单。unknown 不等于失败。'}

    def apply(self, op, confirmation, retry=False):
        plan = self.plan(op)
        if confirmation != plan['fingerprint']:
            raise Failure('confirmation_mismatch')
        if plan['phase'] != 'prepared' and not retry:
            return self.status(op)  # Never automatically replay an uncertain or completed write.
        policy = self.catalog().get('capabilities', {})
        if policy.get('skill_policy') is True:
            if policy.get('skill_operator') is not True:
                raise Failure('skill_operator_required: 使用该环境的独立管理 Skill 身份')
            if [plan['source'], plan['payload']['resource'], plan['payload']['action']] not in policy.get('skill_actions', []):
                raise Failure('human_dashboard_required: 当前动作未被服务端预授权')
            prefix = '/api/manage/skill'
        else:
            if (plan['payload']['resource'], plan['payload']['action']) not in LEGACY_APPLY:
                raise Failure('human_dashboard_required: 当前动作需要由人到后台确认执行')
            prefix = '/api/manage'
        payload = {**plan['payload'], 'values': dict(plan['payload']['values'])}
        for key, ref in plan['secret_files'].items():
            value = private_read(ref['path']).strip()
            if hashlib.sha256(value.encode()).hexdigest() != ref['sha256']:
                raise Failure('secret_file_changed: 重新准备并确认')
            payload['values'][key] = value
        plan['phase'] = 'submitted'
        location = self.directory / (op + '.json')
        private_write(location, json.dumps(plan, ensure_ascii=False))
        result = self.request(f"{prefix}/{plan['source']}/operations", payload)
        plan.update(phase='responded', result=safe(result))
        private_write(location, json.dumps(plan, ensure_ascii=False))
        return safe(result)


def acceptance_password_preflight(base, credentials_file=None, *, candidate=None):
    allowed = ('https://chatshare.tv', 'https://site.acceptance.chat.chatshare.tv')
    base = origin(base)
    if base not in allowed:
        raise Failure('unsupported_acceptance_origin')
    cred = candidate if candidate is not None else json.loads(private_read(credentials_file))
    if cred.get('origin', base) != base:
        raise Failure('credential_origin_mismatch')
    email = cred.get('username')
    password = cred.get('password')
    if (not isinstance(email, str) or not re.fullmatch(r'wy[^@\s]*@[^@\s]+', email, re.I)
            or not isinstance(password, str) or not password):
        raise Failure('wy_test_credentials_required')
    with tempfile.TemporaryDirectory(prefix='chatshare-acceptance-') as directory:
        c = Client(base, directory)
        logged_in = False
        try:
            c.session(False)
            auth = c.request('/api/auth/login', {'email': email, 'password': password})
            c.csrf = auth['csrf_token']
            logged_in = bool(auth.get('user'))
            if (not logged_in or auth['user'].get('email', '').lower() != email.lower()
                    or auth['user'].get('is_admin')):
                raise Failure('unexpected_test_identity')
            entitlements = c.request('/api/entitlements')['entitlements']
            borrow_ready = False
            if base != 'https://chatshare.tv':
                try:
                    seat = c.request('/api/acceptance/runtime-seat/status')
                    borrow_ready = seat.get('wy_subject_confirmed') is True and seat.get('single_use') is True
                except Failure as exc:
                    if not str(exc).startswith(('HTTP 403:', 'HTTP 404:')):
                        raise
            now = int(time.time())
            eligible = [r for r in entitlements if r.get('status') == 'active'
                        and type(r.get('expires_at')) is int and r['expires_at'] > now
                        and r.get('tier') in ('plus', 'pro')]
        finally:
            if logged_in:
                reply = c.request('/api/auth/logout', {})
                if reply.get('user') is not None:
                    raise Failure('test_logout_unconfirmed')
        return {'origin': base, 'password_login': True, 'logout': True,
                'active_paid_tiers': sorted({r['tier'] for r in eligible}),
                'borrow_subject_verified': borrow_ready,
                'status': ('browser_required' if eligible else 'borrow_offer_required' if borrow_ready
                           else 'blocked_no_active_entitlement'),
                'end_to_end': 'not_run'}


@contextlib.contextmanager
def locked(directory):
    import fcntl
    directory = Path(directory).expanduser()
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    if directory.is_symlink() or directory.stat().st_mode & 0o077:
        raise Failure('private_state_directory_required')
    fd = os.open(directory / '.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Failure('client_busy: 同一会话已有操作运行') from None
        yield
    finally:
        os.close(fd)

def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--base-url', default='https://chatshare.tv')
    p.add_argument('--state-dir', default=str(Path.home() / '.local/state/chatshare-admin/production'))
    sub = p.add_subparsers(dest='command', required=True)
    login = sub.add_parser('login'); login.add_argument('--credentials-file')
    sub.add_parser('whoami'); sub.add_parser('catalog'); sub.add_parser('logout')
    ls = sub.add_parser('list'); ls.add_argument('source', choices=SOURCES); ls.add_argument('resource'); ls.add_argument('--query', default=''); ls.add_argument('--page', type=int, default=1)
    get = sub.add_parser('get'); get.add_argument('source', choices=SOURCES); get.add_argument('resource'); get.add_argument('target')
    probe = sub.add_parser('health-check'); probe.add_argument('source', choices=('public-pool','commercial-pool')); probe.add_argument('target')
    prep = sub.add_parser('prepare'); prep.add_argument('source', choices=SOURCES); prep.add_argument('resource'); prep.add_argument('action'); prep.add_argument('--target', default=''); prep.add_argument('--reason', required=True); prep.add_argument('--values', default='{}'); prep.add_argument('--secret-file', action='append', default=[])
    apply = sub.add_parser('apply'); apply.add_argument('operation_id'); apply.add_argument('--confirm', required=True); apply.add_argument('--retry', action='store_true')
    status = sub.add_parser('status'); status.add_argument('operation_id')
    case = sub.add_parser('support-case'); case.add_argument('key'); case.add_argument('--hours',type=int,default=72)
    feedback = sub.add_parser('feedback'); feedback.add_argument('ticket')
    image = sub.add_parser('feedback-image'); image.add_argument('image_id'); image.add_argument('--output', required=True)
    entry = sub.add_parser('access-entry'); entry.add_argument('grant_id'); entry.add_argument('--output', required=True)
    qa = sub.add_parser('acceptance-preflight'); qa.add_argument('--credentials-file')
    sub.add_parser('acceptance-register', help='verify WY and save an origin-bound secret in private state')
    lease = sub.add_parser('qa-seat'); lease.add_argument('action',choices=('open','close','status'))
    lease.add_argument('run_id'); lease.add_argument('--account-id')
    lease.add_argument('--credentials-file',default=str(Path.home()/'.local/state/chatshare-admin/acceptance/wy-resource.json'))
    args = p.parse_args()
    try:
        if args.command in ('acceptance-preflight','acceptance-register'):
            with locked(args.state_dir):
                location = Path(args.state_dir).expanduser() / 'wy-resource.json'
                if args.command == 'acceptance-register':
                    if location.exists() or location.is_symlink():
                        raise Failure('wy_resource_already_registered')
                    candidate = dict(origin=origin(args.base_url),
                        username=input('WY 测试邮箱: ').strip(), password=getpass.getpass('密码（不回显）: '))
                    result = acceptance_password_preflight(args.base_url, candidate=candidate)
                    private_write(location, json.dumps(candidate))
                    result['registered'] = True
                else:
                    result = acceptance_password_preflight(args.base_url, args.credentials_file or location)
                emit(result)
            return
        with locked(args.state_dir):
            c = Client(args.base_url, args.state_dir)
            if args.command == 'login':
                if args.credentials_file:
                    cred = json.loads(private_read(args.credentials_file))
                    result = c.login(cred['username'], cred['password'])
                else:
                    result = c.login(input('管理员账号: ').strip(), getpass.getpass('密码（不回显）: '))
            else:
                session = c.session()
                if args.command == 'whoami': result = {'user': session['user'], 'origin': c.base}
                elif args.command == 'catalog': result = c.catalog()
                elif args.command == 'list': result = c.listing(args.source, args.resource, args.query, args.page)
                elif args.command == 'get': result = c.record(args.source, args.resource, args.target)[0]
                elif args.command == 'health-check': result = c.health_check(args.source, args.target)
                elif args.command == 'prepare': result = c.prepare(args.source, args.resource, args.target, args.action, args.reason, json.loads(args.values), dict(v.split('=', 1) for v in args.secret_file))
                elif args.command == 'apply': result = c.apply(args.operation_id, args.confirm, args.retry)
                elif args.command == 'status': result = c.status(args.operation_id)
                elif args.command == 'support-case': result = c.support_case(args.key,args.hours)
                elif args.command == 'qa-seat': result = c.qa_seat(args.action,args.run_id,args.account_id,args.credentials_file)
                elif args.command == 'logout':
                    c.request('/api/auth/logout', {}); c.cookies_path.unlink(missing_ok=True); result = {'logged_out': True}
                elif args.command in ('feedback', 'feedback-image', 'access-entry'):
                    ident = getattr(args, 'ticket', None) or getattr(args, 'image_id', None) or args.grant_id
                    if not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', ident): raise Failure('invalid_id')
                    if args.command == 'feedback': result = c.request('/api/manage/public-business/feedback/' + ident)
                    elif args.command == 'feedback-image':
                        blob = c.request('/api/manage/public-business/feedback-images/' + ident, binary=True)
                        # Use private atomic writer for binary images as well.
                        private_write(args.output, '')
                        Path(args.output).write_bytes(blob)
                        result = {'saved': str(Path(args.output).resolve())}
                    else:
                        result = c.request('/api/manage/commercial-pool/access/' + ident + '/entry', {})
                        private_write(args.output, json.dumps(result))
                        result = {'saved_private_ticket': str(Path(args.output).resolve()), 'note': '单次短期票据，不在聊天中展示'}
            emit(safe(result))
    except (Failure, OSError, ValueError, KeyError) as exc:
        emit({'error': str(exc) if isinstance(exc, Failure) else 'local_input_or_storage_error'})
        return 1
    return 0

if __name__ == '__main__':
    sys.exit(main())
