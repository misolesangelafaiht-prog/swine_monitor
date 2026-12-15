"""
Accounts: sign-in, self-registration with e-mail verification, forgot / reset password,
forced change of an admin-issued temporary password, sessions and CSRF protection.
"""
import hashlib
import re
import secrets
import string
import time
from collections import OrderedDict
from urllib.parse import urlparse

from flask import (Blueprint, flash, g, jsonify, redirect, render_template, request, session)
from werkzeug.security import check_password_hash, generate_password_hash

import activity
import config
import mailer
from db import db, now_str
from util import base_url, client_ip

bp = Blueprint("accounts", __name__)

USERNAME_RE = re.compile(r"^[A-Za-z0-9_.-]{3,30}$")
EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]+\.[^@\s]{2,}$")
COMMON_PASSWORDS = {"password", "password1", "12345678", "123456789", "1234567890", "qwerty123", "qwertyuiop",
                    "iloveyou1", "swineguard", "swineguard1", "raspberry", "admin123", "welcome1", "letmein123"}
_DUMMY_HASH = generate_password_hash("not-a-real-password")      # equalises timing for unknown users


# ══ validation / generators ════════════════════════════════════════════════════
def validate_password(pw, username="", email=""):
    """Return an error message, or None when the password is acceptable."""
    if len(pw) < 8:
        return "Password must be at least 8 characters."
    if len(pw) > 128:
        return "Password is too long (maximum 128 characters)."
    if not re.search(r"[A-Za-z]", pw) or not re.search(r"\d", pw):
        return "Password must contain at least one letter and one number."
    if pw.lower() in COMMON_PASSWORDS:
        return "That password is too easy to guess."
    if username and username.lower() in pw.lower():
        return "Password must not contain your username."
    local = email.split("@")[0].lower() if email else ""
    if len(local) >= 4 and local in pw.lower():
        return "Password must not contain your e-mail name."
    return None


def generate_temp_password():
    """12 characters, easy to read out loud (no 0/O, 1/l/I), guaranteed upper + lower + digit."""
    upper, lower, digits = "ABCDEFGHJKLMNPQRSTUVWXYZ", "abcdefghijkmnopqrstuvwxyz", "23456789"
    chars = [secrets.choice(upper), secrets.choice(lower), secrets.choice(digits)]
    chars += [secrets.choice(upper + lower + digits) for _ in range(9)]
    secrets.SystemRandom().shuffle(chars)
    return "".join(chars)


def safe_next(target):
    """Only allow redirects to a path on this site."""
    if not target:
        return "/"
    p = urlparse(target)
    if p.scheme or p.netloc or not target.startswith("/") or target.startswith("//"):
        return "/"
    return target


# ══ rate limiting (in memory) ══════════════════════════════════════════════════
_hits = {}
_fails = {}          # key -> (count, locked_until monotonic)


def allow(key, limit, window):
    """Sliding-window limiter. True = allowed (and counted)."""
    now = time.monotonic()
    recent = [t for t in _hits.get(key, []) if now - t < window]
    if len(recent) >= limit:
        _hits[key] = recent
        return False
    recent.append(now)
    _hits[key] = recent
    if len(_hits) > 5000:
        for k in [k for k, v in _hits.items() if not v or now - v[-1] > window]:
            _hits.pop(k, None)
    return True


def _locked_for(*keys):
    now = time.monotonic()
    return max((max(_fails.get(k, (0, 0.0))[1] - now, 0) for k in keys), default=0)


def _register_failure(*keys):
    now = time.monotonic()
    locked_now = False
    for k in keys:
        count, until = _fails.get(k, (0, 0.0))
        if until > now:
            continue
        count += 1
        if count >= config.MAX_FAILED_LOGINS:
            _fails[k] = (0, now + config.LOGIN_LOCK_SECONDS)
            locked_now = True
        else:
            _fails[k] = (count, 0.0)
    if len(_fails) > 5000:
        _fails.clear()
    return locked_now


# ══ sessions / CSRF ════════════════════════════════════════════════════════════
_revoked_sessions = OrderedDict()


def _pwv(row):
    return hashlib.sha256(row["password_hash"].encode("utf-8")).hexdigest()[:16]


def current_user():
    """The signed-in user as a dict, or None. Re-checked against the database on every request."""
    if "_user" in g:
        return g._user
    user = None
    uid, sid = session.get("uid"), session.get("sid")
    if uid and sid and sid not in _revoked_sessions:
        with db() as conn:
            row = conn.execute("SELECT * FROM users WHERE id = ? AND is_active = 1", (uid,)).fetchone()
        if row and session.get("pwv") == _pwv(row):
            user = dict(row)
    g._user = user
    return user


