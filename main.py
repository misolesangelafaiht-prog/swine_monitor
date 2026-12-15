import time
import random
import threading
import json
import urllib.request
import numpy as np
from datetime import datetime

from sensor import setup_sensor, read_frame, get_temp_stats, get_status_rules
from pir import setup_pir_sensors, read_pir_states, get_pir_activity_score, cleanup_pir, is_simulated, get_pir_raw_share
from ammonia import setup_ammonia_sensor, get_ammonia_ppm
from sensor import detect_pig_presence, detect_activity_state
from sensor import FrameSmoother, ActivityTracker, ACT_PIR_WINDOW
import ml_predict
from ml_predict import load_model, get_trend
from baseline import SurfaceBaseline
from cloud import send_all
from camera import start_camera, update_thermal
from app import app
import notifications
import activity

history = []
MAX_HISTORY = 100
STALE_FRAME_SECONDS = 5.0
# A fever / elevated status is only reported when it persists: at least FEVER_NEEDED of the last
# FEVER_WINDOW readings (about 12-18 s). One or two hot readings (a hand, a glitch) are ignored.
FEVER_WINDOW = 6
FEVER_NEEDED = 4
recent_fever = []
# Learns the pen's normal surface temperature (kept in baseline_state.json across restarts) and
# reports sustained RISES, instead of trusting an absolute fever number from a skin-temperature camera.
surface = SurfaceBaseline()
latest_data = {}
thermal_lock = threading.Lock()
latest_thermal_stats = None
latest_thermal_frame = None
latest_thermal_time = 0.0
mlx_sensor = None
smoother = FrameSmoother()          # steadies the temperatures (see sensor.py)
activity_tracker = ActivityTracker()  # real movement score from thermal + PIR


def thermal_reader_loop():
    """Reads the MLX90640 continuously at its native rate, decoupled from
    the slower ML/alert/cloud pipeline below — keeps the thermal feed live
    instead of being throttled by network calls."""
    global latest_thermal_stats, latest_thermal_frame, latest_thermal_time
    while True:
        try:
            raw = read_frame(mlx_sensor)
            # Average the noisy 4 Hz frames so the temperatures (dashboard numbers AND the labels
            # on the video boxes) stop jumping around. Everything downstream uses this frame.
            frame = smoother.update(raw)
            stats = get_temp_stats(frame)
            with thermal_lock:
                latest_thermal_frame = frame
                latest_thermal_stats = stats
                latest_thermal_time = time.time()
            update_thermal(stats["frame"], stats)
        except Exception as e:
            print("[main] Thermal reader error: " + str(e))
        time.sleep(0.25)  # ~4Hz, matches MLX90640 REFRESH_4_HZ


def push_to_dashboard(data):
    try:
        payload = json.dumps(data).encode("utf-8")
        req = urllib.request.Request(
            "http://127.0.0.1:5000/api/update",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST"
        )
        urllib.request.urlopen(req, timeout=5)
    except Exception:
        pass


def predict_ammonia(nh3_ppm, avg_temp):
    """Simple rule-based ammonia status."""
    if nh3_ppm > 35:
        return "DANGER"
    elif nh3_ppm > 20:
        return "WARNING"
    return "NORMAL"


def predict_activity(activity_score):
    """Derive activity label from warm-pixel ratio (0.0 – 1.0)."""
    if activity_score >= 0.6:
        return "HIGH"
    elif activity_score >= 0.25:
        return "MODERATE"
    return "LOW"


