import os
import time
import random
import threading
from collections import deque

try:
    import RPi.GPIO as GPIO
    LIB_AVAILABLE = True
except (ImportError, RuntimeError):
    LIB_AVAILABLE = False
    print("[pir] RPi.GPIO not available - PIR sensors DISABLED (all zones read 'no motion').")
    print("[pir] Fix: activate your venv and run  pip install RPi.GPIO  (or  pip install rpi-lgpio on Trixie).")

PIR_PINS = {
    "zone_1": 17,
    "zone_2": 27,
    # zone_3 (GPIO22, pin 15) removed: that PIR sensor is broken.
    # To add a sensor back later, just put the line back:  "zone_3": 22,
}

# The HC-SR501 output goes HIGH for its time-delay and then LOW for ~2.5 s, even while the
# animal keeps moving (when the jumper is on "L"). We poll fast, remember the last time each
# zone was HIGH, and keep reporting "motion" for HOLD_SECONDS afterwards, so the dashboard
# does not flicker on/off.
POLL_INTERVAL = 0.05                                            # 20 reads per second
HOLD_SECONDS = float(os.environ.get("PIR_HOLD_SECONDS", "4"))   # keep "motion" this long after the last HIGH
WINDOW_SECONDS = float(os.environ.get("PIR_WINDOW_SECONDS", "30"))  # activity is averaged over this window
FAKE_MOTION = os.environ.get("PIR_SIMULATE", "0") == "1"        # only for testing without hardware

SIMULATION_MODE = not LIB_AVAILABLE
_lock = threading.Lock()
_setup_done = False
_stop = threading.Event()
_thread = None

_last_high = {name: 0.0 for name in PIR_PINS}     # last time each zone read HIGH
_raw = {name: False for name in PIR_PINS}         # instantaneous pin level
_history = deque()                                # (time, any_zone_held) samples for the window
_raw_history = deque()                            # (time, any_zone_pin_high) - the real pin, no hold
HISTORY_STEP = 0.1                                # seconds between history samples


def is_simulated():
    return SIMULATION_MODE or not _setup_done


def _sample_once(now):
    """Read every pin once and update the hold timers."""
    for name, pin in PIR_PINS.items():
        if FAKE_MOTION and (SIMULATION_MODE or not _setup_done):
            high = random.random() < 0.02
        elif SIMULATION_MODE or not _setup_done:
            high = False
        else:
            high = bool(GPIO.input(pin))
        _raw[name] = high
        if high:
            _last_high[name] = now


def _poll_loop():
    last_hist = 0.0
    while not _stop.is_set():
        try:
            now = time.time()
            with _lock:
                _sample_once(now)
                if now - last_hist >= HISTORY_STEP:
                    held = any(now - t <= HOLD_SECONDS for t in _last_high.values())
                    _history.append((now, held))
                    _raw_history.append((now, any(_raw.values())))
                    last_hist = now
                cutoff = now - WINDOW_SECONDS
                while _history and _history[0][0] < cutoff:
                    _history.popleft()
                while _raw_history and _raw_history[0][0] < cutoff:
                    _raw_history.popleft()
        except Exception as e:
            print("[pir] Read error: " + str(e))
        time.sleep(POLL_INTERVAL)


def setup_pir_sensors():
    global _setup_done, SIMULATION_MODE, _thread
    if LIB_AVAILABLE:
        try:
            GPIO.setwarnings(False)
            GPIO.setmode(GPIO.BCM)
            for name, pin in PIR_PINS.items():
                # pull-down: an unplugged signal wire reads LOW instead of floating
                GPIO.setup(pin, GPIO.IN, pull_up_down=GPIO.PUD_DOWN)
            _setup_done = True
            print("[pir] HC-SR501 sensors ready on pins: " + str(PIR_PINS) +
                  "  (hold %.0fs, window %.0fs)" % (HOLD_SECONDS, WINDOW_SECONDS))
        except Exception as e:
            print("[pir] Setup error: " + str(e) + " - PIR sensors DISABLED")
            SIMULATION_MODE = True
    if _thread is None or not _thread.is_alive():
        _stop.clear()
        _thread = threading.Thread(target=_poll_loop, daemon=True)
        _thread.start()
    return _setup_done


def read_pir_states():
    """{zone_name: bool}. True while the zone is HIGH or was HIGH within the last HOLD_SECONDS."""
    now = time.time()
    with _lock:
        return {name: (now - _last_high[name]) <= HOLD_SECONDS for name in PIR_PINS}


def read_pir_raw():
    """Instantaneous pin levels, for debugging only."""
    with _lock:
        return dict(_raw)


def get_pir_activity_score():
    """0.0-1.0: share of the last WINDOW_SECONDS in which any zone showed motion."""
    with _lock:
        if not _history:
            return 0.0
        return round(sum(1 for _, held in _history if held) / len(_history), 3)


def get_pir_raw_share(seconds=30.0):
    """0.0-1.0: share of the last `seconds` in which any PIR pin was really HIGH (no hold time).
    The window is always counted as full, so right after a start-up one pulse cannot look like
    constant movement. A single HC-SR501 trigger is about 3 s, i.e. 0.1 of a 30 s window."""
    seconds = min(float(seconds), WINDOW_SECONDS)
    now = time.time()
    with _lock:
        high = sum(1 for t, h in _raw_history if h and now - t <= seconds)
    return round(min(1.0, high / (seconds / HISTORY_STEP)), 3)


def cleanup_pir():
    _stop.set()
    if LIB_AVAILABLE and _setup_done:
        try:
            GPIO.cleanup()
        except Exception:
            pass
