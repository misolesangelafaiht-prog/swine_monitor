"""JSON API used by the dashboard: notifications (with live stream), user management, activity logs."""
import time

from flask import Blueprint, Response, g, jsonify, request, stream_with_context
from werkzeug.security import generate_password_hash

import accounts
import activity
import config
import mailer
import notifications
from accounts import EMAIL_RE, USERNAME_RE, current_user, generate_temp_password
from db import db, now_str
from util import base_url

bp = Blueprint("api", __name__)
ROLES = ("admin", "farmer")


def _public_user(r):
    temp_pending = bool(r["must_change_password"])
    return {"id": r["id"], "username": r["username"], "full_name": r["full_name"], "email": r["email"],
            "role": r["role"], "is_active": bool(r["is_active"]), "email_verified": bool(r["email_verified"]),
            "temp_password_pending": temp_pending,
            "temp_password_expired": bool(temp_pending and r["temp_password_expires_at"] and r["temp_password_expires_at"] < time.time()),
            "created_at": r["created_at"], "last_login_at": r["last_login_at"]}


def _int_arg(name, default, lo, hi):
    try:
        return min(max(int(request.args.get(name, default)), lo), hi)
    except (TypeError, ValueError):
        return default


# ══ me ═══════════════════════════════════════════════════════════════════════
@bp.route("/api/me")
def me():
    u = current_user()
    return jsonify({"id": u["id"], "username": u["username"], "full_name": u["full_name"], "email": u["email"], "role": u["role"]})


# ══ notifications ════════════════════════════════════════════════════════════
@bp.route("/api/notifications")
def notifications_list():
    u = current_user()
    only_unread = request.args.get("filter") == "unread"
    items, total = notifications.list_for(u["id"], only_unread, _int_arg("limit", 30, 1, 100), _int_arg("offset", 0, 0, 10 ** 6))
    return jsonify({"items": items, "total": total, "unread": notifications.unread_count(u["id"])})


@bp.route("/api/notifications/stream")
def notifications_stream():
    """Server-Sent Events: new notifications and unread-count changes arrive here without any page refresh."""
    u = current_user()
    resp = Response(stream_with_context(notifications.stream(u["id"])), mimetype="text/event-stream")
    resp.headers["Cache-Control"] = "no-cache, no-transform"
    resp.headers["X-Accel-Buffering"] = "no"              # keep proxies from holding the stream back
    resp.headers["Connection"] = "keep-alive"
    return resp


@bp.route("/api/notifications/<int:nid>/read", methods=["POST"])
def notification_read(nid):
    data = request.get_json(silent=True) or {}
    read = bool(data.get("read", True))
    if not notifications.set_read(current_user()["id"], nid, read):
        return jsonify({"ok": False, "error": "not found"}), 404
    return jsonify({"ok": True, "unread": notifications.unread_count(current_user()["id"])})


@bp.route("/api/notifications/read-all", methods=["POST"])
def notifications_read_all():
    notifications.mark_all_read(current_user()["id"])
    return jsonify({"ok": True, "unread": 0})


# ══ client-reported events (CSV export button etc.) ══════════════════════════
@bp.route("/api/activity/report-export", methods=["POST"])
def log_report_export():
    activity.log("REPORT_EXPORT", "Reports", "Downloaded a monitoring report (CSV).", user=current_user())
    return jsonify({"ok": True})


# ══ user management (admin only - enforced in app.before_request too) ════════
def _active_admin_count(conn, excluding=None):
    q = "SELECT COUNT(*) FROM users WHERE role = 'admin' AND is_active = 1"
    args = []
    if excluding is not None:
        q += " AND id != ?"
        args.append(excluding)
    return conn.execute(q, args).fetchone()[0]


def _issue_temp_password(target, actor):
    """Give the user a new temporary password, e-mail it, and force a change at next sign-in."""
    temp = generate_temp_password()
    hours = config.TEMP_PASSWORD_HOURS
    with db() as conn:
        conn.execute("UPDATE users SET password_hash = ?, must_change_password = 1, temp_password_expires_at = ? WHERE id = ?",
                     (generate_password_hash(temp), int(time.time()) + hours * 3600, target["id"]))
    notifications.hub.close_user(target["id"])           # their open sessions end (password changed)
    ok, err = mailer.send_temp_password(target, temp, base_url() + "/login", hours)
    return ok, err


