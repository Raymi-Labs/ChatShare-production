"""Account resource observations and fixed-seat ledgers.

Callers own a BEGIN IMMEDIATE transaction for mutations. No timer refunds a
possibly accepted request. Official measurements are observations, never a
promise that outside use cannot race our admission.
"""
from datetime import datetime
import math
import time

FEATURES = {'deep_research', 'image_gen', 'file_upload', 'paste_text_to_file', 'reason'}
OPEN = ('reserved', 'accepted', 'reconciling')

class QuotaDenied(ValueError):
    pass


def migrate(c):
    schema='''
    CREATE TABLE IF NOT EXISTS feature_quota_resource_aliases (
      credential_id TEXT PRIMARY KEY,resource_id TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS feature_quota_snapshots (
      account_id TEXT NOT NULL,feature TEXT NOT NULL,cycle INTEGER NOT NULL,
      remaining INTEGER NOT NULL CHECK(remaining>=0),reset_at REAL NOT NULL,
      observed_at INTEGER NOT NULL,PRIMARY KEY(account_id,feature));
    CREATE TABLE IF NOT EXISTS feature_quota_cycles (
      account_id TEXT NOT NULL,feature TEXT NOT NULL,cycle INTEGER NOT NULL,
      capacity INTEGER NOT NULL,initial_amount INTEGER NOT NULL,
      PRIMARY KEY(account_id,feature,cycle));
    CREATE TABLE IF NOT EXISTS feature_quota_shares (
      account_id TEXT NOT NULL,feature TEXT NOT NULL,cycle INTEGER NOT NULL,
      slot INTEGER NOT NULL,amount INTEGER NOT NULL CHECK(amount>=0),
      PRIMARY KEY(account_id,feature,cycle,slot));
    CREATE TABLE IF NOT EXISTS feature_quota_slots (
      account_id TEXT NOT NULL,slot INTEGER NOT NULL,owner TEXT,
      PRIMARY KEY(account_id,slot),UNIQUE(account_id,owner));
    CREATE TABLE IF NOT EXISTS feature_quota_reservations (
      request_id TEXT PRIMARY KEY,account_id TEXT NOT NULL,feature TEXT NOT NULL,
      cycle INTEGER NOT NULL,slot INTEGER NOT NULL,owner TEXT NOT NULL,
      state TEXT NOT NULL CHECK(state IN ('reserved','accepted','consumed','released','reconciling')),
      created_at INTEGER NOT NULL,updated_at INTEGER NOT NULL);
    CREATE TABLE IF NOT EXISTS feature_quota_owner_limits (
      owner TEXT NOT NULL,feature TEXT NOT NULL,ceiling INTEGER NOT NULL,
      since REAL NOT NULL,until REAL NOT NULL,PRIMARY KEY(owner,feature));
    CREATE TABLE IF NOT EXISTS feature_quota_request_owners (
      request_id TEXT PRIMARY KEY, pid INTEGER NOT NULL);
    CREATE TABLE IF NOT EXISTS feature_quota_submissions (
      request_id TEXT PRIMARY KEY, submitted_at REAL NOT NULL);
    CREATE TABLE IF NOT EXISTS feature_quota_adjustments (
      id INTEGER PRIMARY KEY, account_id TEXT NOT NULL,feature TEXT NOT NULL,
      cycle INTEGER NOT NULL,amount INTEGER NOT NULL,reason TEXT NOT NULL,created_at REAL NOT NULL);
    CREATE INDEX IF NOT EXISTS feature_quota_reservation_scope ON
      feature_quota_reservations(account_id,feature,cycle,slot,state);
    '''
    for statement in schema.split(';'):
        if statement.strip():c.execute(statement)


