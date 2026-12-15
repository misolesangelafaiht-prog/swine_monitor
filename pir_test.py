#!/usr/bin/env python3
"""
SwineGuard - test of the three HC-SR501 PIR motion sensors.

Run this ON THE RASPBERRY PI, with main.py STOPPED (Ctrl+C in its window),
so only one program reads the sensors:

    cd ~/swine_monitor
    source ~/myenv/bin/activate
    python3 pir_test.py            # guided test: one zone at a time, PASS / FAIL
    python3 pir_test.py --watch    # live monitor of all zones (Ctrl+C to stop)

It reads the same pins as pir.py (zone_1 = GPIO17, zone_2 = GPIO27, zone_3 = GPIO22).
"""
import argparse
import sys
import time

try:
    import RPi.GPIO as GPIO
except (ImportError, RuntimeError) as e:
    print("RPi.GPIO is NOT available in this Python environment (%s)." % e)
    print()
    print("That means main.py runs its motion sensors in SIMULATION MODE:")
    print("the Motion zones on the dashboard show RANDOM values, not real motion.")
    print()
    print("Fix: activate your environment and install the library:")
    print("    source ~/myenv/bin/activate")
    print("    pip install RPi.GPIO")
    sys.exit(2)

try:
    from pir import PIR_PINS            # the pins used by the real system
except Exception:
    PIR_PINS = {"zone_1": 17, "zone_2": 27, "zone_3": 22}

PHYSICAL = {17: 11, 27: 13, 22: 15}     # BCM number -> pin number on the 40-pin header


def label(zone, pin):
    return "%s (GPIO%d, pin %s)" % (zone.replace("_", " ").title(), pin, PHYSICAL.get(pin, "?"))


def clock():
    return time.strftime("%H:%M:%S")


def is_high(pin):
    return bool(GPIO.input(pin))


def looks_unconnected(pin):
    """
    A pin that nothing drives "floats": it simply follows the Pi's internal pull resistor
    (HIGH with pull-up, LOW with pull-down) and picks up random noise. A real sensor output
    drives the pin and ignores the pull resistors. Leaves the pin set to pull-down.
    """
    def sample(pud):
        GPIO.setup(pin, GPIO.IN, pull_up_down=pud)
        time.sleep(0.05)
        highs = 0
        for _ in range(10):
            highs += 1 if is_high(pin) else 0
            time.sleep(0.01)
        return highs
    up = sample(GPIO.PUD_UP)
    down = sample(GPIO.PUD_DOWN)
    return up >= 8 and down <= 2


NOT_CONNECTED = ("NOT CONNECTED: nothing is driving this pin (it just follows the Pi's internal resistor). "
                 "Check that the signal wire is on GPIO%d and that the sensor has 5 V and GND.")


def wait_for(pin, want_high, timeout, poll):
    """Seconds until the pin reaches the wanted state, or None if it never does."""
    t0 = time.time()
    while time.time() - t0 < timeout:
        if is_high(pin) == want_high:
            return time.time() - t0
        time.sleep(poll)
    return None


def setup():
    GPIO.setwarnings(False)
    GPIO.setmode(GPIO.BCM)
    for pin in PIR_PINS.values():
        GPIO.setup(pin, GPIO.IN, pull_up_down=GPIO.PUD_DOWN)


def warmup(seconds):
    if seconds <= 0:
        return
    print("Warming up the sensors for %d s (the HC-SR501 needs about a minute after power-on)." % seconds)
    print("Skip this with --no-warmup if they have been powered for a while.")
    for left in range(seconds, 0, -1):
        print("\r  %2d s left " % left, end="", flush=True)
        time.sleep(1)
    print("\r  done.          ")


def guided(args):
    results = {}
    for n, (zone, pin) in enumerate(PIR_PINS.items(), 1):
        print()
        print("=== %s ===" % label(zone, pin))
        # 0) is anything connected to this pin at all?
        if looks_unconnected(pin):
            results[zone] = ("FAIL", NOT_CONNECTED % pin)
            print("  -> %s" % results[zone][1])
            continue
        # 1) the sensor must be quiet before the test
        if is_high(pin):
            print("Reads HIGH before you moved. Stay out of view, waiting up to %d s for it to go quiet..." % args.quiet_timeout)
            if wait_for(pin, False, args.quiet_timeout, args.poll) is None:
                results[zone] = ("FAIL", "Stuck HIGH even with nobody in front of it. Check: time-delay knob turned fully up, "
                                         "jumper, sunlight/heat source in view, loose wire, or the 5 V supply.")
                print("  -> %s" % results[zone][1])
                continue
        # 2) ask for motion
        print(">>> ZONE %d: MOVE your hand or body in front of THIS sensor now (waiting up to %d s)..." % (n, args.move_timeout))
        t = wait_for(pin, True, args.move_timeout, args.poll)
        if t is None:
            results[zone] = ("FAIL", "No motion detected. Check: signal wire on GPIO%d, 5 V and GND wires, sensitivity knob, "
                                     "and that the sensor is not covered." % pin)
            print("  -> %s" % results[zone][1])
            continue
        detected_at = time.time()
        others = [z.replace("_", " ").title() for z, p in PIR_PINS.items() if p != pin and is_high(p)]
        print("  Motion detected after %.1f s." % t)
        if others:
            print("  Note: %s also reads HIGH (the sensors overlap, or you moved in front of both)." % ", ".join(others))
        # 3) it must return to quiet by itself (HC-SR501 stays HIGH for its time-delay)
        print("  Now stay out of view; waiting up to %d s for it to go quiet..." % args.quiet_timeout)
        q = wait_for(pin, False, args.quiet_timeout, args.poll)
        if q is None:
            results[zone] = ("FAIL", "Detected motion but stayed HIGH for more than %d s. Turn the time-delay knob down." % args.quiet_timeout)
            print("  -> %s" % results[zone][1])
            continue
        held = time.time() - detected_at
        results[zone] = ("PASS", "Detects motion and returns to quiet (it held HIGH for about %.0f s = the sensor's time-delay)." % held)
        print("  -> PASS: %s" % results[zone][1])
        time.sleep(1)

    print()
    print("================ RESULT ================")
    for zone, (verdict, text) in results.items():
        print("%-4s %s" % (verdict, label(zone, PIR_PINS[zone])))
        if verdict != "PASS":
            print("       %s" % text)
    ok = all(v == "PASS" for v, _ in results.values())
    print()
    print("All three motion sensors work." if ok else "At least one sensor needs attention (see above).")
    return 0 if ok else 1


