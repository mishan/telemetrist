"""Pace notes for a rally stage, worked out from a stored run of it.

DiRT Rally 2.0 sends no pace notes, but a run's positions draw the road. A
call is a corner of that path: its side, a severity from 1 (tightest) to 6
by its tightest radius, and where along the stage it starts. They describe
the line that was driven, so a cut or a slide reads as part of the corner,
and they know nothing of crests, jumps, surface or what to not cut.
"""

import math

STEP_M = 5.0
# Averaged over this many meters either side: enough to lose the jitter of a
# car sliding on gravel, short enough to keep a hairpin.
SMOOTH_M = 10.0
# The largest radius, in meters, of each severity; wider is no corner.
GRADES = ((18.0, 1), (30.0, 2), (48.0, 3), (75.0, 4), (115.0, 5),
          (180.0, 6))
# A bend has to turn the road this far to be worth calling.
MIN_TURN_DEG = 12.0
# Shorter than this is a kink in the driven line, not a bend in the road.
MIN_LENGTH_M = 15.0
# Two bends the same way with less than this between them are one corner.
JOIN_M = 20.0
HAIRPIN_DEG = 130.0
LONG_M = 90.0
# A run of a stage starts on its line. One that starts further in than this
# is free roam, which goes round at will: DirtFish puts the car at 71%.
START_WITHIN = 0.05


def _path(samples: list[dict], length_m: float) -> list[tuple]:
    """(x, z) every STEP_M of the stage from where the run starts, with the
    first point's distance."""
    pts, last = [], -1.0
    for s in samples:
        if s["pos_x"] is None or s["norm_pos"] is None:
            continue
        d = s["norm_pos"] * length_m
        if d > last:
            pts.append((d, s["pos_x"], s["pos_z"]))
            last = d
    if len(pts) < 2:
        return []
    out, i = [], 0
    d = pts[0][0]
    while d <= pts[-1][0]:
        while pts[i + 1][0] < d:
            i += 1
        (a, ax, az), (b, bx, bz) = pts[i], pts[i + 1]
        f = (d - a) / (b - a)
        out.append((d, ax + f * (bx - ax), az + f * (bz - az)))
        d += STEP_M
    return out


def _smooth(values: list[float], n: int) -> list[float]:
    return [sum(values[max(0, i - n):i + n + 1])
            / len(values[max(0, i - n):i + n + 1])
            for i in range(len(values))]


def calls(samples: list[dict], length_m: float | None) -> list[dict]:
    """The stage's calls in order: `at_m` and `end_m` from the start, `side`
    "L" or "R", `grade` 1-6, `hairpin` and `long`."""
    first = next((s["norm_pos"] for s in samples
                  if s["norm_pos"] is not None), None)
    if not length_m or first is None or first > START_WITHIN:
        return []
    path = _path(samples, length_m)
    if len(path) < 5:
        return []
    n = round(SMOOTH_M / STEP_M)
    xs = _smooth([p[1] for p in path], n)
    zs = _smooth([p[2] for p in path], n)
    # Heading change per meter of road, + to the right.
    curve = [0.0]
    for i in range(1, len(path) - 1):
        ax, az = xs[i] - xs[i - 1], zs[i] - zs[i - 1]
        bx, bz = xs[i + 1] - xs[i], zs[i + 1] - zs[i]
        road = (math.hypot(ax, az) + math.hypot(bx, bz)) / 2
        curve.append(math.atan2(ax * bz - az * bx, ax * bx + az * bz) / road
                     if road > 0.5 else 0.0)
    curve.append(0.0)

    # Over three steps, so one kink cannot set a corner's severity.
    curve = _smooth(curve, 1)

    bends, i, least = [], 0, 1 / GRADES[-1][0]
    while i < len(curve):
        if abs(curve[i]) < least:
            i += 1
            continue
        right, j = curve[i] > 0, i
        while j < len(curve) and abs(curve[j]) >= least \
                and (curve[j] > 0) == right:
            j += 1
        if bends and bends[-1][2] == right \
                and (i - bends[-1][1]) * STEP_M <= JOIN_M:
            bends[-1][1] = j
        else:
            bends.append([i, j, right])
        i = j

    out = []
    for i, j, right in bends:
        turned = abs(math.degrees(sum(curve[i:j]) * STEP_M))
        if turned < MIN_TURN_DEG or (j - i) * STEP_M < MIN_LENGTH_M:
            continue
        radius = 1 / max(abs(c) for c in curve[i:j])
        grade = next(g for r, g in GRADES if radius <= r)
        out.append({"at_m": round(path[i][0]), "end_m": round(path[j - 1][0]),
                    "side": "R" if right else "L", "grade": grade,
                    "hairpin": turned >= HAIRPIN_DEG and grade <= 2,
                    "long": (j - i) * STEP_M >= LONG_M})
    return out
