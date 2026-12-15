"""
In-app notifications.

* Stored per recipient in the `notifications` table (own read / unread state).
* Pushed to every open browser tab of that user at once with Server-Sent Events (SSE),
  so they appear without refreshing the page and the bell badge updates by itself.
* Created by: sensor alerts (on_conditions), the account system, and the scheduled tasks below.
"""
import json
import queue
import threading
import time
from datetime import datetime, timedelta

import config
from db import db, now_str, get_state, set_state

LEVELS = ("info", "success", "warning", "critical")


# ══ live delivery (SSE) ═══════════════════════════════════════════════════════
class _Hub:
    def __init__(self):
        self._lock = threading.Lock()
        self._subs = {}                       # user_id -> set of queues (one per open tab)

    def subscribe(self, user_id):
        q = queue.Queue(maxsize=100)
        with self._lock:
            self._subs.setdefault(user_id, set()).add(q)
        return q

    def unsubscribe(self, user_id, q):
        with self._lock:
            s = self._subs.get(user_id)
            if s:
                s.discard(q)
                if not s:
                    self._subs.pop(user_id, None)

    def publish(self, user_id, event, data):
        with self._lock:
            targets = list(self._subs.get(user_id, ()))
        for q in targets:
            try:
                q.put_nowait((event, data))
            except queue.Full:
                pass                           # a stuck tab must not block the monitoring loop

    def close_user(self, user_id):
        """Ask every open stream of this user to end (used when the account is disabled or deleted)."""
        with self._lock:
            targets = list(self._subs.get(user_id, ()))
        for q in targets:
            try:
                q.put_nowait(None)
            except queue.Full:
                pass


hub = _Hub()


def _sse(event, data, event_id=None):
    head = ("id: %s\n" % event_id) if event_id else ""
    return head + "event: " + event + "\ndata: " + json.dumps(data) + "\n\n"


def stream(user_id):
    """Generator for the /api/notifications/stream response."""
    q = hub.subscribe(user_id)
    try:
        yield "retry: 3000\n\n"
        yield _sse("count", {"unread": unread_count(user_id)})
        while True:
            try:
                item = q.get(timeout=15)
            except queue.Empty:
                yield ": keep-alive\n\n"       # also lets the server notice a closed tab
                continue
            if item is None:
                return
            event, data = item
            yield _sse(event, data, data.get("id") if event == "notification" else None)
    finally:
        hub.unsubscribe(user_id, q)


# ══ storage ═══════════════════════════════════════════════════════════════════
def recipients(roles=None, users=None, exclude=None):
    """Active user ids matching the given roles and/or explicit ids, minus `exclude`."""
    ids = set(users or [])
    if roles:
        marks = ",".join("?" * len(roles))
        with db() as conn:
            ids |= {r["id"] for r in conn.execute(
                "SELECT id FROM users WHERE is_active = 1 AND role IN (" + marks + ")", list(roles))}
    ids -= set(exclude or [])
    return sorted(ids)


def _row_to_dict(r):
    return {"id": r["id"], "category": r["category"], "level": r["level"], "title": r["title"],
            "message": r["message"], "link": r["link"], "created_at": r["created_at"],
            "read": r["read_at"] is not None}


def create(user_ids, title, message="", level="info", category="system", link=None, activity_id=None):
    """Store a notification for each user and push it live. Returns the new notification ids."""
    if level not in LEVELS:
        level = "info"
    created = now_str()
    new_ids = []
    with db() as conn:
        for uid in user_ids:
            cur = conn.execute(
                "INSERT INTO notifications(user_id, category, level, title, message, link, activity_id, created_at)"
                " VALUES(?,?,?,?,?,?,?,?)", (uid, category, level, title[:200], message[:1000], link, activity_id, created))
            new_ids.append((uid, cur.lastrowid))
    for uid, nid in new_ids:
        payload = {"id": nid, "category": category, "level": level, "title": title, "message": message,
                   "link": link, "created_at": created, "read": False, "unread": unread_count(uid)}
        hub.publish(uid, "notification", payload)
    return [n for _, n in new_ids]


def unread_count(user_id):
    with db() as conn:
        return conn.execute("SELECT COUNT(*) FROM notifications WHERE user_id = ? AND read_at IS NULL",
                            (user_id,)).fetchone()[0]


