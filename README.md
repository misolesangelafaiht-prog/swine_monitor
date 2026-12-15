# SwineGuard Monitor

IoT early-warning system for swine illness. A Raspberry Pi reads a thermal camera (MLX90640), an ammonia
sensor, PIR motion sensors and a webcam, learns each pen's normal surface temperature, and warns the farmer
through a live web dashboard, in-app notifications, Telegram and e-mail.

> **Project type:** Web-based system (Flask dashboard served by the Raspberry Pi, published through a tunnel)
> **Hosted system URL:** _add your public URL here_
> **Development team:** _add group number, member names and roles here_

## Features

**Monitoring (project-specific)**
- Live thermal heat map over the webcam stream, with a camera-alignment tool (admin)
- Fever detection relative to the pen's own learned baseline, plus ML fever-risk score
- Ammonia (NH3) level with safe-limit warnings
- Activity tracking from thermal movement and PIR sensors (active / sleeping / lethargic)
- Pig status, history log (saved CSV per day), analytics (correlations), CSV report export
- Telegram alerts and ThingSpeak upload (optional)

**Required system features**
| Feature | Where |
|---|---|
| Real-time notifications (Server-Sent Events, no refresh, live unread badge, read/unread) | `notifications.py`, `api.py` (`/api/notifications/stream`), bell + Notifications page in `index.html` |
| Time-based notifications via background scheduler (daily summary, sensor-offline watchdog, clean-up) | `notifications.py` -> `start_scheduler()` |
| Sensor alerts and account events create notifications; log entries link to notifications | `cloud.py` -> `notifications.on_conditions`, `activity.log(..., notify=...)` |
| Registration with e-mail verification (expiring single-use link) | `accounts.py` `/register`, `/verify-email` |
| Admin-created accounts, auto-generated temporary password e-mailed, forced change at first login, access locked until changed | `api.py` `/api/admin/users`, `accounts.py` `/change-password`, `app.py` access control |
| Forgot / reset password (expiring, single-use link, generic responses) | `accounts.py` `/forgot-password`, `/reset-password` |
| Branded HTML e-mail templates (logo, colours, button, responsive) | `mailer.py` |
| Activity logs and audit trail (append-only, hash-chained, admin-only, search / filter / export / integrity check) | `activity.py`, `schema.sql`, Activity Logs page |

**Roles:** `admin` (everything, user management, activity logs, camera alignment) and `farmer` (monitoring, notifications, own password).

## Technologies
Python 3, Flask, SQLite, Server-Sent Events, smtplib (SMTP), NumPy, scikit-learn, OpenCV, picamera2,
Adafruit MLX90640 / ADS1x15 drivers, vanilla HTML/CSS/JavaScript. Optional: Cloudflare Tunnel, Telegram Bot API, ThingSpeak.

## System requirements
- Raspberry Pi (Python 3.9 or newer) with MLX90640 thermal camera, ADS1115 + ammonia sensor, PIR sensors, USB/CSI webcam
- Internet access for e-mail (SMTP). A modern browser (Chrome, Edge, Firefox, Safari) for the dashboard.
- The web part (accounts, notifications, logs) also runs on a normal PC for testing; hardware modules are only needed on the Pi.

## Installation
```bash
git clone <this repository>
cd swine_monitor
python3 -m venv venv && source venv/bin/activate
pip install -r requirements.txt          # on a PC, remove the Raspberry Pi hardware lines first
cp .env.example .env                     # then edit .env (see below)
```

### Database setup
SQLite, no server to install. `swineguard.db` and all tables (`schema.sql`) are created automatically on first start.
Create the first administrator:
```bash
python3 create_admin.py
```
Forgot the admin password? `python3 create_admin.py --reset USERNAME` (run on the server).
For evaluators, create the two test accounts with `python3 seed_test_accounts.py`.

### Environment variables (`.env`)
See `.env.example`; every variable is commented. The important ones: `APP_BASE_URL`, `SMTP_*` and `MAIL_FROM`
(verification and reset e-mails), `REGISTRATION_CODE` (self-registration), optional `TELEGRAM_BOT_TOKEN`, `THINGSPEAK_API_KEY`.
Without `SMTP_HOST` e-mails are only saved as `.eml` files in `outbox/` (development mode).
**Never commit `.env`.** Secrets are not stored in the code.

## Running locally
```bash
python3 main.py        # sensors + dashboard on http://<pi-address>:5000
```
Open the address, sign in. To reach it from the internet, run a Cloudflare Tunnel to `http://localhost:5000`
and set `APP_BASE_URL` to the tunnel address.

## Test accounts
| Role | Username | Password |
|---|---|---|
| Administrator | `admin.test` | see `TEST_ADMIN_PASSWORD` in `.env.example` |
| Farmer | `farmer.test` | see `TEST_FARMER_PASSWORD` in `.env.example` |

## Security notes
- Passwords are salted hashes; tokens are stored hashed; CSRF protection on every state-changing request; sign-in lockout after repeated failures.
- Activity log rows cannot be updated or deleted (database triggers) and are hash-chained; **Verify integrity** detects edits. Someone with full file access to the server could still replace the whole database, so back it up.
