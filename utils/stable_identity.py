"""Additive stable keys for legacy account and SaaS-auth rows.

SQLite owns initialization so direct import SQL and older DAO paths agree.
No credential or email is part of the generated identity.
"""


def initialize(conn) -> None:
    """Install/backfill keys atomically; never rewrite business entitlements."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        for table, column, declaration in (
            ("accounts", "account_id", "TEXT"),
            ("accounts", "credential_version", "INTEGER NOT NULL DEFAULT 1"),
            ("user_auth", "user_id", "TEXT"),
        ):
            columns = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
            if column not in columns:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {declaration}")
        conn.execute("UPDATE accounts SET account_id=lower(hex(randomblob(16))) "
                     "WHERE account_id IS NULL OR account_id=''")
        conn.execute("UPDATE accounts SET credential_version=1 "
                     "WHERE credential_version IS NULL OR credential_version<1")
        conn.execute("UPDATE user_auth SET user_id=lower(hex(randomblob(16))) "
                     "WHERE user_id IS NULL OR user_id=''")
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_accounts_stable_id ON accounts(account_id)")
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_user_auth_stable_id ON user_auth(user_id)")
        conn.execute("""
            CREATE TRIGGER IF NOT EXISTS accounts_stable_id_insert
            AFTER INSERT ON accounts
            WHEN NEW.account_id IS NULL OR NEW.account_id=''
            BEGIN
                UPDATE accounts SET account_id=lower(hex(randomblob(16)))
                WHERE token=NEW.token;
            END
        """)
        conn.execute("""
            CREATE TRIGGER IF NOT EXISTS user_auth_stable_id_insert
            AFTER INSERT ON user_auth
            WHEN NEW.user_id IS NULL OR NEW.user_id=''
            BEGIN
                UPDATE user_auth SET user_id=lower(hex(randomblob(16)))
                WHERE email=NEW.email;
            END
        """)
        conn.execute("""
            CREATE TRIGGER IF NOT EXISTS accounts_credential_rotation
            AFTER UPDATE OF token ON accounts
            WHEN OLD.token IS NOT NEW.token
            BEGIN
                UPDATE accounts SET account_id=OLD.account_id,
                    credential_version=OLD.credential_version+1
                WHERE token=NEW.token;
            END
        """)
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
