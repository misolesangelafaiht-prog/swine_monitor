"""
Relative surface-temperature screening.

The thermal camera measures SKIN temperature (about 33-36 C on a healthy pig, far below the
38.5-39.5 C core) and is only accurate to roughly +-1-2 C, so an absolute "fever number" cannot
be trusted. What can be trusted is a CHANGE, so this module compares:

  1. the pen with ITS OWN normal  - how far the pig's hottest skin is above the room, now
     (median of the last 10 minutes) versus the last few hours when the pig was calm.
     Measuring "above the room" cancels day/night and weather changes.
  2. a pig with the OTHER pigs    - if one warm blob stays hotter than the others.

It only ever says "check this pig with a rectal thermometer"; it never claims a temperature.
"""
import json
import os
import time
from collections import deque

import numpy as np

from sensor import BODY_DELTA, BODY_MIN_ABS, BLOB_POSSIBLE

STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "baseline_state.json")

LEARN_MINUTES = 60        # minutes of calm history needed before any comparison is made
BASELINE_HOURS = 6        # how far back the pig's "normal" is taken from
RECENT_MINUTES = 10       # a rise must hold for this long before it is reported
MIN_RECENT_MINUTES = 6    # ... and we need at least this many minutes of data in that window
MIN_SAMPLES_PER_MINUTE = 10
ELEVATED_DELTA = 1.5      # C above the pig's own normal -> ELEVATED (check this pig)
FEVER_DELTA = 2.5         # C above the pig's own normal -> FEVER   (check now)
OUTLIER_DELTA = 1.5       # C hotter than the median of the other pigs
OUTLIER_SHARE = 0.8       # ... in at least this share of the comparable readings
OUTLIER_RADIUS = 5.0      # ... and always the SAME place (pixels): pigs taking turns do not count
MIN_COMPARABLE = 120      # ... and in at least this many readings (about 2 minutes)
TOP_PIXELS = 3            # a blob's temperature = mean of its hottest 3 pixels (less noise)


def warm_blobs(frame):
    """[(pixel_count, top_pixels_mean_above_room, (row, col))] for every warm area, hottest first."""
    arr = np.asarray(frame, dtype=float)
    room = float(np.median(arr))
    mask = arr >= max(room + BODY_DELTA, BODY_MIN_ABS)
    rows, cols = mask.shape
    seen = np.zeros_like(mask, dtype=bool)
    blobs = []
    for r in range(rows):
        for c in range(cols):
            if mask[r, c] and not seen[r, c]:
                stack, cells, where = [(r, c)], [], []
                seen[r, c] = True
                while stack:
                    cr, cc = stack.pop()
                    cells.append(arr[cr, cc])
                    where.append((cr, cc))
                    for nr, nc in ((cr + 1, cc), (cr - 1, cc), (cr, cc + 1), (cr, cc - 1)):
                        if 0 <= nr < rows and 0 <= nc < cols and mask[nr, nc] and not seen[nr, nc]:
                            seen[nr, nc] = True
                            stack.append((nr, nc))
                if len(cells) >= BLOB_POSSIBLE:
                    top = sorted(cells, reverse=True)[:TOP_PIXELS]
                    centre = (float(np.mean([p[0] for p in where])), float(np.mean([p[1] for p in where])))
                    blobs.append((len(cells), float(np.mean(top)) - room, centre))
    blobs.sort(key=lambda b: -b[1])
    return blobs


