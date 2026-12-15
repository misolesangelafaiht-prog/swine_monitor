import numpy as np
import random
import time

try:
    import board
    import busio
    import adafruit_mlx90640
    SIMULATION_MODE = False
    print("[sensor] Real MLX90640 detected!")
except ImportError:
    SIMULATION_MODE = True
    print("[sensor] Simulation mode active")

def setup_sensor():
    if SIMULATION_MODE:
        return None
    import threading
    result = {"mlx": None, "error": None}

    def _init():
        try:
            i2c = busio.I2C(board.SCL, board.SDA, frequency=100000)
            mlx = adafruit_mlx90640.MLX90640(i2c)
            mlx.refresh_rate = adafruit_mlx90640.RefreshRate.REFRESH_4_HZ
            result["mlx"] = mlx
        except Exception as e:
            result["error"] = e

    t = threading.Thread(target=_init, daemon=True)
    t.start()
    t.join(timeout=10)  # give it 10s max

    if t.is_alive():
        print("[sensor] MLX90640 init timed out (hung) — falling back to simulation")
        return None
    if result["error"]:
        print("[sensor] Error: " + str(result["error"]))
        return None

    print("[sensor] MLX90640 ready!")
    return result["mlx"]

# Set True if the thermal image is mirrored left-right compared to the
# webcam (very common depending on how the sensor is physically mounted).
FLIP_HORIZONTAL = True
FLIP_VERTICAL = False


# ── Distance calibration ─────────────────────────────────────────────────
# From far away each thermal pixel mixes pig and background, so a pig whose body is really
# 39 C reads only ~35 C. We stretch the part of the picture that is warmer than the room:
#     corrected = room + (reading - room) * GAIN
# Pixels at room temperature stay where they are; only warm things are scaled up.
#   PIG_READ_TEMP : what the camera shows on a healthy resting pig (its hottest body pixel)
#   PIG_TRUE_TEMP : what that pig really is (normal 38.7-39.8 C, middle = 39.2)
#   ROOM_REF      : room/background temperature while you measured PIG_READ_TEMP
# Set them with environment variables (no code edit), e.g.
#   PIG_READ_TEMP=35.4 PIG_TRUE_TEMP=39.2 ROOM_REF=27.5 python3 main.py
# Defaults are measured from the 13 Nov 2026 test (788 real readings, 15:42-16:38): median hottest
# pig pixel 35.3 C, room 27.5 C (27.1 in the old log, plus ~0.4 C because one dead -273 C pixel
# dragged that logged average down), healthy pig 39.2 C -> GAIN 1.50.
# Set PIG_TRUE_TEMP equal to PIG_READ_TEMP to turn the correction off.
import os
import json
from collections import deque
# OFF by default. The camera measures SKIN temperature (33-36 C on a healthy pig, far below the
# 38.5-39.5 C core), so stretching it to look like a core temperature is not honest. The dashboard
# now shows the real surface temperature, and baseline.py watches for CHANGES instead.
# Set USE_TEMP_CALIBRATION=1 to bring the old stretching back.
USE_TEMP_CALIBRATION = os.environ.get("USE_TEMP_CALIBRATION", "0") == "1"
PIG_READ_TEMP = float(os.environ.get("PIG_READ_TEMP", "35.3"))
PIG_TRUE_TEMP = float(os.environ.get("PIG_TRUE_TEMP", "39.2"))
ROOM_REF = float(os.environ.get("ROOM_REF", "27.5"))
GAIN = 1.0
if USE_TEMP_CALIBRATION and PIG_READ_TEMP - ROOM_REF > 1.0:
    GAIN = min(3.0, max(1.0, (PIG_TRUE_TEMP - ROOM_REF) / (PIG_READ_TEMP - ROOM_REF)))


# temp_calibration.json (same folder, written by calibrate_temp.py) overrides GAIN and is re-read
# while the program runs, so the temperature can be re-tuned without restarting main.py.
TEMP_CAL_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "temp_calibration.json")
_temp_cal_mtime = None


