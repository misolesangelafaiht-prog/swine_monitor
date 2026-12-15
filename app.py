from flask import Flask, jsonify, request, Response, redirect
from flask.sessions import SecureCookieSessionInterface
from datetime import timedelta
from urllib.parse import quote
import json
import math
import time
from collections import OrderedDict

import config
import db as db_module
import accounts
import api as api_module
import notifications
import activity
from util import is_local_direct_request, is_https_request
from camera import get_camera_frame, generate_mjpeg
import numpy as np
import os

app = Flask(__name__)

# ══ Accounts, roles and access control ════════════════════════════════════════
#  * Every page and /api/* route needs a signed-in account (see accounts.py).
#  * Roles: "admin" (everything, plus user management, activity logs, camera alignment) and
#    "farmer" (monitoring dashboard, notifications, own password).
#  * An account with a temporary password can do nothing except choose its own password.
#  * /api/update (used by main.py on this Pi) accepts ONLY direct local requests.
app.config.update(
    SESSION_COOKIE_NAME="swineguard_session",
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    PERMANENT_SESSION_LIFETIME=timedelta(days=config.SESSION_DAYS),
    SECRET_KEY=config.get_secret_key(),
    MAX_CONTENT_LENGTH=1024 * 1024,
)


class _SessionInterface(SecureCookieSessionInterface):
    """Mark the cookie Secure whenever the visitor is on https (e.g. through the tunnel)."""
    def get_cookie_secure(self, app):
        return is_https_request()


app.session_interface = _SessionInterface()
db_module.init_db()
app.register_blueprint(accounts.bp)
app.register_blueprint(api_module.bp)
app.jinja_env.globals["csrf_token"] = accounts.csrf_token

PUBLIC_PATHS = {"/login", "/register", "/verify-email", "/resend-verification", "/forgot-password", "/reset-password"}
ADMIN_PREFIXES = ("/api/admin/", "/calibrate", "/api/calibration")
last_sensor_push = {"t": 0.0}


def _wants_json():
    return request.path.startswith("/api/") or request.path == "/video_feed"


@app.before_request
def _access_control():
    path = request.path
    if path == "/api/update":                       # main.py on this Pi (never through the tunnel)
        if is_local_direct_request():
            return None
        return jsonify({"ok": False, "error": "forbidden"}), 403
    if request.method in ("POST", "PUT", "PATCH", "DELETE") and not accounts.csrf_ok():
        if _wants_json():
            return jsonify({"ok": False, "error": "invalid or missing CSRF token - reload the page"}), 400
        return Response("Your form expired. Go back, reload the page and try again.", status=400)
    if path.startswith("/static/") or path in PUBLIC_PATHS or path == "/logout":
        return None
    user = accounts.current_user()
    if not user:
        if _wants_json():
            return jsonify({"error": "login required"}), 401
        return redirect("/login?next=" + quote(request.full_path.rstrip("?"), safe="/"))
    if user["must_change_password"] and path != "/change-password":
        if _wants_json():
            return jsonify({"error": "password change required"}), 403
        return redirect("/change-password")
    if path.startswith(ADMIN_PREFIXES) and user["role"] != "admin":
        if _wants_json():
            return jsonify({"error": "administrator access required"}), 403
        return Response("Administrator access required.", status=403)
    return None


@app.after_request
def _security_headers(resp):
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("Referrer-Policy", "same-origin")
    if request.path != "/video_feed" and not request.path.startswith("/static/"):
        resp.headers.setdefault("Cache-Control", "no-store")
    return resp
# ══ end of accounts and access control ═══════════════════════════════════════


latest = {
    "max_temp": 0.0,
    "min_temp": 0.0,
    "avg_temp": 0.0,
    "status": "Starting...",
    "fever_risk": 0.0,
    "trend": "Collecting data...",
    "hot_zone": "--",
    "timestamp": "--",
    "frame": [],
    "history": []
}
def compute_correlations(history):
    if len(history) < 5:
        return {"available": False, "reason": "Not enough data yet (need at least 5 readings)"}

    try:
        temps = np.array([h.get("max_temp", 0) for h in history], dtype=float)
        nh3   = np.array([h.get("nh3_ppm", 0) for h in history], dtype=float)
        act   = np.array([h.get("activity_score", 0) for h in history], dtype=float)

        def safe_corr(a, b):
            if np.std(a) == 0 or np.std(b) == 0:
                return 0.0
            val = np.corrcoef(a, b)[0, 1]
            return round(float(val), 3) if not np.isnan(val) else 0.0

        temp_activity_corr = safe_corr(temps, act)
        temp_nh3_corr      = safe_corr(temps, nh3)
        nh3_activity_corr  = safe_corr(nh3, act)

        def interpret(corr, label_a, label_b):
            strength = abs(corr)
            direction = "negative" if corr < 0 else "positive"
            if strength >= 0.6:
                level = "Strong"
            elif strength >= 0.3:
                level = "Moderate"
            else:
                level = "Weak"
            return level + " " + direction + " correlation between " + label_a + " and " + label_b

        return {
            "available": True,
            "sample_size": len(history),
            "temp_activity": {
                "value": temp_activity_corr,
                "insight": interpret(temp_activity_corr, "temperature", "activity")
            },
            "temp_ammonia": {
                "value": temp_nh3_corr,
                "insight": interpret(temp_nh3_corr, "temperature", "ammonia")
            },
            "ammonia_activity": {
                "value": nh3_activity_corr,
                "insight": interpret(nh3_activity_corr, "ammonia", "activity")
            }
        }
    except Exception as e:
        return {"available": False, "reason": "Error computing correlations: " + str(e)}

