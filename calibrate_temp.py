#!/usr/bin/env python3
"""
One-command temperature calibration against a pig whose temperature you know.

With main.py RUNNING and a pig that is normal in front of the camera:

    python3 calibrate_temp.py              # pig = 39.2 C (middle of the normal 38.7-39.8 range)
    python3 calibrate_temp.py --true 39.0  # or the temperature you measured with a thermometer
    python3 calibrate_temp.py --reset      # delete the calibration (back to the built-in default)

It reads what the sensor sees right now (raw_stats.json, written by main.py), works out the
gain that makes this pig read the given temperature, and saves temp_calibration.json. main.py
applies it within about a second. Re-run it if you move the sensor or change its distance.
"""
import argparse
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
RAW = os.path.join(HERE, "raw_stats.json")
OUT = os.path.join(HERE, "temp_calibration.json")


def main():
    ap = argparse.ArgumentParser(description="Calibrate pig temperature")
    ap.add_argument("--true", type=float, default=39.2, help="the pig's real temperature in C (default 39.2)")
    ap.add_argument("--reset", action="store_true", help="remove the calibration")
    a = ap.parse_args()

    if a.reset:
        if os.path.exists(OUT):
            os.remove(OUT)
        print("temp_calibration.json removed: main.py goes back to its built-in gain.")
        return 0

    if not 36.0 <= a.true <= 42.0:
        print("--true should be a pig body temperature between 36 and 42 C."); return 1
    try:
        with open(RAW) as f:
            r = json.load(f)
    except (OSError, ValueError):
        print("No raw_stats.json yet. Start main.py first and wait ~10 seconds."); return 1
    if time.time() - r["time"] > 10:
        print("raw_stats.json is %.0f s old - is main.py running?" % (time.time() - r["time"])); return 1
    if r["n"] < 20:
        print("Only %d readings so far - wait a few more seconds and run again." % r["n"]); return 1

    room, read = r["room"], r["raw_max"]
    if read - room < 4.0:
        print("The hottest spot (%.1f C) is only %.1f C above the room (%.1f C): no pig in view?" % (read, read - room, room))
        return 1
    if read >= a.true:
        print("The sensor already reads %.1f C, at or above %.1f C - no correction needed." % (read, a.true)); return 1

    offset = float(r.get("offset", 0.0))     # TEMP_OFFSET that main.py adds after the gain
    gain = (a.true - offset - room) / (read - room)
    if gain > 3.0:
        print("That would need a gain of %.1f (limit 3.0). The pig is too small/far in the picture - move the sensor closer." % gain)
        return 1
    with open(OUT, "w") as f:
        json.dump({"gain": round(gain, 4), "room_ref": round(room, 2), "pig_read": round(read, 2),
                   "pig_true": a.true, "set_at": time.strftime("%Y-%m-%d %H:%M:%S")}, f, indent=2)
    print("Room %.1f C | pig reads %.1f C -> shown as %.1f C | gain %.3f" % (room, read, a.true, gain))
    print("Saved %s. main.py applies it within a second." % OUT)
    return 0


if __name__ == "__main__":
    sys.exit(main())