def list_for(user_id, only_unread=False, limit=30, offset=0):
    where = "user_id = ?" + (" AND read_at IS NULL" if only_unread else "")
    with db() as conn:
        total = conn.execute("SELECT COUNT(*) FROM notifications WHERE " + where, (user_id,)).fetchone()[0]
        rows = conn.execute("SELECT * FROM notifications WHERE " + where + " ORDER BY id DESC LIMIT ? OFFSET ?",
                            (user_id, limit, offset)).fetchall()
    return [_row_to_dict(r) for r in rows], total


def set_read(user_id, notif_id, read=True):
    """Mark one notification read or unread. Returns False if it is not this user's."""
    with db() as conn:
        cur = conn.execute("UPDATE notifications SET read_at = ? WHERE id = ? AND user_id = ?",
                           (now_str() if read else None, notif_id, user_id))
        ok = cur.rowcount > 0
    if ok:
        hub.publish(user_id, "count", {"unread": unread_count(user_id), "id": notif_id, "read": bool(read)})
    return ok


def mark_all_read(user_id):
    with db() as conn:
        conn.execute("UPDATE notifications SET read_at = ? WHERE user_id = ? AND read_at IS NULL",
                     (now_str(), user_id))
    hub.publish(user_id, "count", {"unread": 0, "all": True})


# ══ sensor alerts -> notifications (called from cloud.py once per reading) ═════
ALERT_COOLDOWN = 60          # s  between two alert notifications
ALERT_REMINDER = 600         # s  repeat reminder while a condition lasts
ALERT_CLEAR_AFTER = 30       # s  everything must stay normal this long before "back to normal"
_alert = {"names": (), "last": 0.0, "clear_since": None}
_alert_lock = threading.Lock()

_ALERT_TEXT = {
    "fever":    ("Possible fever", lambda r: "Surface temperature %.1f°C, fever risk %s%%." % (r["max_temp"], r["fever_risk"])),
    "ammonia":  ("High ammonia",   lambda r: "Ammonia is %s ppm (safe limit 25 ppm)." % r["nh3_ppm"]),
    "activity": ("Low activity",   lambda r: "Activity score %.2f - the pig is moving much less than normal." % r["activity_score"]),
}


def on_conditions(fever, ammonia, activity, reading):
    """
    fever / ammonia / activity: True while that condition is active.
    reading: dict with max_temp, fever_risk, nh3_ppm, activity_score, hot_zone.
    Sends at most one alert per ALERT_COOLDOWN, a reminder every ALERT_REMINDER, and a
    'back to normal' note once readings stay normal for ALERT_CLEAR_AFTER seconds.
    """
    import activity as activity_log
    now = time.time()
    names = tuple(n for n, on in (("fever", fever), ("ammonia", ammonia), ("activity", activity)) if on)
    event = None
    with _alert_lock:
        st = _alert
        if names:
            st["clear_since"] = None
            if names != st["names"]:
                if now - st["last"] >= ALERT_COOLDOWN:
                    event = ("alert", names)
            elif now - st["last"] >= ALERT_REMINDER:
                event = ("reminder", names)
            if event:
                st["names"], st["last"] = names, now
        elif st["names"]:
            if st["clear_since"] is None:
                st["clear_since"] = now
            elif now - st["clear_since"] >= ALERT_CLEAR_AFTER:
                event = ("clear", ())
                st["names"], st["last"], st["clear_since"] = (), now, None
    if not event:
        return
    kind, active = event
    if kind == "clear":
        activity_log.log("ALERT_CLEARED", "Monitoring", "All readings are back to normal.", status="info",
                         notify={"title": "Back to normal", "message": "Temperature, ammonia and activity are normal again.",
                                 "level": "success", "category": "alert", "roles": ["admin", "farmer"], "link": "#overview"})
        return
    parts = [_ALERT_TEXT[n][0] for n in active]
    detail = " ".join(_ALERT_TEXT[n][1](reading) for n in active)
    if reading.get("hot_zone") and "fever" in active:
        detail += " Hot zone: %s." % reading["hot_zone"]
    critical = "fever" in active or ("ammonia" in active and reading["nh3_ppm"] >= 35)
    title = ("Reminder: " if kind == "reminder" else "Alert: ") + " + ".join(parts)
    activity_log.log("ALERT_TRIGGERED", "Monitoring", title + " - " + detail, status="warning",
                     notify={"title": title, "message": detail, "level": "critical" if critical else "warning",
                             "category": "alert", "roles": ["admin", "farmer"], "link": "#overview"})


# ══ scheduled background tasks ════════════════════════════════════════════════
_last_sensor_update = time.time()
_sensor_offline = False