def parse_observations(payload):
    """Only the observed upstream envelope; never search arbitrary user text."""
    if not isinstance(payload, dict) or not isinstance(payload.get('limits_progress'), list):
        return []
    result=[]
    for item in payload['limits_progress']:
        if not isinstance(item,dict) or not isinstance(item.get('feature_name'),str) or item['feature_name'] not in FEATURES:
            continue
        value=item.get('remaining');reset=item.get('reset_after')
        if type(value) is not int or value<0 or not isinstance(reset,str):
            continue
        try:
            dt=datetime.fromisoformat(reset.replace('Z','+00:00'))
            if dt.tzinfo is None:continue
            stamp=dt.timestamp()
            if not math.isfinite(stamp):continue
        except (ValueError,OverflowError):continue
        result.append((item['feature_name'],value,stamp))
    return result


def observe(c,account,feature,remaining,reset_at,*,now):
    if (feature not in FEATURES or type(remaining) is not int or remaining<0
            or isinstance(reset_at,bool) or not isinstance(reset_at,(int,float))
            or not math.isfinite(reset_at) or reset_at<=now):
        raise ValueError('Invalid upstream quota observation')
    old=c.execute('SELECT cycle,remaining,reset_at,observed_at FROM feature_quota_snapshots '
                  'WHERE account_id=? AND feature=?',(account,feature)).fetchone()
    if old and now<old[3]:return old[0]
    cycle=old[0] if old else 0
    # Changing hints/rounding/rolling estimates do not mint another allocation.
    # A new period requires a fresh observation after the previous deadline.
    if old and now>=old[2] and reset_at>old[2]+60:
        cycle+=1
    # Before first use some upstream limits return now+window. Keep the first
    # allocation boundary; later actual expiry must be reconciled, not refilled.
    deadline=reset_at if not old or cycle!=old[0] else max(old[2],reset_at)
    c.execute('INSERT INTO feature_quota_snapshots VALUES(?,?,?,?,?,?) '
              'ON CONFLICT(account_id,feature) DO UPDATE SET cycle=excluded.cycle,'
              'remaining=excluded.remaining,reset_at=excluded.reset_at,observed_at=excluded.observed_at',
              (account,feature,cycle,remaining,deadline,now))
    return cycle


def allocate(c,account,feature,capacity,*,now):
    if type(capacity) is not int or not 1<=capacity<=10000:raise ValueError('Invalid capacity')
    s=c.execute('SELECT cycle,remaining,reset_at FROM feature_quota_snapshots '
                'WHERE account_id=? AND feature=?',(account,feature)).fetchone()
    if not s or s[2]<=now:raise QuotaDenied('quota_sync_required')
    old=c.execute('SELECT capacity FROM feature_quota_cycles WHERE account_id=? AND feature=? AND cycle=?',
                  (account,feature,s[0])).fetchone()
    if old:
        if old[0]!=capacity:raise QuotaDenied('quota_vehicle_size_changed')
        return
    unresolved=c.execute("SELECT COUNT(*) FROM feature_quota_reservations WHERE account_id=? AND feature=? "
                         "AND state IN ('reserved','accepted','reconciling')",(account,feature)).fetchone()[0]
    amount=max(0,s[1]-unresolved)
    c.execute('INSERT INTO feature_quota_cycles VALUES(?,?,?,?,?)',(account,feature,s[0],capacity,amount))
    base,remainder=divmod(amount,capacity)
    extra={(s[0]+i)%capacity for i in range(remainder)}
    c.executemany('INSERT INTO feature_quota_shares VALUES(?,?,?,?,?)',
                  [(account,feature,s[0],i,base+int(i in extra)) for i in range(capacity)])