def start_session(row):
    keep_flashes = session.get("_flashes")
    session.clear()
    if keep_flashes:
        session["_flashes"] = keep_flashes
    session["uid"] = row["id"]
    session["pwv"] = _pwv(row)
    session["sid"] = secrets.token_hex(12)
    session["csrf"] = secrets.token_hex(16)
    session.permanent = True


def end_session():
    sid = session.get("sid")
    if sid:
        _revoked_sessions[sid] = True
        while len(_revoked_sessions) > 1000:
            _revoked_sessions.popitem(last=False)
    session.clear()


def csrf_token():
    if "csrf" not in session:
        session["csrf"] = secrets.token_hex(16)
    return session["csrf"]


def csrf_ok():
    sent = request.headers.get("X-CSRF-Token") or request.form.get("csrf_token") or ""
    expected = session.get("csrf") or ""
    return bool(expected) and secrets.compare_digest(sent, expected)


# ══ one-time tokens ════════════════════════════════════════════════════════════
def _hash_token(raw):
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def issue_token(user_id, purpose, ttl_seconds):
    """Create a new token (older unused ones of the same kind stop working). Returns the raw token."""
    raw = secrets.token_urlsafe(32)
    now = int(time.time())
    with db() as conn:
        conn.execute("UPDATE auth_tokens SET used_at = ? WHERE user_id = ? AND purpose = ? AND used_at IS NULL",
                     (now, user_id, purpose))
        conn.execute("INSERT INTO auth_tokens(user_id, purpose, token_hash, expires_at, created_at) VALUES(?,?,?,?,?)",
                     (user_id, purpose, _hash_token(raw), now + ttl_seconds, now))
    return raw


def inspect_token(raw, purpose):
    """-> (status, user_id) with status in valid | used | expired | invalid."""
    if not raw or len(raw) > 200:
        return "invalid", None
    with db() as conn:
        row = conn.execute("SELECT * FROM auth_tokens WHERE token_hash = ? AND purpose = ?",
                           (_hash_token(raw), purpose)).fetchone()
    if not row:
        return "invalid", None
    if row["used_at"] is not None:
        return "used", row["user_id"]
    if row["expires_at"] < time.time():
        return "expired", row["user_id"]
    return "valid", row["user_id"]


def consume_token(raw, purpose):
    """Use a token exactly once. Returns the user id, or None if it was invalid, used or expired."""
    now = int(time.time())
    with db() as conn:
        cur = conn.execute(
            "UPDATE auth_tokens SET used_at = ? WHERE token_hash = ? AND purpose = ? "
            "AND used_at IS NULL AND expires_at >= ?", (now, _hash_token(raw), purpose, now))
        if cur.rowcount != 1:
            return None
        return conn.execute("SELECT user_id FROM auth_tokens WHERE token_hash = ?", (_hash_token(raw),)).fetchone()["user_id"]


def _get_user(user_id=None, ident=None, email=None):
    with db() as conn:
        if user_id is not None:
            row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        elif email is not None:
            row = conn.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
        else:
            row = conn.execute("SELECT * FROM users WHERE username = ? OR email = ?", (ident, ident)).fetchone()
    return dict(row) if row else None


def send_verification_email(user):
    raw = issue_token(user["id"], "verify_email", config.VERIFY_TOKEN_HOURS * 3600)
    return mailer.send_verification(user, base_url() + "/verify-email?token=" + raw)


def set_new_password(user_id, new_password, verified=True):
    """Store a new password and clear every temporary-password flag. Other sessions stop working."""
    with db() as conn:
        conn.execute(
            "UPDATE users SET password_hash = ?, must_change_password = 0, temp_password_expires_at = NULL,"
            " password_changed_at = ?, email_verified = CASE WHEN ? THEN 1 ELSE email_verified END WHERE id = ?",
            (generate_password_hash(new_password), now_str(), 1 if verified else 0, user_id))
        conn.execute("UPDATE auth_tokens SET used_at = ? WHERE user_id = ? AND purpose = 'reset_password' AND used_at IS NULL",
                     (int(time.time()), user_id))


def _page(kind, title, text, links=None, status=200):
    return render_template("message.html", kind=kind, title=title, text=text, links=links or []), status