@app.route("/")
def index():
    with open(os.path.join(config.BASE_DIR, "index.html"), encoding="utf-8") as f:
        html = f.read()
    user = accounts.current_user()
    boot = {"id": user["id"], "username": user["username"], "name": user["full_name"],
            "role": user["role"], "csrf": accounts.csrf_token()}
    boot_js = json.dumps(boot).replace("</", "<\\/")
    return Response(html.replace("null/*__SG_BOOT__*/", boot_js), mimetype="text/html")

@app.route("/api/data")
def api_data():
    return jsonify(latest)

@app.route("/api/camera")
def api_camera():
    """Legacy single-snapshot endpoint (base64 JSON) — kept for compatibility."""
    frame = get_camera_frame()
    if frame:
        return jsonify({"image": frame, "available": True})
    return jsonify({"image": None, "available": False})

@app.route("/video_feed")
def video_feed():
    """Live MJPEG stream — use this in <img src="/video_feed"> for a real live feed."""
    return Response(
        generate_mjpeg(),
        mimetype='multipart/x-mixed-replace; boundary=frame'
    )

CALIBRATE_HTML = """<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Align heat map</title>
<style>
body{font-family:system-ui,sans-serif;margin:0;padding:16px;background:#111;color:#eee}
h1{font-size:18px;margin:0 0 4px} p{margin:4px 0 12px;color:#aaa;font-size:14px}
.video{width:100%;max-width:640px;aspect-ratio:4/3;background:#000;border-radius:8px;overflow:hidden}
.video img{width:100%;height:100%;object-fit:fill;display:block}
.row{max-width:640px;margin:12px 0}
.row label{display:flex;justify-content:space-between;font-size:14px}
.ctl{display:flex;gap:8px;align-items:center}
.ctl input{flex:1;min-height:32px}
button{background:#2b2b2b;color:#eee;border:1px solid #555;border-radius:6px;padding:8px 12px;font-size:15px;min-width:40px}
button.main{background:#1f7a3a;border-color:#1f7a3a}
.btns{max-width:640px;display:flex;flex-wrap:wrap;gap:8px;margin-top:14px}
#msg{margin-top:10px;font-size:14px;color:#8fd19e;min-height:20px}
a{color:#8ab4ff}
</style></head><body>
<h1>Align heat map with the webcam</h1>
<p>Line up the red/orange heat on the pig's body with the pig in the picture. Zoom makes the heat map bigger or smaller; Shift moves it. Press Save when it fits.</p>
<div class="video"><img id="live" alt="live"></div>
<div id="rows"></div>
<div class="btns">
<button class="main" id="save">Save</button>
<button id="undo">Undo changes</button>
<button id="fov">Start from field-of-view estimate</button>
<button id="reset">Reset to default</button>
</div>
<div id="msg"></div>
<p><a href="/">Back to dashboard</a></p>
<script>
var FIELDS=[["scale_x","Zoom left-right",0.3,4,0.01],["scale_y","Zoom up-down",0.3,4,0.01],
            ["offset_x","Shift left-right",-0.5,0.5,0.005],["offset_y","Shift up-down",-0.5,0.5,0.005]];
var cur={},saved={},def={},fovv={},timer=null;
function msg(t){document.getElementById("msg").textContent=t}
function build(){
  var h="";
  FIELDS.forEach(function(f){
    h+='<div class="row"><label><span>'+f[1]+'</span><span id="v_'+f[0]+'"></span></label><div class="ctl">'+
       '<button data-k="'+f[0]+'" data-d="-1">-</button>'+
       '<input type="range" id="s_'+f[0]+'" min="'+f[2]+'" max="'+f[3]+'" step="'+f[4]+'">'+
       '<button data-k="'+f[0]+'" data-d="1">+</button></div></div>';
  });
  document.getElementById("rows").innerHTML=h;
  FIELDS.forEach(function(f){
    document.getElementById("s_"+f[0]).addEventListener("input",function(e){cur[f[0]]=parseFloat(e.target.value);show();push(false)});
  });
  document.querySelectorAll("button[data-k]").forEach(function(b){
    b.addEventListener("click",function(){
      var f=FIELDS.filter(function(x){return x[0]===b.dataset.k})[0];
      var v=cur[f[0]]+parseInt(b.dataset.d)*f[4];
      cur[f[0]]=Math.round(Math.max(f[2],Math.min(f[3],v))*1000)/1000;show();push(false)});
  });
}
function show(){FIELDS.forEach(function(f){
  document.getElementById("s_"+f[0]).value=cur[f[0]];
  document.getElementById("v_"+f[0]).textContent=Number(cur[f[0]]).toFixed(3)})}
var lastSend=0,pending=false;
function push(save){
  if(save){send(true);return}
  var wait=150-(Date.now()-lastSend);
  if(wait<=0){send(false)}
  else if(!pending){pending=true;setTimeout(function(){pending=false;send(false)},wait)}}
function poll(){
  fetch("/api/camera?t="+Date.now(),{cache:"no-store"}).then(function(r){return r.json()}).then(function(j){
    if(j.image)document.getElementById("live").src="data:image/jpeg;base64,"+j.image;
    setTimeout(poll,200)}).catch(function(){setTimeout(poll,1000)})}
poll();
function send(save){
  lastSend=Date.now();
  var body=Object.assign({},cur);body.save=!!save;
  fetch("/api/calibration",{method:"POST",headers:{"Content-Type":"application/json","X-CSRF-Token":"__CSRF__"},body:JSON.stringify(body)})
   .then(function(r){return r.json()}).then(function(j){
     if(j.ok){if(save){saved=Object.assign({},j.calib);msg("Saved. It stays after restart.")}}
     else msg("Error: "+(j.error||"?"))}).catch(function(){msg("Could not reach the Pi")})}
function setAll(v){cur=Object.assign({},v);show();send(false)}
document.getElementById("save").onclick=function(){push(true)};
document.getElementById("undo").onclick=function(){setAll(saved);msg("Back to the last saved alignment.")};
document.getElementById("reset").onclick=function(){setAll(def);msg("Default (no zoom, no shift). Press Save to keep it.")};
document.getElementById("fov").onclick=function(){setAll(fovv);msg("Estimate loaded. Now fine-tune with Shift, then Save.")};
build();
fetch("/api/calibration").then(function(r){return r.json()}).then(function(j){
  cur=Object.assign({},j.calib);saved=Object.assign({},j.calib);def=j.default;fovv=j.fov;show()});
</script></body></html>"""