class SurfaceBaseline:
    def __init__(self, path=STATE_FILE, clock=time.time):
        self.path = path
        self.clock = clock
        self.minutes = deque()          # finished minutes: {t, e, comp, flag, learn}
        self.cur_minute = None
        self.cur = {"e": [], "comp": 0, "flag": 0, "pts": []}
        self.state = "LEARNING"
        self._load()

    # ── persistence: a restart must not throw away an hour of learning ──
    def _load(self):
        try:
            with open(self.path) as f:
                data = json.load(f)
            cutoff = self.clock() - BASELINE_HOURS * 3600
            for m in data.get("minutes", []):
                if m["t"] >= cutoff:
                    self.minutes.append(m)
            if self.minutes:
                print("[baseline] Loaded %d minutes of history" % len(self.minutes))
        except (OSError, ValueError, KeyError, TypeError):
            pass

    def _save(self):
        try:
            tmp = self.path + ".tmp"
            with open(tmp, "w") as f:
                json.dump({"minutes": list(self.minutes)}, f)
            os.replace(tmp, self.path)
        except OSError:
            pass

    # ── one reading ──
    def update(self, frame, activity_state="SLEEPING"):
        now = self.clock()
        minute = int(now // 60)
        if self.cur_minute is None:
            self.cur_minute = minute
        if minute != self.cur_minute:
            self._close_minute(now)
            self.cur_minute = minute

        blobs = warm_blobs(frame)
        calm = activity_state != "ACTIVE"      # eating / playing / fighting heats the skin: not "normal"
        if blobs and calm:
            self.cur["e"].append(blobs[0][1])
            if len(blobs) >= 2:
                others = float(np.median([b[1] for b in blobs[1:]]))
                self.cur["comp"] += 1
                if blobs[0][1] - others >= OUTLIER_DELTA:
                    self.cur["flag"] += 1
                    self.cur["pts"].append(blobs[0][2])
        return self._evaluate(now)

    def _close_minute(self, now):
        e = self.cur["e"]
        if len(e) >= MIN_SAMPLES_PER_MINUTE:
            self.minutes.append({
                "t": self.cur_minute * 60,
                "e": round(float(np.median(e)), 3),
                "comp": self.cur["comp"], "flag": self.cur["flag"],
                "cr": round(float(np.mean([p[0] for p in self.cur["pts"]])), 1) if self.cur["pts"] else None,
                "cc": round(float(np.mean([p[1] for p in self.cur["pts"]])), 1) if self.cur["pts"] else None,
                # a minute that already looks abnormal must not become part of "normal"
                "learn": self.state not in ("ELEVATED", "FEVER"),
            })
            cutoff = now - BASELINE_HOURS * 3600
            while self.minutes and self.minutes[0]["t"] < cutoff:
                self.minutes.popleft()
            if self.cur_minute % 5 == 0:       # every 5 minutes: gentle on the SD card
                self._save()
        self.cur = {"e": [], "comp": 0, "flag": 0, "pts": []}

    def _evaluate(self, now):
        recent_from = now - RECENT_MINUTES * 60
        recent = [m for m in self.minutes if m["t"] >= recent_from]
        if self.cur["e"]:
            pts = self.cur["pts"]
            recent = recent + [{"e": float(np.median(self.cur["e"])),
                                "comp": self.cur["comp"], "flag": self.cur["flag"],
                                "cr": float(np.mean([p[0] for p in pts])) if pts else None,
                                "cc": float(np.mean([p[1] for p in pts])) if pts else None}]
        base = [m["e"] for m in self.minutes if m["t"] < recent_from and m.get("learn", True)]

        out = {"state": "LEARNING", "risk": 0.0, "delta": None, "outlier": 0.0,
               "baseline": None, "recent": None, "learned_minutes": len(base), "reason": ""}

        comp = sum(m["comp"] for m in recent)
        flag = sum(m["flag"] for m in recent)
        outlier = comp >= MIN_COMPARABLE and flag / comp >= OUTLIER_SHARE and len(recent) >= MIN_RECENT_MINUTES
        if outlier:      # the hot spot must stay in one place (the same pig), not hop between pigs
            pts = [(m["cr"], m["cc"]) for m in recent if m.get("flag") and m.get("cr") is not None]
            if pts:
                mr, mc = float(np.median([p[0] for p in pts])), float(np.median([p[1] for p in pts]))
                outlier = all(((p[0] - mr) ** 2 + (p[1] - mc) ** 2) ** 0.5 <= OUTLIER_RADIUS for p in pts)
        out["outlier"] = round(flag / comp, 2) if comp else 0.0

        if len(base) >= LEARN_MINUTES and len(recent) >= MIN_RECENT_MINUTES:
            baseline = float(np.median(base))
            now_e = float(np.median([m["e"] for m in recent]))
            delta = now_e - baseline
            out.update(baseline=round(baseline, 2), recent=round(now_e, 2), delta=round(delta, 2))
            if delta >= FEVER_DELTA:
                out["state"] = "FEVER"
                out["reason"] = "pen %.1f C above its own normal for %d min" % (delta, RECENT_MINUTES)
            elif delta >= ELEVATED_DELTA:
                out["state"] = "ELEVATED"
                out["reason"] = "pen %.1f C above its own normal for %d min" % (delta, RECENT_MINUTES)
            else:
                out["state"] = "NORMAL"
            out["risk"] = round(min(100.0, max(0.0, delta) / FEVER_DELTA * 100.0), 1)

        if outlier:                                   # works even while the baseline is still learning
            if out["state"] not in ("FEVER", "ELEVATED"):
                out["state"] = "ELEVATED"
                out["reason"] = "one pig stays hotter than the others"
            out["risk"] = max(out["risk"], 60.0)
        elif out["state"] == "LEARNING":
            if len(base) >= LEARN_MINUTES:
                out["reason"] = "waiting for calm readings (pig has been active)"
            else:
                out["reason"] = "learning normal temperature (%d of %d min)" % (len(base), LEARN_MINUTES)

        self.state = out["state"]
        return out
