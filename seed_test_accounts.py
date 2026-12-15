#!/usr/bin/env python3
"""
Create the designated TEST accounts for the evaluator (one per role) plus a little sample data.
These are demo accounts only - never use real people's credentials here.

    python3 seed_test_accounts.py

Change the passwords with TEST_ADMIN_PASSWORD / TEST_FARMER_PASSWORD in .env if you like.
Safe to run again: existing accounts are left alone.
"""
import config
import db
import notifications
from werkzeug.security import generate_password_hash
from db import now_str
import activity

ACCOUNTS = [
    ("admin.test", "Test Administrator", "admin.test@example.com", "admin",
     config.env("TEST_ADMIN_PASSWORD", "AdminTest2026")),
    ("farmer.test", "Test Farmer", "farmer.test@example.com", "farmer",
     config.env("TEST_FARMER_PASSWORD", "FarmerTest2026")),
]


def main():
    db.init_db()
    created = []
    with db.db() as conn:
        for username, name, email, role, password in ACCOUNTS:
            if conn.execute("SELECT 1 FROM users WHERE username = ?", (username,)).fetchone():
                print("exists  : " + username)
                continue
            conn.execute(
                "INSERT INTO users(username, full_name, email, role, password_hash, email_verified, created_at, password_changed_at)"
                " VALUES(?,?,?,?,?,1,?,?)", (username, name, email, role, generate_password_hash(password), now_str(), now_str()))
            created.append((username, role))
            print("created : %s (%s)" % (username, role))
    for username, role in created:
        activity.log("USER_CREATE", "User Management", "Test account '%s' (%s) created by seed script." % (username, role),
                     user=None, ip="console")
    ids = notifications.recipients(roles=["admin", "farmer"])
    if created and ids:
        notifications.create(ids, "Welcome to SwineGuard Monitor",
                             "This is a sample notification. New alerts appear here by themselves, without reloading the page.",
                             level="info", category="system", link="#overview")
    print("\nTest accounts (role / username / password):")
    for username, name, email, role, password in ACCOUNTS:
        print("  %-14s %-12s %s" % (role, username, password))


if __name__ == "__main__":
    main()