def _reload_temp_calibration():
    global GAIN, _temp_cal_mtime
    if not USE_TEMP_CALIBRATION:
        return
    try:
        m = os.path.getmtime(TEMP_CAL_FILE)
    except OSError:
        m = None
        if _temp_cal_mtime is None:
            return
    if m == _temp_cal_mtime:
        return
    _temp_cal_mtime = m
    if m is None:                                    # file deleted -> back to the built-in default
        GAIN = _default_gain()
        print("[sensor] temp_calibration.json removed - gain back to %.3f" % GAIN)
        return
    try:
        import json
        with open(TEMP_CAL_FILE) as f:
            GAIN = min(3.0, max(1.0, float(json.load(f)["gain"])))
        print("[sensor] Temperature gain loaded from temp_calibration.json: %.3f" % GAIN)
    except Exception as e:
        print("[sensor] temp_calibration.json ignored: " + str(e))


def _default_gain():
    if USE_TEMP_CALIBRATION and PIG_READ_TEMP - ROOM_REF > 1.0:
        return min(3.0, max(1.0, (PIG_TRUE_TEMP - ROOM_REF) / (PIG_READ_TEMP - ROOM_REF)))
    return 1.0


def calibrate_frame(frame):
    _reload_temp_calibration()
    arr = np.asarray(frame, dtype=float)
    if GAIN == 1.0:
        return arr
    room = float(np.median(arr))
    warm = arr > room
    out = arr.copy()
    out[warm] = room + (arr[warm] - room) * GAIN
    return out


# Uncorrected readings of the last ~10 s, written to raw_stats.json so calibrate_temp.py can
# calibrate against what the sensor really sees right now (main.py owns the sensor, so a
# second program cannot read it).
RAW_STATS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "raw_stats.json")
RAW_WRITE_EVERY = 2.0
_raw_hist = deque(maxlen=40)
_last_raw_write = 0.0
_raw_ema = None


def _record_raw(arr):
    global _last_raw_write, _raw_ema
    if not USE_TEMP_CALIBRATION:      # only calibrate_temp.py needs this file; skip the SD-card writes
        return
    # same running average the dashboard uses (FrameSmoother, defined further down), so
    # calibrate_temp.py calibrates against the number you actually see, not the noisy raw peak
    a = TEMP_SMOOTH_ALPHA
    _raw_ema = arr.copy() if _raw_ema is None else _raw_ema + a * (arr - _raw_ema)
    _raw_hist.append((float(_raw_ema.max()), float(np.median(_raw_ema))))
    now = time.time()
    if now - _last_raw_write < RAW_WRITE_EVERY:
        return
    _last_raw_write = now
    try:
        data = {"time": now, "n": len(_raw_hist), "offset": TEMP_OFFSET,
                "raw_max": float(np.median([m for m, _ in _raw_hist])),
                "room": float(np.median([r for _, r in _raw_hist]))}
        tmp = RAW_STATS_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(data, f)
        os.replace(tmp, RAW_STATS_FILE)
    except Exception:
        pass


BAD_LOW, BAD_HIGH = -20.0, 80.0
MAX_BAD_PIXELS = 40          # more than this (about 5 % of 768) = the whole frame is garbage


SPIKE_DELTA = 5.0            # a pixel this much hotter than ALL 8 neighbours is noise, not a pig


def _remove_spikes(arr):
    """A lone hot pixel (like the 57 C reading at 19:21 with a normal frame average) is replaced
    by the median of its neighbours. A real pig is a blob of several pixels, so it is kept."""
    padded = np.pad(arr, 1, constant_values=-1e9)
    rows, cols = arr.shape
    shifts = [padded[1 + dr:1 + dr + rows, 1 + dc:1 + dc + cols]
              for dr in (-1, 0, 1) for dc in (-1, 0, 1) if (dr, dc) != (0, 0)]
    spike = (arr - np.max(shifts, axis=0)) > SPIKE_DELTA
    if spike.any():
        arr = arr.copy()
        for r, c in zip(*np.where(spike)):
            near = [arr[rr, cc] for rr in range(max(0, r - 1), min(rows, r + 2))
                    for cc in range(max(0, c - 1), min(cols, c + 2)) if (rr, cc) != (r, c)]
            arr[r, c] = float(np.median(near))
    return arr


def _repair_pixels(frame):
    arr = np.array(frame, dtype=float)
    bad = ~np.isfinite(arr) | (arr < BAD_LOW) | (arr > BAD_HIGH)
    n_bad = int(bad.sum())
    if n_bad == 0:
        return _remove_spikes(arr)
    if n_bad > MAX_BAD_PIXELS:
        raise RuntimeError("MLX90640 frame rejected: %d bad pixels" % n_bad)
    good_median = float(np.median(arr[~bad]))
    rows, cols = arr.shape
    for r, c in zip(*np.where(bad)):
        near = [arr[rr, cc] for rr in range(max(0, r - 1), min(rows, r + 2))
                for cc in range(max(0, c - 1), min(cols, c + 2)) if not bad[rr, cc]]
        arr[r, c] = float(np.median(near)) if near else good_median
    return _remove_spikes(arr)