def watch(args):
    items = list(PIR_PINS.items())
    unconnected = {z for z, p in items if looks_unconnected(p)}
    last = {z: is_high(p) for z, p in items}
    since = {z: time.time() for z, _ in items}
    triggers = {z: 0 for z, _ in items}
    high_secs = {z: 0.0 for z, _ in items}
    quiet_events = {z: 0 for z, _ in items}       # times it went from HIGH back to LOW
    from_trigger = {z: False for z, _ in items}   # current HIGH started with a motion we saw
    pulses = {z: [] for z, _ in items}            # lengths of HIGH periods that started with a motion we saw
    t_start = time.time()
    print("Live monitor. Wave in front of each sensor. Press Ctrl+C to stop.")
    for z, p in items:
        if z in unconnected:
            print("[%s] %-26s NOT CONNECTED (nothing is driving this pin)" % (clock(), label(z, p)))
        else:
            print("[%s] %-26s now: %s" % (clock(), label(z, p), "MOTION (HIGH)" if last[z] else "quiet (LOW)"))
    try:
        while True:
            for z, p in items:
                if z in unconnected:
                    continue
                s = is_high(p)
                if s != last[z]:
                    if s:
                        triggers[z] += 1
                        from_trigger[z] = True
                        print("[%s] %-26s MOTION  (HIGH)" % (clock(), label(z, p)))
                    else:
                        held = time.time() - since[z]
                        high_secs[z] += held
                        quiet_events[z] += 1
                        if from_trigger[z]:
                            pulses[z].append(held)
                        from_trigger[z] = False
                        print("[%s] %-26s quiet   (LOW) after %.1f s of motion" % (clock(), label(z, p), held))
                    last[z] = s
                    since[z] = time.time()
            time.sleep(args.poll)
    except KeyboardInterrupt:
        print()
        print("Summary (monitored for %.0f s):" % (time.time() - t_start))
        for z, p in items:
            if last[z]:
                high_secs[z] += time.time() - since[z]
                if from_trigger[z]:
                    pulses[z].append(time.time() - since[z])
            if z in unconnected:
                verdict = "NOT CONNECTED"
            elif triggers[z] == 0 and last[z] and quiet_events[z] == 0:
                verdict = "STUCK HIGH: it never went quiet (check the delay knob, the jumper, or what it can see)"
            elif triggers[z] == 0 and quiet_events[z] > 0:
                verdict = "was already HIGH at the start, then went quiet; no new motion seen - wave at it to test"
            elif triggers[z] == 0:
                verdict = "no motion seen - wave at it to test"
            else:
                verdict = "OK (about %.1f s HIGH per motion)" % (sum(pulses[z]) / max(len(pulses[z]), 1))
            print("  %-26s triggers: %-3d total HIGH: %5.1f s  %s" % (label(z, p), triggers[z], high_secs[z], verdict))
    return 0


def main():
    ap = argparse.ArgumentParser(description="Test the HC-SR501 PIR sensors used by SwineGuard")
    ap.add_argument("--watch", action="store_true", help="live monitor instead of the guided test")
    ap.add_argument("--no-warmup", action="store_true", help="skip the 30 s warm-up")
    ap.add_argument("--poll", type=float, default=0.1, help="seconds between reads (default 0.1)")
    ap.add_argument("--move-timeout", type=int, default=20, help="seconds to wait for you to move (default 20)")
    ap.add_argument("--quiet-timeout", type=int, default=90, help="seconds to wait for a sensor to go quiet (default 90)")
    args = ap.parse_args()

    setup()
    try:
        if not args.watch:
            warmup(0 if args.no_warmup else 30)
        return watch(args) if args.watch else guided(args)
    finally:
        GPIO.cleanup()


if __name__ == "__main__":
    sys.exit(main())
