-- SwineGuard Monitor database schema (SQLite).
-- Applied automatically on start-up by db.init_db(); safe to run more than once.

CREATE TABLE IF NOT EXISTS users (
    id                        INTEGER PRIMARY KEY AUTOINCREMENT,
    username                  TEXT    NOT NULL UNIQUE COLLATE NOCASE,
    full_name                 TEXT    NOT NULL,
    email                     TEXT    NOT NULL UNIQUE COLLATE NOCASE,
    role                      TEXT    NOT NULL CHECK (role IN ('admin', 'farmer')),
    password_hash             TEXT    NOT NULL,
    email_verified            INTEGER NOT NULL DEFAULT 0,
    must_change_password      INTEGER NOT NULL DEFAULT 0,   -- 1 = admin-issued temporary password
    temp_password_expires_at  INTEGER,                      -- epoch seconds; NULL when no temp password
    is_active                 INTEGER NOT NULL DEFAULT 1,
    created_by                INTEGER,
    created_at                TEXT    NOT NULL,
    last_login_at             TEXT,
    password_changed_at       TEXT
);

-- E-mail verification and password-reset tokens. Only a SHA-256 hash of each token is stored.
CREATE TABLE IF NOT EXISTS auth_tokens (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    purpose     TEXT    NOT NULL CHECK (purpose IN ('verify_email', 'reset_password')),
    token_hash  TEXT    NOT NULL UNIQUE,
    expires_at  INTEGER NOT NULL,                           -- epoch seconds
    used_at     INTEGER,                                    -- set once; a used token is dead
    created_at  INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tokens_user ON auth_tokens(user_id, purpose);

-- One row per recipient, so every user has their own read / unread state.
CREATE TABLE IF NOT EXISTS notifications (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id      INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    category     TEXT    NOT NULL DEFAULT 'system',
    level        TEXT    NOT NULL DEFAULT 'info' CHECK (level IN ('info', 'success', 'warning', 'critical')),
    title        TEXT    NOT NULL,
    message      TEXT    NOT NULL DEFAULT '',
    link         TEXT,
    activity_id  INTEGER,                                   -- activity_logs.id that triggered it
    created_at   TEXT    NOT NULL,
    read_at      TEXT
);
CREATE INDEX IF NOT EXISTS idx_notif_user ON notifications(user_id, read_at, id);

-- Append-only audit trail. Each row stores a hash that covers the previous row's hash,
-- so editing or removing an old row breaks the chain (see Activity Logs > Verify integrity).
CREATE TABLE IF NOT EXISTS activity_logs (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id      INTEGER,                                   -- no foreign key: logs outlive deleted users
    username     TEXT    NOT NULL,
    role         TEXT    NOT NULL,
    action       TEXT    NOT NULL,
    module       TEXT    NOT NULL,
    description  TEXT    NOT NULL,
    status       TEXT    NOT NULL DEFAULT 'success' CHECK (status IN ('success', 'failed', 'warning', 'info')),
    ip_address   TEXT,
    created_at   TEXT    NOT NULL,
    prev_hash    TEXT    NOT NULL,
    entry_hash   TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_logs_created ON activity_logs(created_at);
CREATE INDEX IF NOT EXISTS idx_logs_action  ON activity_logs(action);

CREATE TRIGGER IF NOT EXISTS activity_logs_no_update
BEFORE UPDATE ON activity_logs
BEGIN SELECT RAISE(ABORT, 'activity_logs is append-only'); END;

CREATE TRIGGER IF NOT EXISTS activity_logs_no_delete
BEFORE DELETE ON activity_logs
BEGIN SELECT RAISE(ABORT, 'activity_logs is append-only'); END;

-- Small key/value store for the scheduler (e.g. date of the last daily summary).
CREATE TABLE IF NOT EXISTS app_state (
    key    TEXT PRIMARY KEY,
    value  TEXT
);