@bp.route("/api/admin/users")
def users_list():
    with db() as conn:
        rows = conn.execute("SELECT * FROM users ORDER BY role, username").fetchall()
    return jsonify({"users": [_public_user(r) for r in rows], "me": current_user()["id"]})


@bp.route("/api/admin/users", methods=["POST"])
def users_create():
    actor = current_user()
    d = request.get_json(silent=True) or {}
    full_name = (d.get("full_name") or "").strip()
    username = (d.get("username") or "").strip()
    email = (d.get("email") or "").strip()
    role = d.get("role")
    if not (2 <= len(full_name) <= 80):
        return jsonify({"ok": False, "error": "Enter the full name (2-80 characters)."}), 400
    if not USERNAME_RE.match(username):
        return jsonify({"ok": False, "error": "Username must be 3-30 characters: letters, numbers, dot, dash, underscore."}), 400
    if not EMAIL_RE.match(email) or len(email) > 120:
        return jsonify({"ok": False, "error": "Enter a valid e-mail address."}), 400
    if role not in ROLES:
        return jsonify({"ok": False, "error": "Choose a role."}), 400
    temp = generate_temp_password()
    hours = config.TEMP_PASSWORD_HOURS
    try:
        with db() as conn:
            cur = conn.execute(
                "INSERT INTO users(username, full_name, email, role, password_hash, email_verified, must_change_password,"
                " temp_password_expires_at, created_by, created_at) VALUES(?,?,?,?,?,0,1,?,?,?)",
                (username, full_name, email, role, generate_password_hash(temp), int(time.time()) + hours * 3600,
                 actor["id"], now_str()))
            uid = cur.lastrowid
    except Exception as e:
        if "UNIQUE" in str(e):
            return jsonify({"ok": False, "error": "That username or e-mail is already used."}), 409
        raise
    target = accounts._get_user(user_id=uid)
    ok, err = mailer.send_temp_password(target, temp, base_url() + "/login", hours)
    activity.log("USER_CREATE", "User Management",
                 "Created %s account '%s' (%s). Temporary password %s." % (role, username, email, "e-mailed" if ok else "NOT sent: " + str(err)[:100]),
                 status="success" if ok else "warning", user=actor,
                 notify={"title": "Account created", "level": "info", "category": "account",
                         "message": "%s created the %s account '%s'." % (actor["username"], role, username),
                         "roles": ["admin"], "exclude": [actor["id"]], "link": "#users"})
    return jsonify({"ok": True, "email_sent": ok, "email_error": None if ok else "The account was created but the e-mail failed. Use 'New temporary password' to try again.",
                    "user": _public_user(target)}), 201


@bp.route("/api/admin/users/<int:uid>", methods=["PATCH"])
def users_update(uid):
    actor = current_user()
    target = accounts._get_user(user_id=uid)
    if not target:
        return jsonify({"ok": False, "error": "User not found."}), 404
    d = request.get_json(silent=True) or {}
    changes = []
    with db() as conn:
        if "role" in d and d["role"] != target["role"]:
            if d["role"] not in ROLES:
                return jsonify({"ok": False, "error": "Invalid role."}), 400
            if uid == actor["id"]:
                return jsonify({"ok": False, "error": "You cannot change your own role."}), 400
            if target["role"] == "admin" and target["is_active"] and _active_admin_count(conn, uid) == 0:
                return jsonify({"ok": False, "error": "At least one active administrator is required."}), 400
            conn.execute("UPDATE users SET role = ? WHERE id = ?", (d["role"], uid))
            changes.append("role %s -> %s" % (target["role"], d["role"]))
        if "is_active" in d and bool(d["is_active"]) != bool(target["is_active"]):
            if not d["is_active"]:
                if uid == actor["id"]:
                    return jsonify({"ok": False, "error": "You cannot disable your own account."}), 400
                if target["role"] == "admin" and _active_admin_count(conn, uid) == 0:
                    return jsonify({"ok": False, "error": "At least one active administrator is required."}), 400
            conn.execute("UPDATE users SET is_active = ? WHERE id = ?", (1 if d["is_active"] else 0, uid))
            changes.append("account enabled" if d["is_active"] else "account disabled")
    if not changes:
        return jsonify({"ok": True, "unchanged": True})
    if "is_active" in d and not d["is_active"]:
        notifications.hub.close_user(uid)
    action = "USER_DISABLE" if "account disabled" in changes else "USER_ENABLE" if "account enabled" in changes else "USER_UPDATE"
    activity.log(action, "User Management", "Updated '%s': %s." % (target["username"], ", ".join(changes)), user=actor,
                 notify={"title": "User account updated", "level": "info", "category": "account",
                         "message": "%s: %s (by %s)." % (target["username"], ", ".join(changes), actor["username"]),
                         "roles": ["admin"], "exclude": [actor["id"]], "link": "#users"})
    if "role" in d and d["role"] != target["role"] and target["is_active"]:
        notifications.create([uid], "Your role changed", "An administrator changed your role to %s." % d["role"],
                             level="info", category="account")
    return jsonify({"ok": True, "user": _public_user(accounts._get_user(user_id=uid))})


