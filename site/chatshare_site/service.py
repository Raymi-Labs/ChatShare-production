import asyncio
import json
import logging
import secrets
import sqlite3
from pathlib import Path

from . import auditlog, epay, requestctx, security
from .adapters import MirrorError
from .catalog import SALE_POLICIES, list_products
from .db import Database
from .payment_query import PaymentQuery, QueryError
from .payment_query import event as payment_event


class BusinessError(Exception):
    def __init__(self,code,status=400):self.code=code;self.status=status;super().__init__(code)

class Service:
    def __init__(self,settings,mirror,mailer,clock,payment_query=None):
        self.settings=settings;self.db=Database(settings.database_path);self.mirror=mirror;self.mailer=mailer;self.clock=clock
        # Logging v2: separate append-only audit file next to the business DB.
        self.audit_path=getattr(settings,'audit_path','') or str(Path(settings.database_path).with_name('audit.sqlite3'))
        self._audit=None
        self._orders_lock=asyncio.Lock();self._reconcile_lock=asyncio.Lock()
        self.payment_query=payment_query or PaymentQuery(settings)
        self._payment_slots=asyncio.Semaphore(2)
        self._payment_scan_lock=asyncio.Lock()
        self._last_payment_alert=0
        from .campaign import Campaign
        self.campaign=Campaign(self)
        with self.db.transaction() as c:
            for p in list_products():c.execute('INSERT OR IGNORE INTO products(product_id) VALUES (?)',(p['product_id'],))
    def audit(self,actor,action,object_type,object_id,**detail):
        # Written after the business transaction commits; never blocks or undoes it.
        try:
            if self._audit is None:self._audit=auditlog.connect(self.audit_path)
            auditlog.append(self._audit,actor=actor,action=action,object_type=object_type,object_id=object_id,
                            request_id=requestctx.peek(),detail=detail,at=self.clock())
        except Exception as exc:
            logging.getLogger('chatshare_site').error('audit_append_failed action=%s type=%s',action,type(exc).__name__)
    def catalog(self):
        flags={r['product_id']:bool(r['enabled']) for r in self.db.query('SELECT * FROM products')}
        return [dict(p,enabled=flags.get(p['product_id'],False)) for p in list_products()]
    def rate(self,scope,limit,window):
        at=self.clock()
        with self.db.transaction() as c:
            c.execute('DELETE FROM rate_events WHERE at<?',(at-86400,))
            count=c.execute('SELECT COUNT(*) FROM rate_events WHERE scope=? AND at>?',(scope,at-window)).fetchone()[0]
            if count>=limit:raise BusinessError('rate_limited',429)
            c.execute('INSERT INTO rate_events VALUES (?,?)',(scope,at))
    def user(self,uid):return self.db.one('SELECT id,email,is_admin,preferences FROM users WHERE id=? AND banned_at IS NULL',(uid,)) if uid else None
    def session(self,token):
        if token:
            s=self.db.one('SELECT * FROM sessions WHERE token_hash=? AND expires_at>?',(security.digest(token),self.clock()))
            if s:return s,token,False
        token=secrets.token_urlsafe(32);csrf=secrets.token_urlsafe(32);at=self.clock()
        with self.db.transaction() as c:
            c.execute('DELETE FROM sessions WHERE expires_at<=?',(at,))
            c.execute('INSERT INTO sessions VALUES (?,NULL,?,?,?)',(security.digest(token),csrf,at,at+86400))
        return dict(token_hash=security.digest(token),user_id=None,csrf=csrf,created_at=at,expires_at=at+86400),token,True
    def authenticate(self,session,uid):
        # Regenerate token/CSRF after authentication; middleware updates cookie.
        token=secrets.token_urlsafe(32);at=self.clock()
        with self.db.transaction() as c:
            if not c.execute('SELECT 1 FROM users WHERE id=? AND banned_at IS NULL',(uid,)).fetchone():
                raise BusinessError('invalid_login',401)
            c.execute('DELETE FROM sessions WHERE token_hash=?',(session['token_hash'],))
            c.execute('INSERT INTO sessions VALUES (?,?,?,?,?)',(security.digest(token),uid,secrets.token_urlsafe(32),at,at+30*86400))
        return token
    async def send_code(self,email,purpose,peer):
        try:email=security.email(email)
        except ValueError:raise BusinessError('invalid_email')
        if purpose not in ('register','login','reset'):raise BusinessError('invalid_purpose')
        self.rate('mail-peer:'+peer,20,3600);self.rate('mail:'+purpose+':'+email,1,60);self.rate('mail-day:'+email,12,86400)
        user=self.db.one('SELECT id FROM users WHERE email=?',(email,))
        # Same public response regardless of registration; never send login codes for absent users.
        if (purpose=='register' and user) or (purpose!='register' and not user):return
        code=f'{secrets.randbelow(1000000):06d}';at=self.clock();cid=secrets.token_urlsafe(24)
        with self.db.transaction() as c:
            c.execute('UPDATE challenges SET used_at=? WHERE email=? AND purpose=? AND used_at IS NULL',(at,email,purpose))
            c.execute('INSERT INTO challenges(id,email,purpose,code_hash,created_at,expires_at) VALUES (?,?,?,?,?,?)',(cid,email,purpose,security.challenge_hash(self.settings.session_secret,email,purpose,code),at,at+600))
        try:await self.mailer.send_code(email,code,purpose)
        except Exception:
            with self.db.transaction() as c:c.execute('UPDATE challenges SET used_at=? WHERE id=?',(self.clock(),cid))
            raise BusinessError('mail_unavailable',503)
    def consume_code(self,email,purpose,code):
        at=self.clock();valid=False
        with self.db.transaction() as c:
            r=c.execute('SELECT * FROM challenges WHERE email=? AND purpose=? ORDER BY created_at DESC,rowid DESC LIMIT 1',(email,purpose)).fetchone()
            if r and r['used_at'] is None and r['expires_at']>at and r['attempts']<5:
                c.execute('UPDATE challenges SET attempts=attempts+1 WHERE id=?',(r['id'],))
                valid=secrets.compare_digest(r['code_hash'],security.challenge_hash(self.settings.session_secret,email,purpose,str(code)))
                if valid:c.execute('UPDATE challenges SET used_at=? WHERE id=?',(at,r['id']))
        if not valid:raise BusinessError('invalid_challenge',400)
    def register(self,email,password,code):
        try:email=security.email(email);hashed=security.password_hash(password)
        except ValueError as exc:raise BusinessError(str(exc))
        self.consume_code(email,'register',code);uid=secrets.token_urlsafe(20);at=self.clock()
        try:
            with self.db.transaction() as c:
                admin=email in {x.strip().lower() for x in self.settings.admin_emails.split(',') if x.strip()}
                c.execute('INSERT INTO users(id,email,password_hash,verified_at,is_admin,created_at) VALUES (?,?,?,?,?,?)',(uid,email,hashed,at,int(admin),at))
        except sqlite3.IntegrityError:raise BusinessError('registration_unavailable',409)
        self.audit('user:'+uid,'login.succeeded','user',uid,method='register')
        return uid
    def login(self,email,password=None,code=None,peer=''):
        try:email=security.email(email)
        except ValueError:raise BusinessError('invalid_login',401)
        self.rate('login:'+peer,40,900);self.rate('login-email:'+email,15,900)
        user=self.db.one('SELECT * FROM users WHERE email=?',(email,))
        if code is not None:self.consume_code(email,'login',code);valid=bool(user)
        else:valid=bool(user) and security.password_matches(password,user['password_hash'])
        if not valid or user['banned_at'] is not None:
            self.audit('anonymous','login.failed','user',user['id'] if user else 'unknown',email=email,method='code' if code is not None else 'password')
            raise BusinessError('invalid_login',401)
        self.audit('user:'+user['id'],'login.succeeded','user',user['id'],method='code' if code is not None else 'password')
        return user['id']
    def reset(self,email,password,code):
        try:email=security.email(email);hashed=security.password_hash(password)
        except ValueError:raise BusinessError('invalid_challenge')
        self.consume_code(email,'reset',code)
        with self.db.transaction() as c:
            u=c.execute('SELECT id FROM users WHERE email=?',(email,)).fetchone()
            if not u:raise BusinessError('invalid_challenge')
            c.execute('UPDATE users SET password_hash=? WHERE id=?',(hashed,u['id']))
            c.execute('DELETE FROM sessions WHERE user_id=?',(u['id'],))
        self.audit('user:'+u['id'],'password.reset','user',u['id'],signed_out_everywhere=True)
    def order_view(self,order):
        if not order:return None
        safe={k:v for k,v in order.items() if k not in ('request_body','request_key','reservation_id','claim_until','expected_expires_at')}
        safe['campaign']=self.db.one('SELECT paid_seconds,bonus_seconds,version FROM campaign_orders WHERE order_id=?',(order['id'],))
        safe['product_retired']=order['pool_policy'] not in SALE_POLICIES
        safe['payment_url']=epay.payment_url(self.settings,order) if order['status']=='pending_payment' and not safe['product_retired'] else None
        return safe
    def payment_attention(self,limit=200):
        return [dict(self.order_view(o),error_code=o.get('query_error') or o.get('error_code')) for o in self.db.query("""SELECT o.*,p.error_code AS query_error FROM orders o
            LEFT JOIN payment_checks p ON p.order_id=o.id WHERE o.status IN ('paid_pending','refund_pending')
            OR (o.status IN ('pending_payment','cancelled') AND p.error_code!='')
            OR (o.status='pending_payment' AND o.created_at<?)
            ORDER BY o.created_at LIMIT ?""",(self.clock()-7*86400,limit))]
    def order(self,uid,oid):
        row=self.db.one('SELECT * FROM orders WHERE id=? AND user_id=?',(oid,uid))
        if not row:raise BusinessError('not_found',404)
        return row
    def orders(self,uid):return [self.order_view(o) for o in self.db.query('SELECT * FROM orders WHERE user_id=? ORDER BY created_at DESC,rowid DESC LIMIT 100',(uid,))]
    def entitlements(self,uid):
        rows=self.db.query('SELECT * FROM entitlements WHERE user_id=? ORDER BY updated_at DESC',(uid,));at=self.clock()
        for r in rows:
            if r['status']=='active' and r['expires_at']<=at:r['status']='retained' if r['retain_until']>at else 'expired'
        return rows
    @staticmethod
    def current_services(entitlements):
        """Pick one card per tier without changing or discarding historical rights."""
        rank={'active':0,'retained':1,'expired':2}
        ordered=sorted(entitlements,key=lambda e:(rank.get(e['status'],3),-e['updated_at'],-e['expires_at'],e['id']))
        selected={}
        for entitlement in ordered:
            selected.setdefault(entitlement['tier'],entitlement)
        return selected
    async def renewal_state(self,grant_id):
        try:
            result=await self.mirror.renewal_availability(grant_id)
            if result.get('status') in ('renewable_same_account','released_occupied','unavailable'):return result
        except Exception:pass
        return {'status':'unknown'}
    async def create_order(self,uid,product_id,request_key,renew_grant_id=None,campaign_version=None,expected_price=None):
        if not isinstance(request_key,str) or not 8<=len(request_key)<=128:raise BusinessError('invalid_request_key')
        product=next((p for p in self.catalog() if p['product_id']==product_id and p['enabled']),None)
        if not product:raise BusinessError('product_unavailable',409)
        body=json.dumps([product_id,renew_grant_id] + ([campaign_version] if campaign_version is not None else []),separators=(',',':'));at=self.clock()
        async with self._orders_lock:
            old=self.db.one('SELECT * FROM orders WHERE user_id=? AND request_key=?',(uid,request_key))
            if old:
                if old['request_body']!=body:raise BusinessError('idempotency_conflict',409)
                if old['status']=='reserving':return await self._reserve(old)
                return old
            if expected_price is not None and expected_price!=product['price_cents']:raise BusinessError('campaign_quote_changed',409)
            if campaign_version is not None:
                if renew_grant_id:raise BusinessError('campaign_not_eligible',409)
                await self.campaign.preflight(uid,product,campaign_version)
            expected=None
            if renew_grant_id:
                ent=self.db.one('SELECT * FROM entitlements WHERE user_id=? AND grant_id=?',(uid,renew_grant_id))
                if not ent:raise BusinessError('not_found',404)
                if ent['tier']!=product['tier'] or ent['pool_policy']!=product['pool_policy']:raise BusinessError('renewal_product_mismatch',409)
                expected=ent['expires_at']
                # Preflight capacity before creating a payable order. The mirror's
                # transactional renew remains authoritative against races.
                try:availability=await self.mirror.renewal_availability(renew_grant_id)
                except Exception:raise BusinessError('mirror_unavailable',503)
                if availability.get('status')=='released_occupied':
                    raise BusinessError('renewal_original_account_occupied',409)
                if availability.get('status')!='renewable_same_account':
                    raise BusinessError('renewal_requires_review',409)
                expected=availability['expires_at']
            else:
                ent=self.db.one('SELECT id FROM entitlements WHERE user_id=? AND tier=? AND expires_at>? AND status=?',(uid,product['tier'],at,'active'))
                if ent:raise BusinessError('use_renewal',409)
            # Persist identity before external reservation. Retrying same order cannot extend holds.
            oid=secrets.token_hex(16)
            with self.db.transaction() as c:
                pending=c.execute("SELECT id FROM orders WHERE user_id=? AND tier=? AND status IN ('reserving','pending_payment','paid_pending') ORDER BY created_at LIMIT 1",(uid,product['tier'])).fetchone()
                if pending:raise BusinessError('pending_order_exists',409)
                c.execute('''INSERT INTO orders(id,user_id,request_key,request_body,product_id,tier,pool_policy,duration_seconds,retention_seconds,price_cents,title,status,renew_grant_id,expected_expires_at,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',(oid,uid,request_key,body,product_id,product['tier'],product['pool_policy'],product['duration_seconds'],product['retention_seconds'],product['price_cents'],product['title'],'reserving',renew_grant_id,expected,at))
                if campaign_version is not None:
                    total=self.campaign.reserve(c,uid,oid,product,campaign_version)
                    c.execute('UPDATE orders SET duration_seconds=? WHERE id=?',(total,oid))
            order=self.order(uid,oid)
            self.audit('user:'+uid,'order.created','order',oid,product_id=product_id,price_cents=product['price_cents'],renew_grant_id=renew_grant_id or '')
            return await self._reserve(order)
    async def _reserve(self,order):
        promotion=self.db.one('SELECT paid_seconds FROM campaign_orders WHERE order_id=?',(order['id'],))
        reserve_seconds=promotion['paid_seconds'] if promotion else order['duration_seconds']
        try:
            if order['renew_grant_id']:
                r=await self.mirror.reserve_renewal(order['renew_grant_id'],order['duration_seconds'],order['expected_expires_at'],'reserve:'+order['id'])
            else:r=await self.mirror.reserve(order['user_id'],order['tier'],order['pool_policy'],reserve_seconds,'reserve:'+order['id'])
        except Exception as exc:
            code='capacity_unavailable' if isinstance(exc,MirrorError) and exc.status==409 else 'mirror_unavailable'
            terminal=isinstance(exc,MirrorError) and exc.status==409
            if terminal and exc.code in ('renewal_original_account_occupied','renewal_requires_review','grant_changed'):code=exc.code
            with self.db.transaction() as c:c.execute("UPDATE orders SET error_code=?,status=CASE WHEN ? THEN 'cancelled' ELSE status END WHERE id=?",(code,bool(terminal and order['renew_grant_id']),order['id']))
            raise BusinessError(code,409 if terminal else 503)
        with self.db.transaction() as c:
            c.execute("UPDATE orders SET reservation_id=?,reserved_until=?,status='pending_payment',error_code=NULL WHERE id=? AND status='reserving'",(r['reservation_id'],r['reserved_until'],order['id']))
        return self.order(order['user_id'],order['id'])
    async def cancel_order(self,uid,oid):
        o=self.order(uid,oid)
        if o['status']=='cancelled':return o
        if o['status'] not in ('pending_payment','reserving'):raise BusinessError('order_not_cancellable',409)
        if o['reservation_id']:
            try:await self.mirror.cancel(o['reservation_id'])
            except Exception:raise BusinessError('mirror_unavailable',503)
        with self.db.transaction() as c:
            c.execute("UPDATE orders SET status='cancelled' WHERE id=? AND status IN ('pending_payment','reserving')",(oid,))
        self.audit('user:'+uid,'order.cancelled','order',oid,previous_status=o['status'])
        return self.order(uid,oid)
    async def payment(self,fields):
        try:oid,txn,amount=epay.verify(self.settings,fields)
        except ValueError as exc:
            payment_event('callback.rejected',reason=getattr(exc,'reason','invalid_fields'))
            raise BusinessError('payment_rejected') from None
        try:self.record_payment(oid,txn,amount,'epay')
        except BusinessError:
            payment_event('callback.rejected',reason='order_or_transaction_mismatch')
            raise
    def record_payment(self,oid,txn,amount,source):
        at=self.clock()
        with self.db.transaction() as c:
            o=c.execute('SELECT * FROM orders WHERE id=?',(oid,)).fetchone()
            if not o or amount!=o['price_cents']:raise BusinessError('payment_rejected')
            old=c.execute('SELECT * FROM payment_events WHERE provider_txn=? OR order_id=?',(txn,oid)).fetchone()
            recorded=not old
            if old:
                if old['order_id']!=oid or old['provider_txn']!=txn or old['price_cents']!=amount:raise BusinessError('payment_rejected')
            else:
                if o['status']=='legacy_paid':raise BusinessError('payment_rejected')
                c.execute('INSERT INTO payment_events VALUES (?,?,?,?)',(txn,oid,amount,at))
                c.execute("""UPDATE orders SET status='paid_pending',paid_at=?,next_attempt_at=0,
                    error_code=CASE WHEN EXISTS (SELECT 1 FROM users u WHERE u.id=orders.user_id AND u.banned_at IS NOT NULL)
                    THEN 'customer_banned' ELSE NULL END WHERE id=?""",(at,oid))
                Database.audit(c,source,'payment.confirmed',oid,'verified amount and '+('signature' if source=='epay' else 'merchant query'),at)
        if recorded:self.audit('provider:epay','payment.received','order',oid,provider_txn=txn,amount_cents=amount)
        payment_event('payment.confirmed' if recorded else 'payment.duplicate',oid,source)
        # Durable fact is committed before external side effect. Provider success never depends on mirror availability.
        # The periodic persisted reconciler performs external work. Ack does not wait for mirror.
    async def check_payment(self,oid,*,manual=False):
        async with self._payment_slots:
            at=self.clock()
            with self.db.transaction() as c:
                row=c.execute('SELECT * FROM orders WHERE id=?',(oid,)).fetchone()
                if not row:raise BusinessError('not_found',404)
                order=dict(row)
                if order['status'] not in ('pending_payment','cancelled'):
                    return {'result':'already_confirmed' if order['paid_at'] else 'not_eligible'}
                if not order['reservation_id'] and not order['renew_grant_id']:
                    return {'result':'not_eligible'}
                c.execute('INSERT OR IGNORE INTO payment_checks(order_id) VALUES (?)',(oid,))
                check=dict(c.execute('SELECT * FROM payment_checks WHERE order_id=?',(oid,)).fetchone())
                if check['claim_until']>at or (check['checked_at'] and check['checked_at']+30>at) or (not manual and check['next_attempt_at']>at):
                    return {'result':'cooldown'}
                c.execute('UPDATE payment_checks SET claim_until=?,checked_at=? WHERE order_id=?',(at+60,at,oid))
            result='unpaid';error=''
            try:
                confirmed=await asyncio.wait_for(self.payment_query.query(order),timeout=12)
                if confirmed is not None:
                    txn,amount=confirmed
                    self.record_payment(oid,txn,amount,'epay-query');result='paid'
            except QueryError as exc:
                result='error';error=exc.code
            except TimeoutError:
                result='error';error='provider_timeout'
            except BusinessError:
                result='error';error='payment_conflict'
            except Exception:
                result='error';error='query_failed'
            age=at-order['created_at'];delay=60 if age<900 else (300 if age<86400 else 3600)
            with self.db.transaction() as c:
                c.execute('UPDATE payment_checks SET claim_until=0,next_attempt_at=?,attempts=attempts+1,result=?,error_code=? WHERE order_id=?',(self.clock()+delay,result,error,oid))
            payment_event('query.completed',oid,error or result)
            return {'result':result}
    async def reconcile_payments(self):
        if not self.settings.payment_query_enabled or self._payment_scan_lock.locked():return {'processed':0}
        async with self._payment_scan_lock:
            at=self.clock()
            orders=self.db.query("""SELECT o.id FROM orders o LEFT JOIN payment_checks p ON p.order_id=o.id
                WHERE o.status IN ('pending_payment','cancelled') AND o.created_at BETWEEN ? AND ?
                AND (o.reservation_id IS NOT NULL OR o.renew_grant_id IS NOT NULL)
                AND COALESCE(p.next_attempt_at,0)<=? AND COALESCE(p.claim_until,0)<=?
                ORDER BY COALESCE(p.next_attempt_at,0),o.created_at LIMIT 10""",(at-7*86400,at-30,at,at))
            await asyncio.gather(*(self.check_payment(o['id']) for o in orders))
            counts=self.db.one("""SELECT COUNT(*) AS n FROM orders o LEFT JOIN payment_checks p ON p.order_id=o.id
                WHERE (o.status='paid_pending' AND o.paid_at<?) OR o.status='refund_pending'
                OR (o.status IN ('pending_payment','cancelled') AND p.error_code!='')""",(at-300,))
            if counts['n'] and at-self._last_payment_alert>=300:
                payment_event('payment.attention_required',pending=counts['n']);self._last_payment_alert=at
            return {'processed':len(orders)}
    async def reconcile_pending(self):
        if self._reconcile_lock.locked():return {'processed':0}
        async with self._reconcile_lock:
            at=self.clock();items=[]
            with self.db.transaction() as c:
                items=[dict(r) for r in c.execute("SELECT o.* FROM orders o JOIN users u ON u.id=o.user_id WHERE o.status='paid_pending' AND u.banned_at IS NULL AND o.next_attempt_at<=? AND o.claim_until<=? ORDER BY o.next_attempt_at,o.created_at LIMIT 25",(at,at))]
                for o in items:c.execute('UPDATE orders SET claim_until=? WHERE id=?',(at+60,o['id']))
            for o in items:
                try:
                    if o['pool_policy'] not in SALE_POLICIES:
                        # Reconcile an operation completed before retirement, without issuing a new one.
                        if o['renew_grant_id']:
                            g=await self.mirror.get_renewal(o['renew_grant_id'],'activate:'+o['id'])
                        else:
                            r=await self.mirror.get_reservation(o['reservation_id'])
                            if not r.get('grant_id'):raise MirrorError('product_retired',409)
                            g=await self.mirror.get_grant(r['grant_id'])
                        if g.get('tier')!=o['tier'] or g.get('pool_policy')!=o['pool_policy']:
                            raise MirrorError('grant_mismatch',409)
                    elif o['renew_grant_id'] and not o['reservation_id']:g=await self.mirror.renew(o['renew_grant_id'],o['duration_seconds'],o['expected_expires_at'],'activate:'+o['id'])
                    else:g=await self.mirror.activate(o['reservation_id'],'activate:'+o['id'])
                    promotion=self.db.one('SELECT * FROM campaign_orders WHERE order_id=?',(o['id'],))
                    if promotion:
                        started=g.get('activated_at',g['expires_at']-promotion['paid_seconds'])
                        g=await self.mirror.compensate(g['grant_id'],promotion['bonus_seconds'],g['expires_at'],'first-bonus:'+o['id'],'campaign','first purchase bonus')
                        if g.get('tier')!=o['tier'] or g.get('pool_policy')!=o['pool_policy'] or g['expires_at']<started+o['duration_seconds']:
                            raise ValueError('first bonus response mismatch')
                        g=dict(g,activated_at=started)
                    with self.db.transaction() as c:
                        current=c.execute('SELECT o.status,u.banned_at FROM orders o JOIN users u ON u.id=o.user_id WHERE o.id=?',(o['id'],)).fetchone()
                        if current['status']!='paid_pending' or current['banned_at'] is not None:continue
                        c.execute("UPDATE orders SET status='active',activated_at=?,expires_at=?,grant_id=?,error_code=NULL,claim_until=0 WHERE id=?",(g.get('activated_at',g['expires_at']-o['duration_seconds']) if not o['renew_grant_id'] else self.clock(),g['expires_at'],g['grant_id'],o['id']))
                        c.execute('''INSERT INTO entitlements(id,user_id,grant_id,tier,pool_policy,expires_at,retain_until,account_alias,status,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT(grant_id) DO UPDATE SET expires_at=excluded.expires_at,retain_until=MAX(entitlements.retain_until,excluded.retain_until),status=excluded.status,updated_at=excluded.updated_at WHERE excluded.expires_at>=entitlements.expires_at''',(secrets.token_urlsafe(20),o['user_id'],g['grant_id'],o['tier'],o['pool_policy'],g['expires_at'],g.get('retain_until',g['expires_at']+o['retention_seconds']),g.get('account_alias','已绑定账号'),'active',self.clock()))
                        Database.audit(c,'reconciler','grant.confirmed',o['id'],'mirror activation confirmed',self.clock())
                    self.audit('system:reconciler','entitlement.renewed' if o['renew_grant_id'] else 'entitlement.granted','entitlement',
                               g.get('grant_id',o['renew_grant_id'] or ''),order_id=o['id'],user_id=o['user_id'],tier=o['tier'],expires_at=g['expires_at'])
                except Exception as exc:
                    terminal=isinstance(exc,MirrorError) and exc.status in (403,404,409)
                    attempt=o['attempts']+1;delay=min(900,15*2**min(attempt-1,6))
                    with self.db.transaction() as c:
                        c.execute("""UPDATE orders SET status=?,attempts=?,next_attempt_at=?,claim_until=0,error_code=?
                            WHERE id=? AND status='paid_pending' AND EXISTS
                            (SELECT 1 FROM users u WHERE u.id=orders.user_id AND u.banned_at IS NULL)""",
                            ('refund_pending' if terminal else 'paid_pending',attempt,self.clock()+delay,'capacity_unavailable' if terminal else 'activation_pending',o['id']))
            return {'processed':len(items)}
    async def entry(self,uid,eid):
        e=self.db.one('SELECT * FROM entitlements WHERE id=? AND user_id=?',(eid,uid))
        if not e:raise BusinessError('not_found',404)
        if e['expires_at']<=self.clock() or e['status']!='active':raise BusinessError('entitlement_expired',403)
        try:return await self.mirror.entry(e['grant_id'])
        except Exception:raise BusinessError('mirror_unavailable',503)