def read_frame(mlx):
    if SIMULATION_MODE:
        frame = _simulate_frame()
    else:
        # Real sensor: a failed read must NEVER be replaced by made-up data. The old code fell
        # back to _simulate_frame() here, which produced fake 42 C "pig" readings and fake
        # FEVER alerts whenever the MLX90640 had a bad read. Now the bad read is skipped and
        # the last good frame stays on screen (thermal_reader_loop catches the error).
        if mlx is None:
            raise RuntimeError("MLX90640 not initialised - not using simulated data")
        try:
            frame_flat = [0] * 768
            mlx.getFrame(frame_flat)
            frame = np.array(frame_flat, dtype=float).reshape(24, 32)
        except Exception as e:
            raise RuntimeError("MLX90640 read failed: " + str(e))
        # The MLX90640 reports a few broken pixels as -273.15 C (and sometimes one wild hot
        # pixel, like the 910 C in your log). Repair those pixels from their neighbours; only
        # drop the whole frame if a lot of it is garbage.
        frame = _repair_pixels(frame)
        _record_raw(frame)

    if not (SIMULATION_MODE or mlx is None):
        frame = calibrate_frame(frame)

    if FLIP_HORIZONTAL:
        frame = np.fliplr(frame)
    if FLIP_VERTICAL:
        frame = np.flipud(frame)

    return frame

def _simulate_frame():
    frame = []
    for r in range(24):
        row = []
        for c in range(32):
            row.append(25.0 + random.uniform(0, 3))
        frame.append(row)
    for r in range(4, 10):
        for c in range(2, 9):
            frame[r][c] = 36.0 + random.uniform(0, 2)
    for r in range(4, 10):
        for c in range(12, 19):
            frame[r][c] = 36.0 + random.uniform(0, 2)
    if random.random() < 0.3:
        for r in range(4, 10):
            for c in range(12, 19):
                frame[r][c] = 40.5 + random.uniform(0, 1.5)
    return np.array(frame)

def get_temp_stats(frame):
    flat = frame.flatten()
    max_temp = round(float(np.max(flat)), 2)
    min_temp = round(float(np.min(flat)), 2)
    avg_temp = round(float(np.mean(flat)), 2)
    hot_idx = np.unravel_index(np.argmax(frame), frame.shape)
    hot_row = int(hot_idx[0])
    hot_col = int(hot_idx[1])
    if hot_row < 8:
        zone_row = "Top"
    elif hot_row < 16:
        zone_row = "Middle"
    else:
        zone_row = "Bottom"
    if hot_col < 11:
        zone_col = "Left"
    elif hot_col < 21:
        zone_col = "Center"
    else:
        zone_col = "Right"
    return {
        "max_temp": max_temp,
        "min_temp": min_temp,
        "avg_temp": avg_temp,
        "hot_spot_row": hot_row,
        "hot_spot_col": hot_col,
        "hot_zone": zone_row + "-" + zone_col,
        "frame": frame.tolist()
    }

# ── Pig presence ────────────────────────────────────────────────────────────
# The old rule counted pixels >= 35.0 C. Pig skin seen through the MLX90640 is often only
# 33-36 C (it depends on distance and room temperature), so a resting pig had almost no
# pixels above 35 and was reported as "no pig". Now a pig is a connected warm blob that is
# clearly warmer than the room, measured against the room itself.
BODY_DELTA = 4.0        # C above the room (median of the frame) to count as warm
BODY_MIN_ABS = 30.0     # never treat anything below this as a body
BLOB_DETECTED = 20      # warm pixels in the biggest blob for PIG_DETECTED (of 768)
BLOB_POSSIBLE = 8       # ... for PIG_POSSIBLE
BLOB_FULL = 40          # blob size that counts as 100 % confidence
SMOOTH_FRAMES = 8       # a pig lying still must not flicker in and out of "detected"

_recent_presence = []