def touch_sensor():
    """Called every time the monitoring loop pushes a new reading to the dashboard."""
    global _last_sensor_update
    _last_sensor_update = time.time()


def _check_sensor_watchdog():
    global _sensor_offline
    import activity as activity_log
    silent = time.time() - _last_sensor_update
    if silent > config.SENSOR_OFFLINE_SECONDS and not _sensor_offline:
        _sensor_offline = True
        activity_log.log("SENSOR_OFFLINE", "Monitoring",
                         "No new sensor readings for %d seconds." % silent, status="warning",
                         notify={"title": "Sensors offline", "level": "warning", "category": "device",
                                 "message": "No new readings for over %d seconds. Check the Raspberry Pi, power and sensor cables." % config.SENSOR_OFFLINE_SECONDS,
                                 "roles": ["admin", "farmer"], "link": "#overview"})
    elif silent <= config.SENSOR_OFFLINE_SECONDS and _sensor_offline:
        _sensor_offline = False
        activity_log.log("SENSOR_ONLINE", "Monitoring", "Sensor readings resumed.", status="info",
                         notify={"title": "Sensors back online", "message": "Readings are arriving again.",
                                 "level": "success", "category": "device", "roles": ["admin", "farmer"], "link": "#overview"})


def build_daily_summary(day):
    readings = peak = fever = no_pig = 0
    peak = None
    try:
        with open(config.HISTORY_CSV, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                if not line.startswith(day):
                    continue
                p = line.rstrip("\n").split(",", 5)
                if len(p) < 5:
                    continue
                readings += 1
                if p[4] in ("FEVER", "ELEVATED"):
                    fever += 1
                elif p[4] == "NO_PIG":
                    no_pig += 1
                try:
                    t = float(p[1])
                    if p[4] != "NO_PIG" and t <= 45 and (peak is None or t > peak):
                        peak = t
                except ValueError:
                    pass
    except OSError:
        pass
    with db() as conn:
        alerts = conn.execute("SELECT COUNT(*) FROM activity_logs WHERE action = 'ALERT_TRIGGERED' AND created_at >= ?",
                              (day + " 00:00:00",)).fetchone()[0]
    text = "%d readings recorded" % readings
    text += ", peak surface temperature %.1f°C" % peak if peak is not None else ""
    text += ", %d fever/elevated readings, %d alert notifications." % (fever, alerts)
    return text


def run_daily_summary(force=False):
    import activity as activity_log
    today = datetime.now().strftime("%Y-%m-%d")
    if not force:
        if datetime.now().hour != config.DAILY_SUMMARY_HOUR or get_state("last_daily_summary") == today:
            return False
    set_state("last_daily_summary", today)
    text = build_daily_summary(today)
    activity_log.log("DAILY_SUMMARY", "Monitoring", "Daily summary: " + text, status="info",
                     notify={"title": "Daily summary", "message": text, "level": "info", "category": "report",
                             "roles": ["admin", "farmer"], "link": "#history"})
    return True


def _cleanup():
    """Remove old read notifications and finished / expired tokens (the audit log is never purged)."""
    now = int(time.time())
    old_read = (datetime.now() - timedelta(days=30)).strftime("%Y-%m-%d %H:%M:%S")
    old_any = (datetime.now() - timedelta(days=90)).strftime("%Y-%m-%d %H:%M:%S")
    with db() as conn:
        conn.execute("DELETE FROM notifications WHERE (read_at IS NOT NULL AND created_at < ?) OR created_at < ?",
                     (old_read, old_any))
        conn.execute("DELETE FROM auth_tokens WHERE expires_at < ? OR (used_at IS NOT NULL AND used_at < ?)",
                     (now - 7 * 86400, now - 7 * 86400))


_scheduler_started = False


def start_scheduler():
    """Background thread: sensor watchdog (every 30 s), daily summary, hourly clean-up."""
    global _scheduler_started
    if _scheduler_started:
        return
    _scheduler_started = True

    def loop():
        last_cleanup = 0.0
        while True:
            try:
                _check_sensor_watchdog()
                run_daily_summary()
                if time.time() - last_cleanup > 3600:
                    _cleanup()
                    last_cleanup = time.time()
            except Exception as e:
                print("[scheduler] error: " + str(e))
            time.sleep(30)

    threading.Thread(target=loop, daemon=True, name="swineguard-scheduler").start()
    print("[scheduler] started (sensor watchdog, daily summary at %02d:00, clean-up)" % config.DAILY_SUMMARY_HOUR)