@app.route("/calibrate")
def calibrate_page():
    return Response(CALIBRATE_HTML.replace("__CSRF__", accounts.csrf_token()), mimetype="text/html")


@app.route("/api/calibration", methods=["GET", "POST"])
def api_calibration():
    import camera
    if request.method == "GET":
        return jsonify({"calib": dict(camera.CALIB), "default": camera.default_calibration(),
                        "fov": camera.fov_estimate()})
    data = request.get_json(silent=True) or {}
    try:
        values = {k: float(data.get(k, camera.CALIB[k])) for k in ("offset_x", "offset_y", "scale_x", "scale_y")}
        if not all(math.isfinite(v) for v in values.values()):
            raise ValueError("not finite")
    except (KeyError, TypeError, ValueError):
        return jsonify({"ok": False, "error": "values must be numbers"}), 400
    try:
        calib = camera.set_calibration(values, save=bool(data.get("save")))
    except OSError as e:
        return jsonify({"ok": False, "error": "could not save: " + str(e)}), 500
    if data.get("save"):
        activity.log("CALIBRATION_SAVE", "Calibration", "Saved the heat-map alignment %s." % calib,
                     user=accounts.current_user())
    return jsonify({"ok": True, "calib": calib})


@app.route("/api/update", methods=["POST"])
def api_update():
    global latest
    data = request.get_json(force=True)
    if data:
        latest.update(data)
        notifications.touch_sensor()
    return jsonify({"ok": True})

# ── Saved history: reads the CSV that cloud.py already writes (read-only) ─────
import re
import time
import threading
from collections import OrderedDict

HISTORY_CSV = config.HISTORY_CSV
_hist_lock = threading.Lock()
_hist_cache = {"built": 0.0, "size": -1, "index": None}
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
PEAK_MAX_PLAUSIBLE = 45.0   # readings above this are not pig temperatures (heat-source tests / sensor glitches)


def _to_float(s, default=0.0):
    try:
        return float(s)
    except (TypeError, ValueError):
        return default


