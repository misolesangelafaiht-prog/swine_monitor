"""
Activity log / audit trail.

* log() appends one row. The row is hash-chained to the previous one.
* The table has no UPDATE or DELETE path in the app, and database triggers (schema.sql) refuse both.
* A log entry can ask for an in-app notification (notify=...), which links the log to the notification.
"""
import csv
import hashlib
import io
import threading

from db import db, now_str
from util import client_ip

_lock = threading.Lock()
GENESIS = "GENESIS"

MODULES = ["Authentication", "Accounts", "User Management", "Monitoring", "Notifications",
           "Calibration", "Reports", "Activity Logs", "System"]


def _entry_hash(prev_hash, created_at, user_id, username, role, action, module, description, status, ip):
    raw = "\x1f".join([prev_hash, created_at, str(user_id or ""), username, role, action, module,
                       description, status, ip or ""])
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def log(action, module, description, status="success", user=None, ip=None, notify=None):
    """
    Record an activity and return its id.

    user   : dict/Row with id, username, role (the actor). None = the system itself.
    notify : optional dict -> also creates in-app notifications for this activity:
             {"title", "message", "level", "category", "link",
              "roles": ["admin"], "users": [ids], "exclude": [ids]}
    """
    user_id = user["id"] if user else None
    username = user["username"] if user else "system"
    role = user["role"] if user else "system"
    ip = ip if ip is not None else client_ip()
    created_at = now_str()
    description = (description or "")[:500]
    with _lock, db() as conn:
        row = conn.execute("SELECT entry_hash FROM activity_logs ORDER BY id DESC LIMIT 1").fetchone()
        prev = row["entry_hash"] if row else GENESIS
        digest = _entry_hash(prev, created_at, user_id, username, role, action, module, description, status, ip)
        cur = conn.execute(
            "INSERT INTO activity_logs(user_id, username, role, action, module, description, status,"
            " ip_address, created_at, prev_hash, entry_hash) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (user_id, username, role, action, module, description, status, ip, created_at, prev, digest))
        log_id = cur.lastrowid
    if notify:
        import notifications
        try:
            recipients = notifications.recipients(roles=notify.get("roles"), users=notify.get("users"),
                                                  exclude=notify.get("exclude"))
            notifications.create(recipients, notify["title"], notify.get("message", ""),
                                 level=notify.get("level", "info"), category=notify.get("category", "system"),
                                 link=notify.get("link"), activity_id=log_id)
        except Exception as e:                      # a notification problem must never break the action
            print("[activity] notification error: " + str(e))
    return log_id


def _where(filters):
    clauses, params = [], []
    q = (filters.get("q") or "").strip()
    if q:
        like = "%" + q.replace("%", "").replace("_", "") + "%"
        clauses.append("(username LIKE ? OR action LIKE ? OR description LIKE ? OR module LIKE ? OR ip_address LIKE ?)")
        params += [like] * 5
    for key in ("module", "action", "status", "role"):
        if filters.get(key):
            clauses.append(key + " = ?")
            params.append(filters[key])
    if filters.get("user"):
        clauses.append("username LIKE ?")
        params.append("%" + filters["user"].strip() + "%")
    if filters.get("date_from"):
        clauses.append("created_at >= ?")
        params.append(filters["date_from"] + " 00:00:00")
    if filters.get("date_to"):
        clauses.append("created_at <= ?")
        params.append(filters["date_to"] + " 23:59:59")
    return (" WHERE " + " AND ".join(clauses)) if clauses else "", params


def query(filters, limit=50, offset=0):
    where, params = _where(filters)
    with db() as conn:
        total = conn.execute("SELECT COUNT(*) FROM activity_logs" + where, params).fetchone()[0]
        rows = conn.execute(
            "SELECT id, user_id, username, role, action, module, description, status, ip_address, created_at "
            "FROM activity_logs" + where + " ORDER BY id DESC LIMIT ? OFFSET ?",
            params + [limit, offset]).fetchall()
    return [dict(r) for r in rows], total


def export_csv(filters):
    where, params = _where(filters)
    with db() as conn:
        rows = conn.execute(
            "SELECT id, created_at, username, role, module, action, status, description, ip_address "
            "FROM activity_logs" + where + " ORDER BY id DESC LIMIT 50000", params).fetchall()
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["ID", "Date and time", "User", "Role", "Module", "Action", "Status", "Description", "IP address"])
    for r in rows:
        w.writerow([_csv_safe(v) for v in tuple(r)])
    return out.getvalue()


def _csv_safe(value):
    """Stop spreadsheet programs from running text that starts with = + - @ as a formula."""
    text = "" if value is None else str(value)
    return "'" + text if text[:1] in ("=", "+", "-", "@") else text


def filter_options():
    with db() as conn:
        modules = [r[0] for r in conn.execute("SELECT DISTINCT module FROM activity_logs ORDER BY module")]
        actions = [r[0] for r in conn.execute("SELECT DISTINCT action FROM activity_logs ORDER BY action")]
    return {"modules": modules, "actions": actions}


def verify_chain():
    """Recompute every hash. Returns {ok, checked, first_bad_id}."""
    prev = GENESIS
    checked = 0
    with db() as conn:
        for r in conn.execute("SELECT * FROM activity_logs ORDER BY id"):
            expect = _entry_hash(prev, r["created_at"], r["user_id"], r["username"], r["role"], r["action"],
                                 r["module"], r["description"], r["status"], r["ip_address"])
            if r["prev_hash"] != prev or r["entry_hash"] != expect:
                return {"ok": False, "checked": checked, "first_bad_id": r["id"]}
            prev = r["entry_hash"]
            checked += 1
    return {"ok": True, "checked": checked, "first_bad_id": None}
