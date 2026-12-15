"""
Central settings for SwineGuard Monitor.

Everything secret or machine-specific comes from environment variables, which can be put in a
`.env` file next to this script (copy `.env.example` to `.env`). The real `.env` is never committed.
"""
import os
import secrets

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def _load_env_file(path):
    """Tiny .env reader (KEY=VALUE per line). Real environment variables win over the file."""
    try:
        with open(path, "r", encoding="utf-8") as f:
            for raw in f:
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, value = line.partition("=")
                key, value = key.strip(), value.strip()
                if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                    value = value[1:-1]
                os.environ.setdefault(key, value)
    except OSError:
        pass


_load_env_file(os.path.join(BASE_DIR, ".env"))


def env(name, default=""):
    return os.environ.get(name, default)


def env_int(name, default):
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def env_bool(name, default=False):
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


APP_NAME = "SwineGuard Monitor"

# ── Where files live ────────────────────────────────────────────────────────────
DATA_DIR = env("DATA_DIR", BASE_DIR)
DB_PATH = env("DATABASE_PATH", os.path.join(DATA_DIR, "swineguard.db"))
HISTORY_CSV = os.path.join(DATA_DIR, "pig_data.csv")
SUBSCRIBERS_FILE = os.path.join(DATA_DIR, "subscribers.json")
OUTBOX_DIR = env("MAIL_OUTBOX_DIR", os.path.join(DATA_DIR, "outbox"))
INSTANCE_DIR = os.path.join(DATA_DIR, "instance")

# ── Web app ─────────────────────────────────────────────────────────────────────
# Public address of the dashboard (used in e-mailed links), e.g. https://swineguard.example.com
APP_BASE_URL = env("APP_BASE_URL").rstrip("/")
SESSION_DAYS = env_int("SESSION_DAYS", 7)
MAX_FAILED_LOGINS = env_int("MAX_FAILED_LOGINS", 5)
LOGIN_LOCK_SECONDS = env_int("LOGIN_LOCK_SECONDS", 300)


def get_secret_key():
    """SECRET_KEY from the environment, otherwise one generated once and kept in instance/secret_key."""
    key = env("SECRET_KEY")
    if key:
        return key
    path = os.path.join(INSTANCE_DIR, "secret_key")
    try:
        with open(path, "r", encoding="utf-8") as f:
            key = f.read().strip()
            if key:
                return key
    except OSError:
        pass
    key = secrets.token_hex(32)
    try:
        os.makedirs(INSTANCE_DIR, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(key)
    except OSError as e:
        print("[config] Could not save secret key (sessions reset on restart): " + str(e))
    return key


# ── Accounts ────────────────────────────────────────────────────────────────────
REGISTRATION_CODE = env("REGISTRATION_CODE")          # farm invite code needed to self-register
VERIFY_TOKEN_HOURS = env_int("VERIFY_TOKEN_HOURS", 24)
RESET_TOKEN_MINUTES = env_int("RESET_TOKEN_MINUTES", 30)
TEMP_PASSWORD_HOURS = env_int("TEMP_PASSWORD_HOURS", 72)

# ── E-mail (SMTP) ───────────────────────────────────────────────────────────────
SMTP_HOST = env("SMTP_HOST")
SMTP_PORT = env_int("SMTP_PORT", 587)
SMTP_USERNAME = env("SMTP_USERNAME")
SMTP_PASSWORD = env("SMTP_PASSWORD")
SMTP_SECURITY = env("SMTP_SECURITY", "starttls").lower()    # starttls | ssl | none
MAIL_FROM = env("MAIL_FROM", APP_NAME + " <no-reply@localhost>")

# ── Scheduled background tasks ──────────────────────────────────────────────────
DAILY_SUMMARY_HOUR = env_int("DAILY_SUMMARY_HOUR", 18)       # 0-23, server local time
SENSOR_OFFLINE_SECONDS = env_int("SENSOR_OFFLINE_SECONDS", 120)

# ── Third-party alert channels (optional) ───────────────────────────────────────
TELEGRAM_BOT_TOKEN = env("TELEGRAM_BOT_TOKEN")
THINGSPEAK_API_KEY = env("THINGSPEAK_API_KEY")
