#!/usr/bin/env python3
"""
Work out the thermal/webcam alignment numbers and write calibration.json.

Easy method (use a warm object: your hand, a mug of warm water, a hot-water bottle):
  1. Take a screenshot of the dashboard camera view with the warm object near the LEFT edge
     and another with it near the RIGHT edge (and, for the vertical axis, near the TOP and BOTTOM).
  2. In each screenshot note two x positions in pixels: where the HEAT blob is centred ("shown")
     and where the object REALLY is in the webcam picture ("actual").
  3. Run, for example:

       python3 align_helper.py --size 620x440 --x 232:185 438:540 --y 257:237 332:362

     --x / --y take pairs  shown:actual  (at least 2 per axis for scale + shift;
     with only 1 pair it can only shift). --size is the size of the camera picture in your
     screenshot (width x height) - any size works, positions are converted to fractions.
  4. calibration.json is written next to this script; main.py picks it up within ~2 seconds.
     Add --dry-run to only print the numbers.
"""
import argparse
import json
import os
import sys


def fit(pairs, size):
    pts = [(s / size, a / size) for s, a in pairs]          # (shown, actual) as 0..1 fractions
    if len(pts) == 1:
        s, a = pts[0]
        return 1.0, a - s                                    # scale, offset
    n = len(pts)
    ms = sum(p[0] for p in pts) / n
    ma = sum(p[1] for p in pts) / n
    var = sum((p[0] - ms) ** 2 for p in pts)
    if var < 1e-9:
        raise SystemExit("The 'shown' positions are all the same - use points far apart.")
    scale = sum((p[0] - ms) * (p[1] - ma) for p in pts) / var
    c = ma - scale * ms                                     # actual = scale * shown + c
    # camera.py draws  actual = 0.5 + (shown - 0.5) * scale + offset
    return scale, c - 0.5 + 0.5 * scale


def parse_pairs(items, name):
    out = []
    for it in items or []:
        try:
            a, b = it.split(":")
            out.append((float(a), float(b)))
        except ValueError:
            raise SystemExit("Bad %s value '%s' - use shown:actual, e.g. 232:185" % (name, it))
    return out


def main():
    ap = argparse.ArgumentParser(description="Compute thermal/webcam alignment")
    ap.add_argument("--size", default="640x480", help="camera picture size in your screenshot, WxH")
    ap.add_argument("--x", nargs="*", help="pairs shown:actual along the horizontal axis")
    ap.add_argument("--y", nargs="*", help="pairs shown:actual along the vertical axis")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    try:
        w, h = [float(v) for v in args.size.lower().split("x")]
    except ValueError:
        raise SystemExit("--size must look like 620x440")
    xs, ys = parse_pairs(args.x, "--x"), parse_pairs(args.y, "--y")
    if not xs and not ys:
        raise SystemExit("Give at least one --x or --y pair (see --help).")

    out = {"offset_x": 0.0, "offset_y": 0.0, "scale_x": 1.0, "scale_y": 1.0}
    if xs:
        out["scale_x"], out["offset_x"] = fit(xs, w)
    if ys:
        out["scale_y"], out["offset_y"] = fit(ys, h)
    out = {k: round(v, 4) for k, v in out.items()}
    print(json.dumps(out, indent=2))
    if args.dry_run:
        return
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "calibration.json")
    with open(path, "w") as f:
        json.dump(out, f, indent=2)
    print("written:", path)


if __name__ == "__main__":
    main()
