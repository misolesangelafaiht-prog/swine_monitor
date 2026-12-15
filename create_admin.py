#!/usr/bin/env python3
"""
Create the first administrator (replaces the old set_password.py).

    python3 create_admin.py                # asks for the details
    python3 create_admin.py --reset NAME   # give an existing user a new password (use if you are locked out)

The administrator is created with a verified e-mail and no forced password change, because you are
choosing the password yourself on the server. Other accounts are then created from the dashboard
(Users page), which e-mails each person a temporary password.
"""
import argparse
import getpass
import sys

from werkzeug.security import generate_password_hash

import accounts
import activity
import db
from db import now_str


def ask_password(username, email):
    while True:
        pw = getpass.getpass("Password: ")
        problem = accounts.validate_password(pw, username, email)
        if problem:
            print("  " + problem)
            continue
        if pw != getpass.getpass("Repeat password: "):
            print("  The two passwords do not match.")
            continue
        return pw


def create():
    print("Create the first SwineGuard administrator\n")
    full_name = input("Full name: ").strip()
    username = input("Username: ").strip()
    email = input("E-mail: ").strip()
    if len(full_name) < 2 or not accounts.USERNAME_RE.match(username) or not accounts.EMAIL_RE.match(email):
        sys.exit("Invalid name, username (3-30 letters/numbers/._-) or e-mail.")
    pw = ask_password(username, email)
    try:
        with db.db() as conn:
            conn.execute(
                "INSERT INTO users(username, full_name, email, role, password_hash, email_verified, created_at, password_changed_at)"
                " VALUES(?,?,?,'admin',?,1,?,?)", (username, full_name, email, generate_password_hash(pw), now_str(), now_str()))
    except Exception as e:
        sys.exit("Could not create the user: " + str(e))
    activity.log("USER_CREATE", "User Management", "First administrator '%s' created from the server console." % username,
                 user=None, ip="console")
    print("\nAdministrator '%s' created. Start the system and sign in." % username)


def reset(username):
    with db.db() as conn:
        row = conn.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()
    if not row:
        sys.exit("No such user.")
    pw = ask_password(row["username"], row["email"])
    with db.db() as conn:
        conn.execute("UPDATE users SET password_hash = ?, must_change_password = 0, temp_password_expires_at = NULL,"
                     " email_verified = 1, is_active = 1, password_changed_at = ? WHERE id = ?",
                     (generate_password_hash(pw), now_str(), row["id"]))
    activity.log("PASSWORD_RESET", "Authentication", "Password of '%s' reset from the server console." % username,
                 status="warning", user=None, ip="console")
    print("Password updated. Every session of that user was signed out.")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--reset", metavar="USERNAME")
    args = ap.parse_args()
    db.init_db()
    reset(args.reset) if args.reset else create()
