"""Verified handoff importer. Dry-run default; never moves accounts or credentials.

Consumes an operator-reviewed manifest, verifies each already-created mirror grant,
then atomically imports the business identity/order/entitlement mapping. It cannot
manufacture proof of an account or historical content handoff.
"""
import argparse,asyncio,hashlib,json,sqlite3,time
from pathlib import Path
from .config import Settings
from .adapters import MirrorClient
from .db import Database
from .security import email as normalize_email

REQUIRED={'source_id','user_id','email','password_hash','verified_at','order_id','price_cents','paid_at','tier','pool_policy','seat_limit','expires_at','retain_until','grant_id','original_account_ref','bound_account_ref','ownership_verified','handoff_verified'}

def validate_manifest(rows):
    if not isinstance(rows,list) or not rows:raise ValueError('nonempty manifest list required')
    seen=set();emails={};grants=set()
    for r in rows:
        if not isinstance(r,dict) or not REQUIRED<=set(r):raise ValueError('missing manifest fields')
        if any(k in r for k in ('session_token','access_token','st','password','proxy_url')):raise ValueError('credentials forbidden in migration manifest')
        if not r['ownership_verified'] is True or not r['handoff_verified'] is True:raise ValueError('unverified content ownership or account handoff')
        if not r['original_account_ref'] or r['original_account_ref']!=r['bound_account_ref']:raise ValueError('original account mismatch')
        if r['tier'] not in ('plus','pro') or r['pool_policy'] not in ('shared_5','shared_3','exclusive'):raise ValueError('unsupported original promise; requires explicit compatibility plan')
        if r['seat_limit']!={'shared_5':5,'shared_3':3,'exclusive':1}[r['pool_policy']]:raise ValueError('seat promise mismatch')
        if r['source_id'] in seen or r['grant_id'] in grants:raise ValueError('duplicate source or grant')
        seen.add(r['source_id']);grants.add(r['grant_id'])
        mail=normalize_email(r['email']);r['email']=mail
        if mail in emails and emails[mail]!=r['user_id']:raise ValueError('identity collision')
        emails[mail]=r['user_id']
        if not r['password_hash'].startswith(('pbkdf2_sha256$','scrypt$')):raise ValueError('unsupported password hash; use verified reset flow')
        if any(type(r[k]) is not int or r[k]<0 for k in ('price_cents','paid_at','verified_at','expires_at','retain_until')):raise ValueError('invalid numeric metadata')
        if r['verified_at']<=0 or r['retain_until']<r['expires_at']:raise ValueError('invalid identity or retention')
    return rows

def _record_review(c, r, at):
    c.execute("""INSERT INTO migration_rows VALUES (?,?,?,?,?,?,?)
        ON CONFLICT(source_id) DO UPDATE SET user_ref=excluded.user_ref,
        order_ref=excluded.order_ref,account_ref=excluded.account_ref,
        promise=excluded.promise,state=excluded.state""",
        (r['source_id'],r['user_id'],r['order_id'],r['bound_account_ref'],
         f"{r['tier']} / {r['pool_policy']} / {r['seat_limit']} seats",'verified',at))


async def import_verified(db,mirror,rows,*,apply=False,actor='migration',at=None):
    rows=validate_manifest(rows);at=int(time.time()) if at is None else at
    verified=[]
    for r in rows:
        g=await mirror.get_grant(r['grant_id'])
        # Mirror safe alias must match reviewed handoff identity; no raw credential read.
        if g.get('account_alias')!=r['bound_account_ref']:raise ValueError('mirror original account cannot be verified')
        if g.get('tier')!=r['tier'] or g.get('pool_policy')!=r['pool_policy']:raise ValueError('mirror promise mismatch')
        if g.get('expires_at',0)<r['expires_at'] or g.get('retain_until',0)<r['retain_until'] or g.get('released_at') is not None:raise ValueError('mirror rights shortened or released')
        verified.append((r,g))
    with db.transaction() as c:
        c.execute('CREATE TABLE IF NOT EXISTS legacy_imports(source_id TEXT PRIMARY KEY,payload_hash TEXT NOT NULL,user_id TEXT NOT NULL,order_id TEXT NOT NULL,grant_id TEXT NOT NULL,imported_at INTEGER NOT NULL)')
        count=0
        for r,g in verified:
            digest=hashlib.sha256(json.dumps(r,sort_keys=True,separators=(',',':')).encode()).hexdigest()
            old=c.execute('SELECT * FROM legacy_imports WHERE source_id=?',(r['source_id'],)).fetchone()
            if old:
                if old['payload_hash']!=digest:raise ValueError('existing migration source changed')
                if apply:_record_review(c,r,at)
                continue
            existing=c.execute('SELECT * FROM users WHERE id=? OR email=?',(r['user_id'],r['email'])).fetchall()
            if existing and (len(existing)!=1 or existing[0]['id']!=r['user_id'] or existing[0]['email']!=r['email']):raise ValueError('existing user mapping conflict')
            if c.execute('SELECT 1 FROM orders WHERE id=?',(r['order_id'],)).fetchone() or c.execute('SELECT 1 FROM entitlements WHERE grant_id=?',(r['grant_id'],)).fetchone():raise ValueError('existing order or entitlement conflict')
            count+=1
            if not apply:continue
            c.execute('INSERT OR IGNORE INTO users(id,email,password_hash,verified_at,created_at) VALUES (?,?,?,?,?)',(r['user_id'],r['email'],r['password_hash'],r['verified_at'],r['verified_at']))
            duration=max(1,r['expires_at']-r['paid_at']);title=f"{r['tier']} / legacy {r['seat_limit']} seats"
            c.execute('''INSERT INTO orders(id,user_id,request_key,request_body,product_id,tier,pool_policy,duration_seconds,retention_seconds,price_cents,title,status,created_at,paid_at,activated_at,expires_at,grant_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',(r['order_id'],r['user_id'],'migration:'+r['source_id'],digest,'legacy:'+r['source_id'],r['tier'],r['pool_policy'],duration,r['retain_until']-r['expires_at'],r['price_cents'],title,'active',r['paid_at'],r['paid_at'],r['paid_at'],g['expires_at'],r['grant_id']))
            c.execute('INSERT INTO entitlements VALUES (?,?,?,?,?,?,?,?,?,?)',('legacy:'+r['source_id'],r['user_id'],r['grant_id'],r['tier'],r['pool_policy'],g['expires_at'],g['retain_until'],g['account_alias'],'active',at))
            c.execute('INSERT INTO legacy_imports VALUES (?,?,?,?,?,?)',(r['source_id'],digest,r['user_id'],r['order_id'],r['grant_id'],at))
            _record_review(c,r,at)
            Database.audit(c,actor,'migration.imported',r['order_id'],'original identity/account/promise verified',at)
        if not apply:c.rollback() # dry-run does not even retain helper DDL
    return {'checked':len(rows),'new':count,'applied':bool(apply)}

async def run(args):
    cfg=Settings.load();mirror=MirrorClient(cfg)
    try:
        with open(args.manifest,encoding='utf8') as f:rows=json.load(f)
        result=await import_verified(Database(cfg.database_path),mirror,rows,apply=args.apply,actor=args.actor)
        print(json.dumps(result)) # counts only, no emails/hashes/account identities
    finally:await mirror.close()

def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--manifest',required=True);p.add_argument('--apply',action='store_true');p.add_argument('--actor',required=True)
    asyncio.run(run(p.parse_args()))
if __name__=='__main__':main()