# ══ sign in / out ══════════════════════════════════════════════════════════════
@bp.route("/login", methods=["GET", "POST"])
def login():
    if current_user():
        return redirect("/")
    nxt = safe_next(request.values.get("next"))
    if request.method == "GET":
        return render_template("login.html", next=nxt, registration_open=bool(config.REGISTRATION_CODE))

    ident = (request.form.get("username") or "").strip()[:120]
    password = request.form.get("password") or ""
    ip = client_ip()
    ident_key = "u:" + ident.lower()

    def fail(message, status=401, user=None, why=None, username_hint=False):
        return render_template("login.html", next=nxt, error=message, ident=ident, resend=username_hint,
                               registration_open=bool(config.REGISTRATION_CODE)), status

    wait = _locked_for("ip:" + ip, ident_key)
    if wait > 0:
        activity.log("LOGIN_BLOCKED", "Authentication", "Sign-in refused: too many failed attempts for '%s'." % ident,
                     status="failed", user={"id": None, "username": ident[:60] or "unknown", "role": "anonymous"})
        return fail("Too many failed attempts. Try again in %d min." % (-(-int(wait) // 60) or 1), 429)

    user = _get_user(ident=ident) if ident else None
    matches = check_password_hash(user["password_hash"] if user else _DUMMY_HASH, password) and user is not None
    anon = {"id": None, "username": ident[:60] or "unknown", "role": "anonymous"}

    if not matches:
        time.sleep(0.4)                                   # slows down guessing
        locked_now = _register_failure("ip:" + ip, ident_key)
        activity.log("LOGIN_FAILED", "Authentication",
                     "Wrong password for '%s'." % user["username"] if user else "Sign-in attempt with unknown username '%s'." % ident[:60],
                     status="failed", user=user or anon)
        if locked_now and user:
            activity.log("LOGIN_LOCKED", "Authentication",
                         "Account '%s' locked for %d min after repeated failed sign-ins." % (user["username"], config.LOGIN_LOCK_SECONDS // 60),
                         status="warning", user=user,
                         notify={"title": "Repeated failed sign-ins", "level": "warning", "category": "security",
                                 "message": "Account '%s' was locked for %d minutes after too many wrong passwords (IP %s)."
                                            % (user["username"], config.LOGIN_LOCK_SECONDS // 60, ip),
                                 "roles": ["admin"], "link": "#logs"})
        return fail("Incorrect username or password.")

    # Password is right from here on, so specific messages no longer reveal anything to a stranger.
    if not user["is_active"]:
        activity.log("LOGIN_BLOCKED", "Authentication", "Disabled account tried to sign in.", status="failed", user=user)
        return fail("This account has been disabled. Please contact an administrator.", 403)
    if user["must_change_password"] and user["temp_password_expires_at"] and user["temp_password_expires_at"] < time.time():
        activity.log("LOGIN_BLOCKED", "Authentication", "Expired temporary password was used.", status="failed", user=user)
        return fail("Your temporary password has expired. Ask an administrator to issue a new one, "
                    "or use 'Forgot password'.", 403)
    if not user["email_verified"] and not user["must_change_password"]:
        activity.log("LOGIN_BLOCKED", "Authentication", "Sign-in before e-mail verification.", status="failed", user=user)
        return fail("Please verify your e-mail address first. Check your inbox for the verification link.", 403,
                    username_hint=True)

    _fails.pop("ip:" + ip, None)
    _fails.pop(ident_key, None)
    with db() as conn:
        conn.execute("UPDATE users SET last_login_at = ? WHERE id = ?", (now_str(), user["id"]))
    start_session(user)
    activity.log("LOGIN", "Authentication", "Signed in.", user=user)
    if user["must_change_password"]:
        return redirect("/change-password")
    return redirect(nxt)


@bp.route("/logout", methods=["POST"])
def logout():
    user = current_user()
    if user:
        activity.log("LOGOUT", "Authentication", "Signed out.", user=user)
    end_session()
    if request.method == "POST" and request.headers.get("X-CSRF-Token") is not None:
        return jsonify({"ok": True})
    return redirect("/login")


# ══ registration + e-mail verification ═════════════════════════════════════════
@bp.route("/register", methods=["GET", "POST"])
def register():
    if current_user():
        return redirect("/")
    if not config.REGISTRATION_CODE:
        return _page("info", "Registration is closed",
                     "Self-registration is not enabled. Ask your farm administrator to create an account for you.",
                     [("Back to sign in", "/login")], 403)
    if request.method == "GET":
        return render_template("register.html", form={})

    form = {k: (request.form.get(k) or "").strip() for k in ("full_name", "username", "email", "code")}
    pw, pw2 = request.form.get("password") or "", request.form.get("password2") or ""
    ip = client_ip()

    def again(msg, status=400):
        return render_template("register.html", form=form, error=msg), status

    if not allow("register:" + ip, 10, 3600):
        return again("Too many registration attempts. Please try again later.", 429)
    if not secrets.compare_digest(form["code"].encode(), config.REGISTRATION_CODE.encode()):
        activity.log("REGISTER_FAILED", "Accounts", "Registration with a wrong farm code for '%s'." % form["username"][:40],
                     status="failed", user={"id": None, "username": form["username"][:60] or "unknown", "role": "anonymous"})
        return again("The farm registration code is not correct.")
    if not (2 <= len(form["full_name"]) <= 80):
        return again("Enter your full name (2-80 characters).")
    if not USERNAME_RE.match(form["username"]):
        return again("Username must be 3-30 characters: letters, numbers, dot, dash or underscore.")
    if not EMAIL_RE.match(form["email"]) or len(form["email"]) > 120:
        return again("Enter a valid e-mail address.")
    if pw != pw2:
        return again("The two passwords do not match.")
    problem = validate_password(pw, form["username"], form["email"])
    if problem:
        return again(problem)

    try:
        with db() as conn:
            cur = conn.execute(
                "INSERT INTO users(username, full_name, email, role, password_hash, email_verified, created_at, password_changed_at)"
                " VALUES(?,?,?,?,?,0,?,?)",
                (form["username"], form["full_name"], form["email"], "farmer", generate_password_hash(pw), now_str(), now_str()))
            uid = cur.lastrowid
    except Exception as e:
        if "UNIQUE" in str(e):
            return again("That username or e-mail address is already registered.", 409)
        raise
    user = _get_user(user_id=uid)
    ok, err = send_verification_email(user)
    activity.log("REGISTER", "Accounts",
                 "New farmer account registered (%s)%s." % (user["username"], "" if ok else "; verification e-mail FAILED: " + str(err)[:120]),
                 status="success" if ok else "warning", user=user,
                 notify={"title": "New user registered", "level": "info", "category": "account",
                         "message": "%s (%s) registered and still has to verify their e-mail address." % (user["full_name"], user["username"]),
                         "roles": ["admin"], "link": "#users"})
    return render_template("check_email.html", email=user["email"], sent=ok, hours=config.VERIFY_TOKEN_HOURS)


@bp.route("/verify-email")
def verify_email():
    raw = request.args.get("token", "")
    status, uid = inspect_token(raw, "verify_email")
    if status == "valid" and consume_token(raw, "verify_email") == uid:
        user = _get_user(user_id=uid)
        with db() as conn:
            conn.execute("UPDATE users SET email_verified = 1 WHERE id = ?", (uid,))
        activity.log("VERIFY_EMAIL", "Accounts", "E-mail address verified.", user=user,
                     notify={"title": "E-mail verified", "level": "success", "category": "account",
                             "message": "Welcome to %s! Your account is fully active." % config.APP_NAME,
                             "users": [uid]})
        return _page("success", "E-mail verified", "Your e-mail address is confirmed. You can sign in now.",
                     [("Sign in", "/login")])
    if status == "used":
        user = _get_user(user_id=uid)
        if user and user["email_verified"]:
            return _page("info", "Already verified", "This link was already used and your e-mail is verified.",
                         [("Sign in", "/login")])
    activity.log("VERIFY_EMAIL", "Accounts", "Verification link rejected (%s)." % status, status="failed",
                 user={"id": uid, "username": "unknown", "role": "anonymous"})
    reason = {"expired": "This verification link has expired.", "used": "This verification link has already been used."}.get(
        status, "This verification link is not valid.")
    return _page("error", "Link not valid", reason + " You can request a new one.",
                 [("Send a new verification e-mail", "/resend-verification"), ("Sign in", "/login")], 400)


@bp.route("/resend-verification", methods=["GET", "POST"])
def resend_verification():
    if request.method == "GET":
        return render_template("resend.html")
    email = (request.form.get("email") or "").strip().lower()[:120]
    ip = client_ip()
    if EMAIL_RE.match(email) and allow("resend:" + ip, 10, 3600) and allow("resend-mail:" + email, 3, 3600):
        user = _get_user(email=email)
        if user and user["is_active"] and not user["email_verified"] and not user["must_change_password"]:
            ok, err = send_verification_email(user)
            activity.log("RESEND_VERIFICATION", "Accounts", "Verification e-mail requested again.",
                         status="success" if ok else "warning", user=user)
    return _page("info", "Check your inbox",
                 "If an unverified account exists for that address, a new verification e-mail is on its way.",
                 [("Back to sign in", "/login")])


# ══ forgot / reset password ════════════════════════════════════════════════════
@bp.route("/forgot-password", methods=["GET", "POST"])
def forgot_password():
    if request.method == "GET":
        return render_template("forgot.html")
    email = (request.form.get("email") or "").strip().lower()[:120]
    ip = client_ip()
    if EMAIL_RE.match(email) and allow("forgot:" + ip, 10, 3600) and allow("forgot-mail:" + email, 3, 3600):
        user = _get_user(email=email)
        if user and user["is_active"]:
            raw = issue_token(user["id"], "reset_password", config.RESET_TOKEN_MINUTES * 60)
            ok, err = mailer.send_reset(user, base_url() + "/reset-password?token=" + raw)
            activity.log("FORGOT_PASSWORD", "Authentication", "Password reset requested; e-mail %s." % ("sent" if ok else "FAILED"),
                         status="success" if ok else "warning", user=user)
        else:
            activity.log("FORGOT_PASSWORD", "Authentication", "Password reset requested for an address with no active account.",
                         status="info", user={"id": None, "username": "unknown", "role": "anonymous"})
    # Same answer whether or not the address exists, so nobody can probe which e-mails have accounts.
    return _page("info", "Check your e-mail",
                 "If an account exists for that address, we sent a link to reset the password. "
                 "The link works once and expires in %d minutes." % config.RESET_TOKEN_MINUTES,
                 [("Back to sign in", "/login")])


@bp.route("/reset-password", methods=["GET", "POST"])
def reset_password():
    raw = request.values.get("token", "")
    status, uid = inspect_token(raw, "reset_password")
    if status != "valid":
        reason = {"expired": "This reset link has expired.", "used": "This reset link has already been used."}.get(
            status, "This reset link is not valid.")
        return _page("error", "Reset link not valid", reason + " Request a new one to continue.",
                     [("Request a new reset link", "/forgot-password"), ("Sign in", "/login")], 400)
    user = _get_user(user_id=uid)
    if not user or not user["is_active"]:
        return _page("error", "Reset link not valid", "This account is not available.", [("Sign in", "/login")], 400)
    if request.method == "GET":
        return render_template("reset.html", token=raw, username=user["username"])

    pw, pw2 = request.form.get("password") or "", request.form.get("password2") or ""
    problem = ("The two passwords do not match." if pw != pw2
               else validate_password(pw, user["username"], user["email"]))
    if problem:
        return render_template("reset.html", token=raw, username=user["username"], error=problem), 400
    if consume_token(raw, "reset_password") != uid:             # someone used it a moment ago
        return _page("error", "Reset link not valid", "This reset link has already been used.",
                     [("Request a new reset link", "/forgot-password")], 400)
    set_new_password(uid, pw, verified=True)
    activity.log("PASSWORD_RESET", "Authentication", "Password reset through the e-mailed link.", user=user,
                 notify={"title": "Password reset", "level": "warning", "category": "security",
                         "message": "Your password was reset. If this was not you, contact an administrator.",
                         "users": [uid]})
    mailer.send_password_changed(user, "reset")
    flash("Your password was changed. Sign in with the new password.", "success")
    return redirect("/login")


# ══ change password (also the forced change after a temporary password) ═══════
@bp.route("/change-password", methods=["GET", "POST"])
def change_password():
    user = current_user()
    if not user:
        return redirect("/login?next=/change-password")
    forced = bool(user["must_change_password"])
    if request.method == "GET":
        return render_template("change_password.html", forced=forced, user=user)

    cur_pw = request.form.get("current_password") or ""
    pw, pw2 = request.form.get("password") or "", request.form.get("password2") or ""

    def again(msg, status=400):
        return render_template("change_password.html", forced=forced, user=user, error=msg), status

    if not check_password_hash(user["password_hash"], cur_pw):
        activity.log("PASSWORD_CHANGE", "Authentication", "Password change refused: current password was wrong.",
                     status="failed", user=user)
        return again("The current password is not correct.")
    if pw != pw2:
        return again("The two new passwords do not match.")
    if check_password_hash(user["password_hash"], pw):
        return again("Choose a password different from the current one.")
    problem = validate_password(pw, user["username"], user["email"])
    if problem:
        return again(problem)

    set_new_password(user["id"], pw, verified=True)
    fresh = _get_user(user_id=user["id"])
    session["pwv"] = _pwv(fresh)                    # keep this browser signed in; all others are signed out
    g._user = fresh
    activity.log("PASSWORD_CHANGE", "Authentication",
                 "Replaced the temporary password (required first-login change)." if forced else "Changed own password.",
                 user=fresh,
                 notify={"title": "Password changed", "level": "success", "category": "security",
                         "message": "Your password was changed. Other devices were signed out.", "users": [user["id"]]})
    mailer.send_password_changed(fresh, "changed")
    flash("Password updated.", "success")
    return redirect("/")
