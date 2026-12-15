"""SQLite helpers: one short-lived connection per operation (safe with Flask's threads)."""
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime

import config


def now_str():
    """Local server time, same format as the readings CSV."""
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _connect():
    conn = sqlite3.connect(config.DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 10000")
    return conn


@contextmanager
def db():
    """with db() as conn: ...  -> commits on success, rolls back on error, always closes."""
    conn = _connect()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db():
    os.makedirs(os.path.dirname(config.DB_PATH) or ".", exist_ok=True)
    with open(os.path.join(config.BASE_DIR, "schema.sql"), "r", encoding="utf-8") as f:
        schema = f.read()
    conn = _connect()
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(schema)
        conn.commit()
    finally:
        conn.close()
    try:
        os.chmod(config.DB_PATH, 0o600)
    except OSError:
        pass


def get_state(key, default=None):
    with db() as conn:
        row = conn.execute("SELECT value FROM app_state WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def set_state(key, value):
    with db() as conn:
        conn.execute("INSERT INTO app_state(key, value) VALUES(?, ?) "
                     "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, str(value)))