@bp.route("/api/admin/users/<int:uid>/temp-password", methods=["POST"])
def users_temp_password(uid):
    actor = current_user()
    target = accounts._get_user(user_id=uid)
    if not target:
        return jsonify({"ok": False, "error": "User not found."}), 404
    if uid == actor["id"]:
        return jsonify({"ok": False, "error": "Use 'Change password' for your own account."}), 400
    ok, err = _issue_temp_password(target, actor)
    activity.log("TEMP_PASSWORD_ISSUED", "User Management",
                 "Issued a new temporary password for '%s'; e-mail %s." % (target["username"], "sent" if ok else "FAILED: " + str(err)[:100]),
                 status="success" if ok else "warning", user=actor)
    return jsonify({"ok": True, "email_sent": ok})


@bp.route("/api/admin/users/<int:uid>", methods=["DELETE"])
def users_delete(uid):
    actor = current_user()
    target = accounts._get_user(user_id=uid)
    if not target:
        return jsonify({"ok": False, "error": "User not found."}), 404
    if uid == actor["id"]:
        return jsonify({"ok": False, "error": "You cannot delete your own account."}), 400
    with db() as conn:
        if target["role"] == "admin" and target["is_active"] and _active_admin_count(conn, uid) == 0:
            return jsonify({"ok": False, "error": "At least one active administrator is required."}), 400
        conn.execute("DELETE FROM users WHERE id = ?", (uid,))
    notifications.hub.close_user(uid)
    activity.log("USER_DELETE", "User Management", "Deleted account '%s' (%s)." % (target["username"], target["role"]),
                 user=actor, notify={"title": "Account deleted", "level": "warning", "category": "account",
                                     "message": "%s deleted the account '%s'." % (actor["username"], target["username"]),
                                     "roles": ["admin"], "exclude": [actor["id"]], "link": "#users"})
    return jsonify({"ok": True})


# ══ activity logs (admin only) ═══════════════════════════════════════════════
def _log_filters():
    return {k: request.args.get(k, "").strip() for k in ("q", "module", "action", "status", "role", "user", "date_from", "date_to")}


@bp.route("/api/admin/logs")
def logs_list():
    limit = _int_arg("limit", 50, 1, 200)
    offset = _int_arg("offset", 0, 0, 10 ** 7)
    rows, total = activity.query(_log_filters(), limit, offset)
    return jsonify({"items": rows, "total": total, "limit": limit, "offset": offset})


@bp.route("/api/admin/logs/options")
def logs_options():
    return jsonify(activity.filter_options())


@bp.route("/api/admin/logs/verify")
def logs_verify():
    result = activity.verify_chain()
    activity.log("LOG_VERIFY", "Activity Logs", "Checked audit-trail integrity: %s (%d entries)." % (
        "OK" if result["ok"] else "TAMPERING DETECTED at entry %s" % result["first_bad_id"], result["checked"]),
        status="success" if result["ok"] else "failed", user=current_user())
    return jsonify(result)


@bp.route("/api/admin/logs/export")
def logs_export():
    body = activity.export_csv(_log_filters())
    activity.log("LOG_EXPORT", "Activity Logs", "Exported the activity log to CSV.", user=current_user())
    return Response(body, mimetype="text/csv", headers={
        "Content-Disposition": "attachment; filename=swineguard_activity_log_%s.csv" % time.strftime("%Y%m%d_%H%M%S")})