def _build_history_index():
    """One pass over the CSV: per-day counts, byte range, peak temp and last alert."""
    index = OrderedDict()
    with open(HISTORY_CSV, "rb") as f:
        f.readline()  # header
        while True:
            start = f.tell()
            raw = f.readline()
            if not raw:
                break
            parts = raw.decode("utf-8", "ignore").strip().split(",", 5)
            if len(parts) < 5 or not _DATE_RE.match(parts[0][:10]):
                continue
            day = parts[0][:10]
            d = index.get(day)
            if d is None:
                d = {"date": day, "start": start, "end": start, "count": 0,
                     "fever": 0, "elevated": 0, "no_pig": 0, "peak": None, "outliers": 0, "last_alert": None}
                index[day] = d
            d["end"] = f.tell()
            d["count"] += 1
            status = parts[4]
            if status == "FEVER":
                d["fever"] += 1
            elif status == "ELEVATED":
                d["elevated"] += 1
            elif status == "NO_PIG":
                d["no_pig"] += 1
            t = _to_float(parts[1], None)
            if t is not None and t > PEAK_MAX_PLAUSIBLE:
                d["outliers"] += 1
            elif t is not None and status != "NO_PIG" and (d["peak"] is None or t > d["peak"]):
                d["peak"] = t
            if status in ("FEVER", "ELEVATED"):
                d["last_alert"] = {"timestamp": parts[0], "max_temp": _to_float(parts[1]), "status": status}
    return index


def _get_history_index():
    """Cached for 30 s while the file grows; rebuilt at once if the file shrinks/is replaced."""
    size = os.path.getsize(HISTORY_CSV)
    with _hist_lock:
        c = _hist_cache
        fresh = c["index"] is not None and (
            size == c["size"] or (size > c["size"] and time.time() - c["built"] < 30))
        if not fresh:
            c["index"] = _build_history_index()
            c["size"] = size
            c["built"] = time.time()
        return c["index"]


def _read_day_lines(day, to_eof):
    with open(HISTORY_CSV, "rb") as f:
        f.seek(day["start"])
        data = f.read() if to_eof else f.read(day["end"] - day["start"])
    return [ln for ln in data.decode("utf-8", "ignore").splitlines()
            if ln.startswith(day["date"]) and ln.count(",") >= 4]   # skip a half-written last line


@app.route("/api/history")
def api_history():
    """
    GET /api/history                       -> newest saved day, first page
    GET /api/history?date=YYYY-MM-DD       -> that day (newest reading first)
         &limit=100&offset=0               -> paging (limit max 1000)
         &format=csv                       -> download the whole day as a CSV file
    """
    if not os.path.exists(HISTORY_CSV):
        return jsonify({"available": False, "reason": "No saved records yet", "days": [], "rows": []})
    try:
        index = _get_history_index()
        keys = list(index.keys())
        date = request.args.get("date", "")
        if not _DATE_RE.match(date):
            date = keys[-1] if keys else ""
        days = [{k: v for k, v in d.items() if k not in ("start", "end")} for d in reversed(list(index.values()))]

        try:
            limit = min(max(int(request.args.get("limit", 100)), 1), 1000)
            offset = max(int(request.args.get("offset", 0)), 0)
        except ValueError:
            limit, offset = 100, 0

        lines = _read_day_lines(index[date], date == keys[-1]) if date in index else []

        if request.args.get("format") == "csv":
            body = "timestamp,max_temp,avg_temp,fever_risk,status,trend\n" + "\n".join(lines) + "\n"
            return Response(body, mimetype="text/csv", headers={
                "Content-Disposition": "attachment; filename=swineguard_" + (date or "history") + ".csv"})

        lines.reverse()  # newest first
        rows = []
        for ln in lines[offset:offset + limit]:
            p = ln.split(",", 5)
            rows.append({"timestamp": p[0], "max_temp": _to_float(p[1]), "avg_temp": _to_float(p[2]),
                         "fever_risk": _to_float(p[3]), "status": p[4] if len(p) > 4 else "",
                         "trend": p[5] if len(p) > 5 else ""})
        return jsonify({"available": True, "days": days, "date": date, "total": len(lines),
                        "offset": offset, "limit": limit, "rows": rows})
    except Exception as e:
        return jsonify({"available": False, "reason": "Could not read history: " + str(e), "days": [], "rows": []})


if __name__ == "__main__":
    import socket
    try:
        ip = socket.gethostbyname(socket.gethostname())
    except Exception:
        ip = "your-pi-ip"
    print("Dashboard at http://" + ip + ":5000")
    notifications.start_scheduler()
    app.run(host="0.0.0.0", port=5000, debug=False, threaded=True)

@app.route("/api/analytics")
def api_analytics():
    hist = latest.get("history", [])
    result = compute_correlations(hist)
    return jsonify(result)