def bind_slot(c,account,owner,capacity,*,now=None):
    now=time.time() if now is None else now
    previous=c.execute('SELECT account_id,slot FROM feature_quota_slots WHERE owner=? AND account_id<>?',
                       (owner,account)).fetchall()
    for source,slot in previous:
        view=balance(c,source,'deep_research',slot,now=now)
        if view.get('available') is not None and view.get('reset_at',0)>now:
            current=c.execute('SELECT until FROM feature_quota_owner_limits WHERE owner=? AND feature=?',
                              (owner,'deep_research')).fetchone()
            until=current[0] if current and current[0]>now else view['reset_at']
            c.execute('INSERT INTO feature_quota_owner_limits VALUES(?,?,?,?,?) '
                      'ON CONFLICT(owner,feature) DO UPDATE SET ceiling=excluded.ceiling,since=excluded.since,until=excluded.until',
                      (owner,'deep_research',view['available'],now,until))
        release_slot(c,source,owner,now=now)
    old=c.execute('SELECT slot FROM feature_quota_slots WHERE account_id=? AND owner=?',(account,owner)).fetchone()
    if old:return old[0]
    for slot in range(capacity):
        row=c.execute('SELECT owner FROM feature_quota_slots WHERE account_id=? AND slot=?',(account,slot)).fetchone()
        if row and row[0] is not None:continue
        c.execute('INSERT INTO feature_quota_slots VALUES(?,?,?) ON CONFLICT(account_id,slot) '
                  'DO UPDATE SET owner=excluded.owner',(account,slot,owner))
        return slot
    raise QuotaDenied('quota_no_vacant_slot')


def release_slot(c,account,owner,*,now=None):
    now=time.time() if now is None else now
    slot=c.execute('SELECT slot FROM feature_quota_slots WHERE account_id=? AND owner=?',(account,owner)).fetchone()
    if slot:
        view=balance(c,account,'deep_research',slot[0],now=now)
        if view.get('available') is not None and view.get('reset_at',0)>now:
            old=c.execute('SELECT until FROM feature_quota_owner_limits WHERE owner=? AND feature=?',
                          (owner,'deep_research')).fetchone()
            until=old[0] if old and old[0]>now else view['reset_at']
            c.execute('INSERT INTO feature_quota_owner_limits VALUES(?,?,?,?,?) '
                      'ON CONFLICT(owner,feature) DO UPDATE SET ceiling=excluded.ceiling,since=excluded.since,until=excluded.until',
                      (owner,'deep_research',view['available'],now,until))
    c.execute('UPDATE feature_quota_slots SET owner=NULL WHERE account_id=? AND owner=?',(account,owner))


def balance(c,account,feature,slot,*,now):
    s=c.execute('SELECT cycle,remaining,reset_at,observed_at FROM feature_quota_snapshots '
                'WHERE account_id=? AND feature=?',(account,feature)).fetchone()
    if not s:return {'status':'unknown','available':None}
    share=c.execute('SELECT amount FROM feature_quota_shares WHERE account_id=? AND feature=? AND cycle=? AND slot=?',
                    (account,feature,s[0],slot)).fetchone()
    if not share:return {'status':'unallocated','available':None,'observed_at':s[3],'reset_at':s[2]}
    counts=dict(c.execute('SELECT state,COUNT(*) FROM feature_quota_reservations '
                         'WHERE account_id=? AND feature=? AND cycle=? AND slot=? GROUP BY state',
                         (account,feature,s[0],slot)))
    consumed=counts.get('consumed',0);reserved=sum(counts.get(k,0) for k in OPEN)
    available=max(0,share[0]-consumed-reserved)
    owner=c.execute('SELECT owner FROM feature_quota_slots WHERE account_id=? AND slot=?',(account,slot)).fetchone()
    limit=None
    if owner and owner[0]:
        limit=c.execute('SELECT ceiling,since,until FROM feature_quota_owner_limits WHERE owner=? AND feature=? AND until>?',
                        (owner[0],feature,now)).fetchone()
        if limit:
            used=c.execute("SELECT COUNT(*) FROM feature_quota_reservations WHERE owner=? AND feature=? "
                           "AND created_at>=? AND state<>'released'",(owner[0],feature,limit[1])).fetchone()[0]
            available=min(available,max(0,limit[0]-used))
    return dict(status='sync_required' if now>=s[2] else 'measured',allocated=share[0],
                transfer_limited=limit is not None,consumed=consumed,reserved=reserved,available=available,
                reset_at=s[2],observed_at=s[3],cycle=s[0])