def monitoring_loop():
    global history, latest_data, mlx_sensor
    print("[main] Setting up sensor...")
    mlx_sensor = setup_sensor()
    setup_pir_sensors()
    if is_simulated():
        print("[main] WARNING: PIR sensors are not readable - motion will always show 'no motion'")
    setup_ammonia_sensor()

    thermal_thread = threading.Thread(target=thermal_reader_loop, daemon=True)
    thermal_thread.start()
    print("[main] Thermal reader thread started")
    print("[main] Loading ML model...")
    load_model()
    print("[main] Monitoring started!")
    print("[main] Press Ctrl+C to stop")

    while True:
        try:
            timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            with thermal_lock:
                frame = latest_thermal_frame
                stats = latest_thermal_stats
                frame_age = time.time() - latest_thermal_time
            if frame is None or stats is None:
                time.sleep(0.3)
                continue
            # If the sensor keeps failing, the last good frame would be logged again and again
            # (your log has the same 43.96 / 29.57 reading repeated for 30 s and raised fever
            # alerts from it). Do not log or alert on a frame older than a few seconds.
            if frame_age > STALE_FRAME_SECONDS:
                print("[main] Thermal frame is %.0f s old - sensor not updating, skipping" % frame_age)
                time.sleep(2)
                continue
            max_temp = stats["max_temp"]
            avg_temp = stats["avg_temp"]
            min_temp = stats["min_temp"]
            hot_zone = stats["hot_zone"]

            # Detect if pig is present in thermal frame
            pig_status, pig_confidence = detect_pig_presence(frame)

            # Ammonia first, so the activity state can use it (it used to be passed as 0)
            nh3_ppm = get_ammonia_ppm()

            # Activity score = real MOVEMENT (thermal change on the pig + PIR motion over the last
            # ~10 s). The old score (warm pixels + instantaneous PIR) could never reach "active".
            pir_states = read_pir_states()
            activity_score = activity_tracker.update(
                frame, pir_states, pig_present=(pig_status != "NO_PIG_DETECTED"),
                pir_share=get_pir_raw_share(ACT_PIR_WINDOW)
            )

            # Determine activity state: active / sleeping / deep sleep / lethargic
            activity_state = detect_activity_state(activity_score, max_temp, nh3_ppm)

            # Only classify health if pig is detected
            rel = None
            if pig_status == "NO_PIG_DETECTED":
                status = "NO_PIG"
                fever_risk = 0.0
                print("[main] No pig detected in thermal frame")
            else:
                # Health = how far the pig is above ITS OWN normal (and above the other pigs), not an
                # absolute temperature. Needs about an hour of calm readings to learn the normal.
                rel = surface.update(frame, activity_state)
                fever_risk = rel["risk"]
                if rel["state"] in ("FEVER", "ELEVATED"):
                    status = rel["state"]
                elif activity_state in ("SLEEPING", "DEEP_SLEEP"):
                    status = "HEALTHY"
                else:
                    status = "NORMAL"

            fever_now = status in ("FEVER", "ELEVATED")
            recent_fever.append(fever_now)
            del recent_fever[:-FEVER_WINDOW]
            if fever_now and sum(recent_fever) < FEVER_NEEDED:
                status = "NORMAL"          # not sustained yet - do not alert

            ml_predict.temp_history.append(max_temp)       # feeds the "rising / stable" trend text
            trend = get_trend()

            nh3_status = predict_ammonia(nh3_ppm, avg_temp)
            activity = predict_activity(activity_score)

            print(
                "[" + timestamp + "] " +
                "Max:" + str(max_temp) + "C " +
                "Avg:" + str(avg_temp) + "C " +
                "Risk:" + str(fever_risk) + "% " +
                "Act:" + str(activity_score) + "(thermal " + str(activity_tracker.last["thermal"]) +
                " pir " + str(activity_tracker.last["pir"]) + ") " +
                "Status:" + status
            )

            entry = {
                "max_temp"      : max_temp,
                "min_temp"      : min_temp,
                "avg_temp"      : avg_temp,
                "status"        : status,
                "fever_risk"    : fever_risk,
                "trend"         : trend,
                "hot_zone"      : hot_zone,
                "timestamp"     : timestamp,
                "frame"         : stats["frame"],
                "pig_status"    : pig_status,
                "pig_confidence": pig_confidence,
                "activity_state": activity_state,
                "nh3_ppm"       : nh3_ppm,
                "nh3_status"    : nh3_status,
                "activity_score": activity_score,
                "activity_thermal": activity_tracker.last["thermal"],
                "activity_pir"  : activity_tracker.last["pir"],
                "activity"      : activity,
                "pir_states": pir_states,
                "surface_delta" : rel["delta"] if rel else None,     # C above this pen's own normal
                "baseline_state": rel["state"] if rel else "",       # LEARNING / NORMAL / ELEVATED / FEVER
                "baseline_note" : rel["reason"] if rel else "",
            }

            history.append({
                "max_temp"      : max_temp,
                "avg_temp"      : avg_temp,
                "fever_risk"    : fever_risk,
                "status"        : status,
                "hot_zone"      : hot_zone,
                "timestamp"     : timestamp,
                "nh3_ppm"       : nh3_ppm,
                "activity_score": activity_score
            })
            if len(history) > MAX_HISTORY:
                history = history[-MAX_HISTORY:]

            entry["history"] = history
            latest_data = entry

            
            push_to_dashboard(entry)
            send_all(
                max_temp=max_temp,
                avg_temp=avg_temp,
                fever_risk=fever_risk,
                status=status,
                trend=trend,
                hot_zone=hot_zone,
                nh3_ppm=nh3_ppm,
                activity_score=activity_score,
                pig_status=pig_status,
                activity_state=activity_state
            )
            time.sleep(1)

        except KeyboardInterrupt:
            print("[main] Stopped.")
            cleanup_pir()
            break
        except Exception as e:
            print("[main] Error: " + str(e))
            time.sleep(3)


def start_flask():
    import socket
    try:
        ip = socket.gethostbyname(socket.gethostname())
    except Exception:
        ip = "your-pi-ip"
    print("[dashboard] Open on laptop: http://" + ip + ":5000")
    notifications.start_scheduler()
    activity.log("SYSTEM_START", "System", "SwineGuard monitoring system started.", status="info")
    app.run(
        host="0.0.0.0",
        port=5000,
        debug=False,
        use_reloader=False,
        threaded=True
    )


if __name__ == "__main__":
    print("=" * 50)
    print("  IoT Swine Flu Early Detection System")
    print("=" * 50)
    camera_thread = threading.Thread(target=start_camera, daemon=True)
    camera_thread.start()
    print("[camera] Starting webcam...")
    time.sleep(2)
    flask_thread = threading.Thread(target=start_flask, daemon=True)
    flask_thread.start()
    time.sleep(2)
    monitoring_loop()
