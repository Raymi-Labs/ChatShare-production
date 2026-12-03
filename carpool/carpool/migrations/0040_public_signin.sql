CREATE TABLE pb_signin_accounts (
    subject TEXT PRIMARY KEY,
    visitor_token TEXT NOT NULL,
    visitor_hash TEXT NOT NULL UNIQUE REFERENCES pb_visitors(visitor_hash)
);
CREATE TABLE pb_signin_sessions (
    session_hash TEXT PRIMARY KEY,
    visitor_hash TEXT NOT NULL REFERENCES pb_signin_accounts(visitor_hash),
    expires_at INTEGER NOT NULL
);
CREATE INDEX pb_signin_session_visitor ON pb_signin_sessions(visitor_hash, expires_at);
CREATE INDEX pb_signin_session_expiry ON pb_signin_sessions(expires_at);
CREATE TABLE pb_signin_tickets (
    ticket_hash TEXT PRIMARY KEY REFERENCES pb_tickets(ticket_hash) ON DELETE CASCADE,
    session_hash TEXT NOT NULL REFERENCES pb_signin_sessions(session_hash) ON DELETE CASCADE
);
CREATE INDEX pb_signin_ticket_session ON pb_signin_tickets(session_hash);
CREATE TABLE pb_signin_used_states (
    state_hash TEXT PRIMARY KEY,
    expires_at INTEGER NOT NULL
);
CREATE INDEX pb_signin_state_expiry ON pb_signin_used_states(expires_at);
