"""First-purchase campaign: durable promises, bounded budget, existing mirror API only."""
import asyncio
import hashlib
import json
import secrets

from .adapters import MirrorError
from .db import Database
from .operator import compensate

DAY = 86400
PRODUCTS = {'plus-shared_5-day': (390, 1), 'plus-shared_5-week': (1200, 2)}
SCHEMA = '''
CREATE TABLE IF NOT EXISTS campaign_config(
 id INTEGER PRIMARY KEY CHECK(id=1),version INTEGER NOT NULL DEFAULT 1,
 enabled INTEGER NOT NULL DEFAULT 0,starts_at INTEGER NOT NULL DEFAULT 0,ends_at INTEGER NOT NULL DEFAULT 0,
 order_limit INTEGER NOT NULL DEFAULT 10,budget_cents INTEGER NOT NULL DEFAULT 20000,
 seat_day_cents INTEGER NOT NULL DEFAULT 100,coverage_until INTEGER NOT NULL DEFAULT 0,
 coverage_note TEXT NOT NULL DEFAULT '',support_seats INTEGER NOT NULL DEFAULT 2);
INSERT OR IGNORE INTO campaign_config(id) VALUES(1);
CREATE TABLE IF NOT EXISTS campaign_people(user_id TEXT PRIMARY KEY REFERENCES users(id),code TEXT UNIQUE NOT NULL,
 excluded INTEGER NOT NULL DEFAULT 0,review_required INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS campaign_bindings(user_id TEXT PRIMARY KEY REFERENCES users(id),inviter_id TEXT NOT NULL REFERENCES users(id),created_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS campaign_orders(order_id TEXT PRIMARY KEY REFERENCES orders(id),user_id TEXT NOT NULL REFERENCES users(id),
 version INTEGER NOT NULL,paid_seconds INTEGER NOT NULL,bonus_seconds INTEGER NOT NULL,inviter_id TEXT,
 budget_cents INTEGER NOT NULL,state TEXT NOT NULL DEFAULT 'held',created_at INTEGER NOT NULL);
CREATE UNIQUE INDEX IF NOT EXISTS campaign_one_first ON campaign_orders(user_id) WHERE state NOT IN ('released','system_refund');
CREATE TABLE IF NOT EXISTS campaign_rewards(id TEXT PRIMARY KEY,order_id TEXT NOT NULL UNIQUE REFERENCES orders(id),
 user_id TEXT NOT NULL REFERENCES users(id),state TEXT NOT NULL DEFAULT 'pending',settle_at INTEGER,claim_by INTEGER,
 target_id TEXT,reservation_id TEXT,operation_key TEXT NOT NULL UNIQUE,error_code TEXT NOT NULL DEFAULT '',
 claim_until INTEGER NOT NULL DEFAULT 0,next_attempt_at INTEGER NOT NULL DEFAULT 0,attempts INTEGER NOT NULL DEFAULT 0,
 before_expires_at INTEGER,after_expires_at INTEGER,created_at INTEGER NOT NULL,updated_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS campaign_visits(day INTEGER NOT NULL,visitor TEXT NOT NULL,event TEXT NOT NULL,PRIMARY KEY(day,visitor,event));
CREATE TABLE IF NOT EXISTS campaign_reviews(order_id TEXT PRIMARY KEY REFERENCES orders(id),state TEXT NOT NULL,reason TEXT NOT NULL,updated_at INTEGER NOT NULL);
'''