def _largest_warm_blob(arr):
    """Pixel count of the biggest connected area clearly warmer than the room."""
    room = float(np.median(arr))
    thr = max(room + BODY_DELTA, BODY_MIN_ABS)
    mask = arr >= thr
    rows, cols = mask.shape
    seen = np.zeros_like(mask, dtype=bool)
    best = 0
    for r in range(rows):
        for c in range(cols):
            if mask[r, c] and not seen[r, c]:
                size = 0
                stack = [(r, c)]
                seen[r, c] = True
                while stack:
                    cr, cc = stack.pop()
                    size += 1
                    for nr, nc in ((cr + 1, cc), (cr - 1, cc), (cr, cc + 1), (cr, cc - 1)):
                        if 0 <= nr < rows and 0 <= nc < cols and mask[nr, nc] and not seen[nr, nc]:
                            seen[nr, nc] = True
                            stack.append((nr, nc))
                best = max(best, size)
    return best, mask


def detect_pig_presence(frame):
    arr = np.asarray(frame, dtype=float)
    blob, _ = _largest_warm_blob(arr)

    if blob >= BLOB_DETECTED:
        raw = "PIG_DETECTED"
    elif blob >= BLOB_POSSIBLE:
        raw = "PIG_POSSIBLE"
    else:
        raw = "NO_PIG_DETECTED"

    # smoothing: look at the last few frames, not just this one
    _recent_presence.append(raw != "NO_PIG_DETECTED")
    del _recent_presence[:-SMOOTH_FRAMES]
    seen_recently = sum(_recent_presence)

    if raw == "PIG_DETECTED":
        status = "PIG_DETECTED"
    elif seen_recently >= 3:
        status = "PIG_DETECTED" if raw == "PIG_POSSIBLE" else "PIG_POSSIBLE"
    else:
        status = raw

    confidence = round(min(100.0, blob / BLOB_FULL * 100.0), 1)
    return status, confidence


# ── Body movement seen by the thermal camera ───────────────────────────────
# Warm-pixel COUNT only says a pig is there. Movement is how much the picture changes
# between two frames, measured on the pig's own pixels.
MOVE_DELTA = 1.0         # C change of a pixel between two readings that counts as movement
MOVE_FULL = 0.25         # share of body pixels changed that counts as 100 % movement
MOVE_WINDOW = 30         # readings averaged (about 30 s at one reading per second)


class ThermalMotion:
    def __init__(self):
        self.prev = None
        self.scores = []

    def update(self, frame):
        arr = np.asarray(frame, dtype=float)
        score = 0.0
        if self.prev is not None:
            room = float(np.median(arr))
            thr = max(room + BODY_DELTA, BODY_MIN_ABS)
            body = (arr >= thr) | (self.prev >= thr)
            area = int(body.sum())
            if area >= BLOB_POSSIBLE:
                changed = int((np.abs(arr - self.prev)[body] >= MOVE_DELTA).sum())
                score = min(1.0, (changed / area) / MOVE_FULL)
        self.prev = arr
        self.scores.append(score)
        del self.scores[:-MOVE_WINDOW]
        return round(float(np.mean(self.scores)), 3)



# ── Temperature smoothing ──────────────────────────────────────────────────
# The MLX90640 is noisy: every pixel wobbles by a few tenths of a degree from one frame to the
# next, and calibrate_frame() then multiplies that wobble by GAIN. The old code showed the single
# hottest pixel of every raw frame, so the number (and the label on the video boxes) jumped
# around constantly. FrameSmoother blends each new frame into a running average (an exponential
# moving average), which keeps the picture live but removes most of the random noise.
#   TEMP_SMOOTH_ALPHA = 1.0 -> no smoothing, 0.2 -> default (about 1.5-2 s of averaging),
#   0.1 -> very steady but slower to react. Change without editing code:
#       TEMP_SMOOTH_ALPHA=0.15 python3 main.py
TEMP_SMOOTH_ALPHA = min(1.0, max(0.02, float(os.environ.get("TEMP_SMOOTH_ALPHA", "0.2"))))
# Averaging also removes the "hottest of 768 noisy pixels" bias, so the pig can read a few tenths of
# a degree LOWER than before. If that happens, compare with a reference thermometer and add the
# difference here, e.g.  TEMP_OFFSET=0.4 python3 main.py   (default 0 = no change).
TEMP_OFFSET = float(os.environ.get("TEMP_OFFSET", "0"))


