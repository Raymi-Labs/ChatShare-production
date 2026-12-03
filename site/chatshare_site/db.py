"""One business database, short immediate transactions, no mirror DB access."""
import sqlite3
from contextlib import contextmanager
from pathlib import Path

SCHEMA='''
CREATE TABLE IF NOT EXISTS schema_versions(version INTEGER PRIMARY KEY, applied_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS users(id TEXT PRIMARY KEY,email TEXT NOT NULL UNIQUE COLLATE NOCASE,password_hash TEXT NOT NULL,verified_at INTEGER NOT NULL,is_admin INTEGER NOT NULL DEFAULT 0,created_at INTEGER NOT NULL,preferences TEXT NOT NULL DEFAULT '{}');
CREATE TABLE IF NOT EXISTS sessions(token_hash TEXT PRIMARY KEY,user_id TEXT REFERENCES users(id),csrf TEXT NOT NULL,created_at INTEGER NOT NULL,expires_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS challenges(id TEXT PRIMARY KEY,email TEXT NOT NULL COLLATE NOCASE,purpose TEXT NOT NULL,code_hash TEXT NOT NULL,created_at INTEGER NOT NULL,expires_at INTEGER NOT NULL,used_at INTEGER,attempts INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS challenges_lookup ON challenges(email,purpose,created_at DESC);
CREATE TABLE IF NOT EXISTS rate_events(scope TEXT NOT NULL,at INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS rates_lookup ON rate_events(scope,at);
CREATE TABLE IF NOT EXISTS products(product_id TEXT PRIMARY KEY,enabled INTEGER NOT NULL DEFAULT 1);
CREATE TABLE IF NOT EXISTS orders(id TEXT PRIMARY KEY,user_id TEXT NOT NULL REFERENCES users(id),request_key TEXT NOT NULL,request_body TEXT NOT NULL,product_id TEXT NOT NULL,tier TEXT NOT NULL,pool_policy TEXT NOT NULL,duration_seconds INTEGER NOT NULL,retention_seconds INTEGER NOT NULL,price_cents INTEGER NOT NULL,title TEXT NOT NULL,status TEXT NOT NULL,reservation_id TEXT,reserved_until INTEGER,renew_grant_id TEXT,expected_expires_at INTEGER,created_at INTEGER NOT NULL,paid_at INTEGER,activated_at INTEGER,expires_at INTEGER,grant_id TEXT,error_code TEXT,next_attempt_at INTEGER NOT NULL DEFAULT 0,attempts INTEGER NOT NULL DEFAULT 0,claim_until INTEGER NOT NULL DEFAULT 0,UNIQUE(user_id,request_key));
CREATE INDEX IF NOT EXISTS order_reconcile ON orders(status,next_attempt_at,created_at);
CREATE TABLE IF NOT EXISTS payment_events(provider_txn TEXT PRIMARY KEY,order_id TEXT NOT NULL REFERENCES orders(id),price_cents INTEGER NOT NULL,received_at INTEGER NOT NULL);
CREATE UNIQUE INDEX IF NOT EXISTS order_one_payment ON payment_events(order_id);
CREATE TABLE IF NOT EXISTS payment_checks(order_id TEXT PRIMARY KEY REFERENCES orders(id),checked_at INTEGER NOT NULL DEFAULT 0,next_attempt_at INTEGER NOT NULL DEFAULT 0,claim_until INTEGER NOT NULL DEFAULT 0,attempts INTEGER NOT NULL DEFAULT 0,result TEXT NOT NULL DEFAULT '',error_code TEXT NOT NULL DEFAULT '');
CREATE INDEX IF NOT EXISTS payment_check_due ON payment_checks(next_attempt_at,claim_until);
CREATE TABLE IF NOT EXISTS entitlements(id TEXT PRIMARY KEY,user_id TEXT NOT NULL REFERENCES users(id),grant_id TEXT NOT NULL UNIQUE,tier TEXT NOT NULL,pool_policy TEXT NOT NULL,expires_at INTEGER NOT NULL,retain_until INTEGER NOT NULL,account_alias TEXT NOT NULL DEFAULT '',status TEXT NOT NULL,updated_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS audit(id INTEGER PRIMARY KEY,actor TEXT NOT NULL,action TEXT NOT NULL,object_id TEXT NOT NULL,reason TEXT NOT NULL,at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS migration_rows(source_id TEXT PRIMARY KEY,user_ref TEXT NOT NULL,order_ref TEXT NOT NULL,account_ref TEXT NOT NULL,promise TEXT NOT NULL,state TEXT NOT NULL,created_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS manual_adjustments(id TEXT PRIMARY KEY,order_id TEXT NOT NULL,kind TEXT NOT NULL,amount INTEGER NOT NULL,reason TEXT NOT NULL,at INTEGER NOT NULL);
'''
class Database:
    def __init__(self,path):
        self.path=str(path)
        Path(self.path).parent.mkdir(parents=True,exist_ok=True)
        c=self.connect()
        try:
            c.execute('PRAGMA journal_mode=WAL');c.executescript(SCHEMA)
            c.execute("INSERT OR IGNORE INTO schema_versions VALUES (1,CAST(strftime('%s','now') AS INTEGER))")
            c.execute('BEGIN IMMEDIATE')
            if not any(row[1]=='banned_at' for row in c.execute('PRAGMA table_info(users)')):
                c.execute('ALTER TABLE users ADD COLUMN banned_at INTEGER')
            c.execute("INSERT OR IGNORE INTO schema_versions VALUES (2,CAST(strftime('%s','now') AS INTEGER))")
            c.commit()
        finally:c.close()
    def connect(self):
        c=sqlite3.connect(self.path,timeout=10,isolation_level=None)
        c.row_factory=sqlite3.Row;c.execute('PRAGMA foreign_keys=ON');c.execute('PRAGMA busy_timeout=10000')
        return c
    @contextmanager
    def transaction(self):
        c=self.connect()
        try:
            c.execute('BEGIN IMMEDIATE');yield c;c.commit()
        except BaseException:c.rollback();raise
        finally:c.close()
    def query(self,sql,args=()):
        c=self.connect()
        try:return [dict(r) for r in c.execute(sql,args).fetchall()]
        finally:c.close()
    def one(self,sql,args=()):
        rows=self.query(sql,args);return rows[0] if rows else None
    @staticmethod
    def audit(c,actor,action,object_id,reason,at):
        c.execute('INSERT INTO audit(actor,action,object_id,reason,at) VALUES (?,?,?,?,?)',(actor,action,object_id,reason,at))