class Campaign:
    def __init__(self, service):
        self.s = service
        c = service.db.connect()
        try: c.executescript(SCHEMA)
        finally: c.close()
        self.lock = asyncio.Lock()

    def fail(self, code):
        from .service import BusinessError
        raise BusinessError(code, 409)

    def config(self):
        return self.s.db.one('SELECT * FROM campaign_config WHERE id=1')

    def eligible(self, c, uid):
        if not uid: return False
        p = c.execute('SELECT excluded,review_required FROM campaign_people WHERE user_id=?', (uid,)).fetchone()
        if p and (p['excluded'] or p['review_required']): return False
        # Migrated entitlements and historical paid orders count; a missing payment event is not proof of a first purchase.
        return not c.execute("SELECT 1 FROM orders o WHERE user_id=? AND (paid_at IS NOT NULL OR status IN ('active','legacy_paid','paid_pending','refund_pending')) AND NOT EXISTS(SELECT 1 FROM campaign_reviews r WHERE r.order_id=o.id AND r.state='system_refund') LIMIT 1", (uid,)).fetchone() and not c.execute('SELECT 1 FROM entitlements WHERE user_id=? LIMIT 1', (uid,)).fetchone() and not c.execute("SELECT 1 FROM migration_rows m JOIN users u ON u.id=? WHERE m.user_ref=u.id OR m.user_ref=u.email LIMIT 1", (uid,)).fetchone()

    def qualified_inviter(self, c, uid):
        p = c.execute('SELECT excluded,review_required FROM campaign_people WHERE user_id=?', (uid,)).fetchone()
        if p and (p['excluded'] or p['review_required']): return False
        return bool(c.execute("SELECT 1 FROM orders o WHERE o.user_id=? AND o.price_cents>0 AND o.status IN ('active','legacy_paid') AND NOT EXISTS(SELECT 1 FROM manual_adjustments a WHERE a.order_id=o.id AND a.kind='refund_record') LIMIT 1", (uid,)).fetchone())

    def public(self, uid=None):
        cfg = self.config(); at = self.s.clock()
        c = self.s.db.connect()
        try: eligible = self.eligible(c, uid)
        finally: c.close()
        total = self.s.db.one("SELECT COUNT(*) n,COALESCE(SUM(budget_cents),0) cost FROM campaign_orders WHERE state!='released'")
        available = bool(cfg['enabled'] and cfg['starts_at'] <= at < cfg['ends_at'] and total['n'] < cfg['order_limit'] and total['cost'] + cfg['seat_day_cents'] <= cfg['budget_cents'])
        return dict(version=cfg['version'],available=available,ends_at=cfg['ends_at'],eligible=eligible,logged_in=bool(uid))

    def profile(self, uid):
        with self.s.db.transaction() as c:
            c.execute('INSERT OR IGNORE INTO campaign_people(user_id,code) VALUES (?,?)', (uid, secrets.token_urlsafe(12)))
            p = dict(c.execute('SELECT * FROM campaign_people WHERE user_id=?', (uid,)).fetchone())
            qualified = self.qualified_inviter(c, uid)
        rewards = self.s.db.query('SELECT id,state,settle_at,claim_by,error_code,before_expires_at,after_expires_at,created_at FROM campaign_rewards WHERE user_id=? ORDER BY created_at DESC', (uid,))
        count = self.s.db.one("SELECT COUNT(*) n FROM campaign_orders WHERE inviter_id=? AND state!='released'", (uid,))['n']
        return dict(link=self.s.settings.base_url.rstrip('/')+'/invite/'+p['code'],qualified=qualified,rewards=rewards,used=count,
                    binding=bool(self.s.db.one('SELECT 1 FROM campaign_bindings WHERE user_id=?', (uid,))))

    def bind(self, uid, code):
        if not isinstance(code,str) or not 8<=len(code)<=64:self.fail('invitation_invalid')
        with self.s.db.transaction() as c:
            if not self.eligible(c, uid): self.fail('campaign_not_eligible')
            p = c.execute('SELECT user_id FROM campaign_people WHERE code=?', (code,)).fetchone()
            if not p or p['user_id'] == uid or not self.qualified_inviter(c, p['user_id']): self.fail('invitation_invalid')
            old = c.execute('SELECT inviter_id FROM campaign_bindings WHERE user_id=?', (uid,)).fetchone()
            if old:
                if old['inviter_id'] != p['user_id']: self.fail('invitation_already_bound')
                return
            if c.execute('SELECT 1 FROM orders WHERE user_id=? LIMIT 1', (uid,)).fetchone(): self.fail('invitation_bind_before_order')
            c.execute('INSERT INTO campaign_bindings VALUES (?,?,?)', (uid, p['user_id'], self.s.clock()))
            Database.audit(c, uid, 'campaign.bind', uid, 'invitation explicitly accepted', self.s.clock())

    async def preflight(self, uid, product, version):
        cfg = self.config(); at = self.s.clock()
        if type(version) is not int or version != cfg['version']: self.fail('campaign_quote_changed')
        if product['product_id'] not in PRODUCTS or not cfg['enabled'] or not cfg['starts_at'] <= at < cfg['ends_at']: self.fail('campaign_unavailable')
        if cfg['coverage_until'] < cfg['ends_at'] + 38*DAY or not cfg['coverage_note']: self.fail('campaign_coverage_missing')
        try: cap = await self.s.mirror.capacity('plus', 'shared_5')
        except Exception: self.fail('mirror_unavailable')
        if cap.get('available_seats', 0) <= cfg['support_seats']: self.fail('capacity_unavailable')

    def reserve(self, c, uid, oid, product, version):
        cfg = dict(c.execute('SELECT * FROM campaign_config WHERE id=1').fetchone()); at = self.s.clock()
        if version != cfg['version'] or not cfg['enabled'] or not cfg['starts_at'] <= at < cfg['ends_at']: self.fail('campaign_quote_changed')
        if not self.eligible(c, uid): self.fail('campaign_not_eligible')
        if c.execute("SELECT 1 FROM campaign_orders WHERE user_id=? AND state NOT IN ('released','system_refund')", (uid,)).fetchone(): self.fail('campaign_first_reserved')
        price, bonus = PRODUCTS[product['product_id']]
        if product['price_cents'] != price: self.fail('campaign_quote_changed')
        b = c.execute('SELECT inviter_id FROM campaign_bindings WHERE user_id=?', (uid,)).fetchone()
        inviter = b['inviter_id'] if b and self.qualified_inviter(c, b['inviter_id']) else None
        if inviter and c.execute("SELECT COUNT(*) FROM campaign_orders WHERE inviter_id=? AND state!='released'", (inviter,)).fetchone()[0] >= 5: inviter = None
        cost = (bonus + bool(inviter)) * cfg['seat_day_cents']
        n, used = c.execute("SELECT COUNT(*),COALESCE(SUM(budget_cents),0) FROM campaign_orders WHERE state!='released'").fetchone()
        delivery = (product['duration_seconds']//DAY + bonus + bool(inviter))*cfg['seat_day_cents']
        if price*95 < delivery*100: self.fail('campaign_cost_limit')
        if n >= cfg['order_limit'] or used + cost > cfg['budget_cents']: self.fail('campaign_limit')
        c.execute('INSERT INTO campaign_orders(order_id,user_id,version,paid_seconds,bonus_seconds,inviter_id,budget_cents,created_at) VALUES (?,?,?,?,?,?,?,?)', (oid,uid,version,product['duration_seconds'],bonus*DAY,inviter,cost,at))
        if inviter:
            rid=secrets.token_hex(16)
            c.execute('INSERT INTO campaign_rewards(id,order_id,user_id,operation_key,created_at,updated_at) VALUES (?,?,?,?,?,?)', (rid,oid,inviter,'campaign:'+rid,at,at))
        Database.audit(c,uid,'campaign.reserved',oid,'first purchase and reward budget reserved',at)
        return product['duration_seconds']+bonus*DAY

    def configure(self, actor, values):
        allowed={'enabled','starts_at','ends_at','order_limit','coverage_until','coverage_note','support_seats','seat_day_cents'}
        if set(values)-allowed-{'version'}: self.fail('campaign_invalid_config')
        with self.s.db.transaction() as c:
            old=dict(c.execute('SELECT * FROM campaign_config WHERE id=1').fetchone())
            if values.get('version') != old['version']: self.fail('campaign_quote_changed')
            cfg={**old, **values}
            if type(cfg['enabled']) not in (bool,int) or cfg['enabled'] not in (0,1): self.fail('campaign_invalid_config')
            for key in ('starts_at','ends_at','order_limit','coverage_until','support_seats','seat_day_cents'):
                if type(cfg[key]) is not int: self.fail('campaign_invalid_config')
            if cfg['order_limit'] not in (10,50) or cfg['support_seats']<2 or not 100<=cfg['seat_day_cents']<=10000 or not isinstance(cfg['coverage_note'],str) or len(cfg['coverage_note'])>500: self.fail('campaign_invalid_config')
            if cfg['enabled'] and (cfg['ends_at']-cfg['starts_at'] != 14*DAY or cfg['ends_at']<=self.s.clock() or cfg['coverage_until']<cfg['ends_at']+38*DAY or not cfg['coverage_note'].strip()): self.fail('campaign_coverage_missing')
            if c.execute('SELECT 1 FROM campaign_orders LIMIT 1').fetchone() and (cfg['starts_at']!=old['starts_at'] or cfg['ends_at']!=old['ends_at']): self.fail('campaign_window_locked')
            fields=sorted(allowed)
            c.execute('UPDATE campaign_config SET '+','.join(k+'=?' for k in fields)+',version=version+1 WHERE id=1',tuple(cfg[k] for k in fields))
            Database.audit(c,actor,'campaign.configure','1',json.dumps({k:cfg[k] for k in fields},ensure_ascii=False),self.s.clock())
        return self.config()

    def review(self, actor, oid, state, reason):
        if state not in ('clear','dispute','refund','system_refund','unpaid_closed') or not isinstance(reason,str) or not 5<=len(reason)<=500: self.fail('campaign_review_invalid')
        with self.s.db.transaction() as c:
            o=c.execute('SELECT * FROM orders WHERE id=?',(oid,)).fetchone()
            co=c.execute('SELECT * FROM campaign_orders WHERE order_id=?',(oid,)).fetchone()
            if not o or not co: self.fail('not_found')
            if state=='unpaid_closed':
                # Explicit operator assertion must include channel closure and mirror release evidence.
                if o['paid_at'] is not None or o['status']!='cancelled': self.fail('campaign_review_invalid')
                c.execute("UPDATE campaign_orders SET state='released' WHERE order_id=?",(oid,))
                c.execute("UPDATE campaign_rewards SET state='cancelled',error_code='unpaid_closed' WHERE order_id=? AND state='pending'",(oid,))
            if state=='system_refund':
                refunded=c.execute("SELECT COALESCE(SUM(amount),0) FROM manual_adjustments WHERE order_id=? AND kind='refund_record'",(oid,)).fetchone()[0]
                if refunded < o['price_cents'] or o['grant_id']: self.fail('campaign_review_invalid')
                c.execute("UPDATE campaign_orders SET state='system_refund' WHERE order_id=?",(oid,))
                c.execute("UPDATE campaign_rewards SET state='cancelled',error_code='system_refund' WHERE order_id=? AND state IN ('pending','frozen')",(oid,))
                # Paid orders continue counting against the pilot cap and budget.
            c.execute('INSERT INTO campaign_reviews VALUES (?,?,?,?) ON CONFLICT(order_id) DO UPDATE SET state=excluded.state,reason=excluded.reason,updated_at=excluded.updated_at',(oid,state,reason,self.s.clock()))
            Database.audit(c,actor,'campaign.review',oid,state+': '+reason,self.s.clock())

    def retry(self, actor, rid, reason):
        if not isinstance(reason,str) or not 5<=len(reason)<=500:self.fail('campaign_review_invalid')
        with self.s.db.transaction() as c:
            r=c.execute('SELECT * FROM campaign_rewards WHERE id=?',(rid,)).fetchone()
            if not r or r['state'] not in ('review','executing','blocked'):self.fail('campaign_reward_unavailable')
            if r['claim_until']>self.s.clock() or self.source_blocked(c,r['order_id']):self.fail('campaign_reward_unavailable')
            c.execute("UPDATE campaign_rewards SET state='executing',next_attempt_at=0,claim_by=MAX(COALESCE(claim_by,0),?),updated_at=? WHERE id=?",(self.s.clock()+30*DAY,self.s.clock(),rid))
            Database.audit(c,actor,'campaign.reward_retry',rid,reason,self.s.clock())

    def classify(self,actor,uid,excluded,review_required,reason):
        if type(excluded) is not bool or type(review_required) is not bool or not isinstance(reason,str) or not 5<=len(reason)<=500:self.fail('campaign_review_invalid')
        with self.s.db.transaction() as c:
            if not c.execute('SELECT 1 FROM users WHERE id=?',(uid,)).fetchone():self.fail('not_found')
            c.execute('INSERT OR IGNORE INTO campaign_people(user_id,code) VALUES (?,?)',(uid,secrets.token_urlsafe(12)))
            c.execute('UPDATE campaign_people SET excluded=?,review_required=? WHERE user_id=?',(excluded,review_required,uid))
            Database.audit(c,actor,'campaign.eligibility_review',uid,json.dumps(dict(excluded=excluded,review_required=review_required,reason=reason)),self.s.clock())

    def observe(self, session_hash, uid, event):
        if event not in ('view','eligible','checkout','invite'):return
        if not self.public(uid)['available']:return
        p=self.s.db.one('SELECT excluded FROM campaign_people WHERE user_id=?',(uid,)) if uid else None
        if p and p['excluded']:return
        visitor=hashlib.sha256(('campaign:'+session_hash).encode()).hexdigest()
        with self.s.db.transaction() as c:
            c.execute('INSERT OR IGNORE INTO campaign_visits VALUES (?,?,?)',(self.s.clock()//DAY,visitor,event))

    def admin(self):
        cfg=self.config()
        totals=self.s.db.one("SELECT COUNT(*) orders,COALESCE(SUM(budget_cents),0) committed FROM campaign_orders WHERE state!='released'")
        rows=self.s.db.query('SELECT co.*,o.status order_status,o.activated_at,o.price_cents,r.state reward_state,r.error_code,r.id reward_id FROM campaign_orders co JOIN orders o ON o.id=co.order_id LEFT JOIN campaign_rewards r ON r.order_id=o.id ORDER BY co.created_at DESC LIMIT 50')
        totals['delivered']=sum((o['budget_cents']//(o['bonus_seconds']//DAY+bool(o['inviter_id'])))*((o['bonus_seconds']//DAY if o['activated_at'] is not None else 0)+(1 if o['reward_state']=='applied' else 0)) for o in rows)
        stats=self.s.db.one("SELECT COUNT(*) orders,COALESCE(SUM(o.price_cents),0) revenue_cents,COALESCE(SUM(CASE WHEN co.inviter_id IS NOT NULL THEN 1 ELSE 0 END),0) referred FROM campaign_orders co JOIN orders o ON o.id=co.order_id WHERE o.paid_at IS NOT NULL")
        stats['refund_cents']=self.s.db.one("SELECT COALESCE(SUM(a.amount),0) n FROM manual_adjustments a JOIN campaign_orders co ON co.order_id=a.order_id WHERE a.kind='refund_record'")['n']
        stats['activated']=self.s.db.one("SELECT COUNT(*) n FROM campaign_orders co JOIN orders o ON o.id=co.order_id WHERE o.activated_at IS NOT NULL")['n']
        visits=self.s.db.query('SELECT event,COUNT(DISTINCT visitor) visitors FROM campaign_visits GROUP BY event')
        return dict(config=cfg,totals=totals,orders=rows,stats=stats,visits=visits,rewards=self.s.db.query('SELECT id,state,error_code,settle_at,claim_by FROM campaign_rewards ORDER BY created_at DESC LIMIT 50'))

    async def claim(self, uid, rid, target_id=None):
        async with self.lock:
            with self.s.db.transaction() as c:
                r=c.execute('SELECT * FROM campaign_rewards WHERE id=? AND user_id=?',(rid,uid)).fetchone()
                if not r: self.fail('not_found')
                if r['state']=='applied': return
                if self.source_blocked(c,r['order_id']):self.fail('campaign_reward_unavailable')
                if r['state'] not in ('ready','blocked'): self.fail('campaign_reward_unavailable')
                if r['claim_by'] and r['claim_by']<self.s.clock(): self.fail('campaign_reward_expired')
                if target_id:
                    e=c.execute("SELECT * FROM entitlements WHERE id=? AND user_id=? AND tier='plus' AND pool_policy='shared_5' AND status='active' AND expires_at>?",(target_id,uid,self.s.clock())).fetchone()
                    if not e: self.fail('campaign_target_invalid')
                    if e['expires_at']+DAY>self.config()['coverage_until']: self.fail('campaign_coverage_missing')
                else:
                    e=None
                    if c.execute("SELECT 1 FROM entitlements WHERE user_id=? AND tier='plus' AND status='active' AND expires_at>?",(uid,self.s.clock())).fetchone(): self.fail('campaign_target_invalid')
                c.execute("UPDATE campaign_rewards SET state='executing',target_id=?,before_expires_at=?,claim_until=0,next_attempt_at=0,updated_at=? WHERE id=?",(target_id,e['expires_at'] if e else None,self.s.clock(),rid))
            await self._execute(rid)

    def source_blocked(self,c,oid):
        return bool(c.execute("SELECT 1 FROM manual_adjustments WHERE order_id=? AND kind='refund_record'",(oid,)).fetchone() or c.execute("SELECT 1 FROM campaign_reviews WHERE order_id=? AND state IN ('dispute','refund','system_refund','late_paid')",(oid,)).fetchone() or c.execute("SELECT 1 FROM orders WHERE id=? AND status='refund_pending'",(oid,)).fetchone())

    async def _execute(self, rid):
        at=self.s.clock()
        with self.s.db.transaction() as c:
            r=dict(c.execute('SELECT * FROM campaign_rewards WHERE id=?',(rid,)).fetchone())
            if self.source_blocked(c,r['order_id']):
                c.execute("UPDATE campaign_rewards SET state='review',error_code='source_changed_during_execution',claim_until=0 WHERE id=?",(rid,))
                return
            if r['state']!='executing' or r['claim_until']>at or r['next_attempt_at']>at: return
            c.execute('UPDATE campaign_rewards SET claim_until=? WHERE id=?',(at+120,rid))
        try:
            if r['target_id']:
                await compensate(self.s.db,self.s.mirror,entitlement_id=r['target_id'],seconds=DAY,reference=r['operation_key'],actor='campaign',reason='settled referral reward',at=at,expected_expires_at=r['before_expires_at'])
                e=self.s.db.one('SELECT * FROM entitlements WHERE id=?',(r['target_id'],))
                expires=e['expires_at']
            else:
                if not r['reservation_id']:
                    cfg=self.config()
                    if at+DAY>cfg['coverage_until']: self.fail('campaign_coverage_missing')
                    reserve=await self.s.mirror.reserve(r['user_id'],'plus','shared_5',DAY,r['operation_key']+':reserve')
                    r['reservation_id']=reserve['reservation_id']
                    with self.s.db.transaction() as c:c.execute('UPDATE campaign_rewards SET reservation_id=? WHERE id=?',(r['reservation_id'],rid))
                g=await self.s.mirror.activate(r['reservation_id'],r['operation_key']+':activate')
                if g.get('tier')!='plus' or g.get('pool_policy')!='shared_5' or not g.get('grant_id') or type(g.get('expires_at')) is not int: raise ValueError('invalid reward grant')
                expires=g['expires_at']
                with self.s.db.transaction() as c:
                    c.execute("INSERT INTO entitlements VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT(grant_id) DO UPDATE SET expires_at=MAX(entitlements.expires_at,excluded.expires_at),retain_until=MAX(entitlements.retain_until,excluded.retain_until),updated_at=excluded.updated_at",(secrets.token_urlsafe(20),r['user_id'],g['grant_id'],'plus','shared_5',expires,g.get('retain_until',expires),g.get('account_alias','已绑定账号'),'active',at))
            with self.s.db.transaction() as c:
                c.execute("UPDATE campaign_rewards SET state='applied',after_expires_at=?,error_code='',claim_until=0,updated_at=? WHERE id=?",(expires,self.s.clock(),rid))
                Database.audit(c,'campaign','campaign.reward_applied',rid,'mirror reward confirmed',self.s.clock())
        except Exception as exc:
            terminal=isinstance(exc,MirrorError) and exc.status in (403,404,409)
            # Never change operation identity after an ambiguous result. Terminal conflicts require operator review.
            no_capacity=terminal and exc.status==409 and not r['target_id'] and not r['reservation_id']
            state='blocked' if no_capacity else ('review' if terminal else 'executing')
            code='capacity_unavailable' if no_capacity else ('reward_requires_review' if terminal else 'reward_retry_pending')
            with self.s.db.transaction() as c:
                c.execute('UPDATE campaign_rewards SET state=?,error_code=?,claim_until=0,next_attempt_at=?,attempts=attempts+1,claim_by=MAX(COALESCE(claim_by,0),?),updated_at=? WHERE id=?',(state,code,at+min(900,30*2**min(r['attempts'],5)),at+30*DAY,at,rid))

    async def reconcile(self):
        if self.lock.locked(): return
        async with self.lock:
            at=self.s.clock()
            with self.s.db.transaction() as c:
                late=c.execute("SELECT 1 FROM campaign_orders co JOIN orders o ON o.id=co.order_id WHERE co.state='released' AND o.paid_at IS NOT NULL LIMIT 1").fetchone()
                if late:
                    c.execute("UPDATE campaign_config SET enabled=0 WHERE id=1")
                    c.execute("INSERT INTO campaign_reviews(order_id,state,reason,updated_at) SELECT co.order_id,'late_paid','released promise received late payment; reconcile budget before reopening',? FROM campaign_orders co JOIN orders o ON o.id=co.order_id WHERE co.state='released' AND o.paid_at IS NOT NULL ON CONFLICT(order_id) DO UPDATE SET state='late_paid',reason=excluded.reason,updated_at=excluded.updated_at",(at,))
                for r in c.execute("SELECT r.*,o.status order_status,o.activated_at,o.paid_at FROM campaign_rewards r JOIN orders o ON o.id=r.order_id WHERE r.state!='cancelled' LIMIT 250").fetchall():
                    review=c.execute('SELECT state FROM campaign_reviews WHERE order_id=?',(r['order_id'],)).fetchone()
                    refund=c.execute("SELECT 1 FROM manual_adjustments WHERE order_id=? AND kind='refund_record' LIMIT 1",(r['order_id'],)).fetchone()
                    full_refund=c.execute("SELECT COALESCE(SUM(amount),0)>=(SELECT price_cents FROM orders WHERE id=?) FROM manual_adjustments WHERE order_id=? AND kind='refund_record'",(r['order_id'],r['order_id'])).fetchone()[0]
                    if full_refund and r['state'] in ('pending','frozen','ready','blocked'):
                        c.execute("UPDATE campaign_rewards SET state='cancelled',error_code='source_refunded',updated_at=? WHERE id=?",(at,r['id']))
                        continue
                    hold=refund or r['order_status']=='refund_pending' or (review and review['state'] in ('dispute','refund','system_refund','late_paid'))
                    if hold:
                        if r['state'] not in ('applied','executing','review'):
                            c.execute("UPDATE campaign_rewards SET state='frozen',error_code='source_under_review',updated_at=? WHERE id=?",(at,r['id']))
                        elif r['state']=='applied':
                            c.execute("UPDATE campaign_rewards SET error_code='applied_reward_requires_review' WHERE id=?",(r['id'],))
                        continue
                    if r['state']=='frozen' and review and review['state']=='clear':
                        c.execute("UPDATE campaign_rewards SET state='pending',error_code='' WHERE id=?",(r['id'],))
                    if r['order_status']=='active' and r['activated_at'] is not None and r['state'] in ('pending','frozen'):
                        settle=r['activated_at']+7*DAY
                        c.execute('UPDATE campaign_rewards SET settle_at=? WHERE id=?',(settle,r['id']))
                        if at>=settle:
                            c.execute("UPDATE campaign_rewards SET state='ready',claim_by=?,updated_at=? WHERE id=?",(at+30*DAY,at,r['id']))
                c.execute("UPDATE campaign_orders SET state='committed' WHERE state='held' AND order_id IN (SELECT id FROM orders WHERE paid_at IS NOT NULL)")
                c.execute("UPDATE campaign_rewards SET claim_by=MAX(claim_by,?) WHERE state='blocked'",(at+30*DAY,))
                c.execute("UPDATE campaign_rewards SET state='expired' WHERE state='ready' AND claim_by<?",(at,))
            for r in self.s.db.query("SELECT * FROM campaign_rewards WHERE state='ready' LIMIT 50"):
                ents=self.s.db.query("SELECT * FROM entitlements WHERE user_id=? AND tier='plus' AND pool_policy='shared_5' AND status='active' AND expires_at>?",(r['user_id'],at))
                if len(ents)==1 and ents[0]['expires_at']+DAY<=self.config()['coverage_until']:
                    with self.s.db.transaction() as c:c.execute("UPDATE campaign_rewards SET state='executing',target_id=?,before_expires_at=? WHERE id=? AND state='ready'",(ents[0]['id'],ents[0]['expires_at'],r['id']))
            for r in self.s.db.query("SELECT id FROM campaign_rewards WHERE state='executing' AND next_attempt_at<=? LIMIT 25",(at,)): await self._execute(r['id'])