def reserve(c,request_id,account,feature,slot,owner,*,now):
    old=c.execute('SELECT account_id,feature,slot,owner,state FROM feature_quota_reservations WHERE request_id=?',
                  (request_id,)).fetchone()
    if old:
        if old[:4]!=(account,feature,slot,owner):raise QuotaDenied('quota_request_identity_conflict')
        if old[4]=='released':raise QuotaDenied('quota_request_released')
        return
    b=balance(c,account,feature,slot,now=now)
    if b['status']!='measured':raise QuotaDenied('quota_sync_required')
    if not b['available']:raise QuotaDenied('quota_share_exhausted')
    s=c.execute('SELECT remaining,observed_at FROM feature_quota_snapshots WHERE account_id=? AND feature=?',
                (account,feature)).fetchone()
    pending=c.execute("SELECT COUNT(*) FROM feature_quota_reservations WHERE account_id=? AND feature=? "
                      "AND (state IN ('reserved','accepted','reconciling') OR (state='consumed' AND updated_at>=?))",
                      (account,feature,s[1])).fetchone()[0]
    if s[0]<=pending:raise QuotaDenied('quota_upstream_exhausted')
    c.execute('INSERT INTO feature_quota_reservations VALUES(?,?,?,?,?,?,?,?,?)',
              (request_id,account,feature,b['cycle'],slot,owner,'reserved',now,now))


def settle(c,request_id,owner,state,*,now):
    if state not in (*OPEN,'consumed','released'):raise ValueError('Invalid quota state')
    row=c.execute('SELECT owner,state FROM feature_quota_reservations WHERE request_id=?',(request_id,)).fetchone()
    if not row or row[0]!=owner:raise QuotaDenied('quota_request_identity_conflict')
    if row[1]==state:return
    if row[1] in ('consumed','released'):raise QuotaDenied('quota_already_settled')
    if state=='reserved':raise QuotaDenied('quota_invalid_transition')
    c.execute('UPDATE feature_quota_reservations SET state=?,updated_at=? WHERE request_id=?',(state,now,request_id))


def reconcile_external(c, account, feature, *, now):
    """Shrink unused promises only after all local submissions are accounted for.

    A snapshot racing submission/completion cannot distinguish external usage
    from our own debit. Retain reservations until a later trusted measurement.
    """
    s=c.execute('SELECT cycle,remaining,observed_at FROM feature_quota_snapshots '
                'WHERE account_id=? AND feature=?',(account,feature)).fetchone()
    if not s:return
    pending=c.execute("SELECT 1 FROM feature_quota_reservations WHERE account_id=? AND feature=? "
                      "AND (state IN ('reserved','accepted','reconciling') OR updated_at>=?) LIMIT 1",
                      (account,feature,s[2])).fetchone()
    if pending:return
    rows=c.execute("SELECT s.slot,s.amount,COUNT(r.request_id) FROM feature_quota_shares s "
                   "LEFT JOIN feature_quota_reservations r ON r.account_id=s.account_id "
                   "AND r.feature=s.feature AND r.cycle=s.cycle AND r.slot=s.slot AND r.state='consumed' "
                   "WHERE s.account_id=? AND s.feature=? AND s.cycle=? GROUP BY s.slot,s.amount",
                   (account,feature,s[0])).fetchall()
    total=sum(max(0,amount-used) for _,amount,used in rows)
    if total<=s[1]:return
    # Largest remainder apportions the available inventory proportionally.
    portions=[(slot,used,*divmod(max(0,amount-used)*s[1],total)) for slot,amount,used in rows]
    left=s[1]-sum(row[2] for row in portions)
    priority=sorted(portions,key=lambda row:(-row[3],(row[0]-s[0])%len(rows)))
    extras={row[0] for row in priority[:left]}
    for slot,used,base,_ in portions:
        c.execute('UPDATE feature_quota_shares SET amount=? WHERE account_id=? AND feature=? AND cycle=? AND slot=?',
                  (used+base+int(slot in extras),account,feature,s[0],slot))
    c.execute('INSERT INTO feature_quota_adjustments(account_id,feature,cycle,amount,reason,created_at) '
              'VALUES(?,?,?,?,?,?)',(account,feature,s[0],total-s[1],'upstream_external_debit',now))