class FrameSmoother:
    def __init__(self, alpha=None):
        self.alpha = TEMP_SMOOTH_ALPHA if alpha is None else alpha
        self.state = None

    def update(self, frame):
        arr = np.asarray(frame, dtype=float)
        if self.state is None or self.state.shape != arr.shape:
            self.state = arr.copy()
        else:
            self.state = self.state + self.alpha * (arr - self.state)
        return self.state + TEMP_OFFSET


# ── Activity (movement) tracker ────────────────────────────────────────────
# The old score was 0.5 * (share of warm pixels) + 0.5 * (PIR zones that are high RIGHT NOW).
# Warm pixels only say a pig is there, not that it moves, and a pig covers only ~10-20 % of the
# picture, so the score could not get above ~0.35 even when the PIR fired -> always "sleeping".
# The new score is real movement:
#   * thermal movement : share of the pig's own pixels that changed between two readings
#   * PIR movement     : share of the last ACT_PIR_WINDOW seconds in which any PIR pin was really
#                        high. One trigger (about 3 s) is only 0.1 of 30 s, so a single twitch or
#                        a false trigger cannot make a sleeping pig "active"; it takes about 3
#                        separate triggers (or steady motion) within 30 s.
# and the final score is the stronger of the two (either sensor proves the pig is moving).
# PIR only counts while the thermal camera also sees a pig, so a farmer walking by is ignored.
ACT_WINDOW = 10          # seconds (one update per second) averaged into the score
ACT_MOVE_DELTA = 1.0     # C change of a pig pixel between two readings that counts as movement
ACT_THERMAL_FULL = 0.12  # share of body pixels changed that counts as 100 % thermal movement
ACT_PIR_WINDOW = 30      # seconds the PIR share is measured over
ACT_PIR_FULL = 0.50      # share of that window the PIR was high that counts as 100 % PIR movement


class ActivityTracker:
    def __init__(self):
        self.prev = None
        self.thermal_hist = deque(maxlen=ACT_WINDOW)
        self.pir_hist = deque(maxlen=ACT_PIR_WINDOW)
        self.last = {"thermal": 0.0, "pir": 0.0}

    def update(self, smooth_frame, pir_states, pig_present=True, pir_share=None):
        """Call once per second with the SMOOTHED frame. Returns the activity score 0.0-1.0.
        pir_share = pir.get_pir_raw_share(ACT_PIR_WINDOW); without it the once-a-second pin
        samples are averaged instead (less accurate)."""
        arr = np.asarray(smooth_frame, dtype=float)
        t_now = 0.0
        if self.prev is not None and pig_present:
            room = float(np.median(arr))
            thr = max(room + BODY_DELTA, BODY_MIN_ABS)
            body = (arr >= thr) | (self.prev >= thr)
            area = int(body.sum())
            if area >= BLOB_POSSIBLE:
                changed = int((np.abs(arr - self.prev)[body] >= ACT_MOVE_DELTA).sum())
                t_now = min(1.0, (changed / area) / ACT_THERMAL_FULL)
        self.prev = arr
        self.thermal_hist.append(t_now)

        pir_now = 1.0 if (pig_present and pir_states and any(pir_states.values())) else 0.0
        self.pir_hist.append(pir_now)

        thermal = float(np.mean(self.thermal_hist))
        if pir_share is not None:
            share = float(pir_share) if pig_present else 0.0
        else:
            share = float(np.sum(self.pir_hist)) / ACT_PIR_WINDOW      # window counted as full
        pir = min(1.0, share / ACT_PIR_FULL)
        self.last = {"thermal": round(thermal, 3), "pir": round(pir, 3)}
        return round(max(thermal, pir), 3)


def detect_activity_state(activity_score, max_temp, nh3_ppm):
    # Distinguish between sleeping and sick
    # Based on: Gonzalez-Sanchez et al. [25]
    # Normal sleeping pig has low activity
    # but normal temperature and ammonia

    if activity_score >= 0.6:
        return "ACTIVE"
    elif activity_score >= 0.25:
        # Low activity — check if sleeping or sick
        if max_temp <= 40.0 and nh3_ppm <= 25:
            return "SLEEPING"
        else:
            return "LETHARGIC"
    else:
        # Very low activity
        if max_temp <= 39.5 and nh3_ppm <= 20:
            return "DEEP_SLEEP"
        else:
            return "LETHARGIC"

def get_status_rules(max_temp):
    if max_temp >= 40.5:
        return "FEVER"
    elif max_temp >= 40.0:
        return "ELEVATED"
    return "NORMAL"
