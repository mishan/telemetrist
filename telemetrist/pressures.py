"""Hot tyre pressures against the tyre file's ideal, and the cold change.

Every tyre file names a hot pressure for each compound: PRESSURE_IDEAL in
tyres.ini, per axle. The in-game app reads it through CSP and the server
keeps it per car (db.tyre_ideals). This module only does arithmetic on it.

What it can claim, and what it cannot. Hot pressure settles by the third lap
of a stint and then holds within a few tenths for a given car, track, wheel
and cold pressure, so "the hot pressure these cold pressures give" is a
measured quantity, and so is the cold change that would put it on the file's
ideal. Whether the ideal is the fastest pressure is not measured here, and
nothing returned says so: every suggestion is labeled as the tyre file's.
How temperature or wear move pressure over a stint is not modeled either.

Pure functions; db and server supply the rows.
"""

from __future__ import annotations

import math
from statistics import median

WHEELS = ("fl", "fr", "rl", "rr")
FRONT = ("fl", "fr")
# The setup files' names for each wheel's cold pressure.
SETUP_NAME = {"fl": "PRESSURE_LF", "fr": "PRESSURE_RF",
              "rl": "PRESSURE_LR", "rr": "PRESSURE_RR"}

# The stint lap from which hot pressure has settled, counting the out-lap
# as lap 1. Measured over 993 laps of five cars: from here a wheel's hot
# pressure holds within about 0.3 psi at fixed cold pressure.
SETTLED_FROM_STINT_LAP = 3

BASIS = "tyre file's ideal (tyres.ini PRESSURE_IDEAL), not a lap-time optimum"


def ideal_for_compound(ideals: list[dict], compound_index) -> tuple:
    """The fitted compound's entry, or (None, why).

    `compound_index` is the setup's COMPOUND value: 0 is the file's [FRONT]
    and [REAR], n is [FRONT_n] and [REAR_n]. None means nobody said which is
    fitted, which is only answerable when the car has a single compound.
    """
    if not ideals:
        return None, ("this car's tyre-file ideal has not been read: the "
                      "in-game app sends it with the setup, so it needs the "
                      "current app and a setup report from this car")
    if compound_index is None:
        if len(ideals) == 1:
            return ideals[0], None
        return None, (f"the tyre file has {len(ideals)} compounds and which "
                      f"one is fitted is not known")
    try:
        index = int(round(float(compound_index)))
    except (TypeError, ValueError):
        return None, f"compound {compound_index!r} is not an index"
    for entry in ideals:
        if entry.get("index") == index:
            return entry, None
    return None, (f"compound {index} is fitted, and the tyre file read for "
                  f"this car lists only "
                  f"{', '.join(str(e.get('index')) for e in ideals)}")


def ideal_by_wheel(ideal: dict | None) -> dict:
    """{wheel: ideal psi or None}: the front ideal on the fronts, rear on
    the rears."""
    if not ideal:
        return {w: None for w in WHEELS}
    return {w: ideal.get("front" if w in FRONT else "rear") for w in WHEELS}


def compound_label(ideal: dict | None) -> str | None:
    if not ideal:
        return None
    return ideal.get("name") or ideal.get("short_name") or \
        f"compound {ideal.get('index')}"


def versus_ideal(pressures: dict, ideal: dict | None) -> dict:
    """{wheel: {psi, ideal, delta}}; delta is hot minus ideal, + is over.

    A wheel with no pressure or no ideal is left out rather than given a
    delta against nothing.
    """
    out = {}
    targets = ideal_by_wheel(ideal)
    for w in WHEELS:
        psi, target = pressures.get(w), targets[w]
        if psi is None or target is None:
            continue
        out[w] = {"psi": round(psi, 1), "ideal": target,
                  "delta": round(psi - target, 1)}
    return out


def snap_to_setup(psi: float, rng: dict | None) -> tuple:
    """`psi` on the setup's grid and inside its range: (value, note).

    Rounded to the nearest step counted from the minimum, the way the
    spinner moves, then clamped; `note` says when the clamp moved it, since
    a clamped suggestion does not reach the ideal. No range known: rounded
    to a tenth and the note says it was not checked. A half step rounds up.
    """
    if not rng or rng.get("min") is None or rng.get("max") is None:
        return round(psi, 1), "no setup range known for this car, so not " \
                              "rounded to its steps or checked against it"
    lo, hi, step = rng["min"], rng["max"], rng.get("step") or 0
    # Half a step rounds up, every time: round() sends halves to the even
    # step, so 22.5 and 23.5 would go opposite ways.
    value = lo + math.floor((psi - lo) / step + 0.5) * step if step > 0 \
        else psi
    note = None
    if value < lo:
        value, note = lo, (f"held at the setup's minimum, {lo:g}: the ideal "
                           f"needs {psi:.1f}")
    elif value > hi:
        value, note = hi, (f"held at the setup's maximum, {hi:g}: the ideal "
                           f"needs {psi:.1f}")
    return round(value, 4), note


def stint_laps(laps: list[dict]) -> list[int | None]:
    """Each lap's place in its stint, the out-lap being 1; None for a lap
    that visited the pits, which belongs to no stint.

    `laps` oldest first. A stint starts at an out-lap, or after a pit
    visit; the first lap read starts one too.
    """
    out: list[int | None] = []
    n = 0
    for lap in laps:
        if lap.get("pitted"):
            out.append(None)
            n = 0
            continue
        n = 1 if lap.get("out_lap") else n + 1
        out.append(n)
    return out


def settled(lap: dict, stint_lap: int | None) -> bool:
    """Whether a lap's hot pressure can stand for its cold pressure."""
    return (stint_lap is not None and stint_lap >= SETTLED_FROM_STINT_LAP
            and lap.get("complete", 1) and not lap.get("out_lap")
            and not lap.get("pitted") and not lap.get("outlier")
            and all(lap.get("hot", {}).get(w) is not None for w in WHEELS))


def cold_target(laps: list[dict], ideals: list[dict], ranges: dict) -> dict:
    """The cold pressure per wheel that puts the settled hot one on the
    tyre file's ideal.

    `laps` oldest first, each {lap_number, out_lap, pitted, outlier,
    complete, compound, hot: {wheel: lap-mean psi}, cold: {wheel: psi or
    None}, cold_source}. cold_source is "measured" (the lap's own setup
    fingerprint) or "session_last_seen" (whatever the session last
    reported, which may postdate the lap). `ranges` is db.pressure_ranges.

    Reads the newest settled lap and every settled lap of the same stint
    with the same compound and cold pressures: their median hot pressure
    per wheel. change = ideal - hot is a fact about those laps whatever the
    cold pressure was; suggested_cold = cold + change needs the cold
    pressure measured, so an uncertain one gets the change alone.

    `available: false` with `why` when there is nothing to say.
    """
    if not laps:
        return {"available": False, "why": "no laps yet"}
    positions = stint_laps(laps)
    usable = [(lap, n) for lap, n in zip(laps, positions) if settled(lap, n)]
    if not usable:
        return {"available": False,
                "why": (f"no settled lap yet: hot pressure settles from lap "
                        f"{SETTLED_FROM_STINT_LAP} of a stint (the out-lap is "
                        f"lap 1), not counting pit or outlier laps")}

    newest, _ = usable[-1]
    ideal, why = ideal_for_compound(ideals, newest.get("compound"))
    if ideal is None:
        return {"available": False, "why": why}

    def key(lap):
        return (lap.get("compound"), lap.get("cold_source"),
                tuple(lap.get("cold", {}).get(w) for w in WHEELS))

    # The same stint: walk back from the newest settled lap until a lap
    # that starts a stint, keeping only laps run on the same cold pressures.
    idx = laps.index(newest)
    group = []
    for lap, n in zip(reversed(laps[:idx + 1]),
                      reversed(positions[:idx + 1])):
        if n is None:
            break
        if settled(lap, n) and key(lap) == key(newest):
            group.append(lap)
        if n == 1:
            break
    group.reverse()

    targets = ideal_by_wheel(ideal)
    source = newest.get("cold_source")
    cold_known = source == "measured"
    per_wheel = {}
    for w in WHEELS:
        target = targets[w]
        if target is None:
            per_wheel[w] = {"ideal": None,
                            "why": "the tyre file names no ideal for this "
                                   "axle"}
            continue
        hot = median(lap["hot"][w] for lap in group)
        change = round(target - hot, 1)
        row = {"settled_hot": round(hot, 1), "ideal": target,
               "change": change}
        cold = newest.get("cold", {}).get(w)
        if cold_known and cold is not None:
            value, note = snap_to_setup(cold + change,
                                        ranges.get(SETUP_NAME[w]))
            row.update(cold=cold, suggested_cold=value)
            if note:
                row["note"] = note
        elif cold_known:
            row["why_no_cold"] = ("the setup did not report this wheel's "
                                  "cold pressure in psi")
        per_wheel[w] = row

    out = {
        "available": True,
        "basis": BASIS,
        "compound": compound_label(ideal),
        "laps": [lap.get("lap_number") for lap in group],
        "per_wheel": per_wheel,
    }
    if not cold_known:
        out["cold_unknown"] = (
            "the cold pressures these laps ran on were not measured with "
            "them" + (" (only the session's last-seen setup is known)"
                      if source == "session_last_seen" else "")
            + ", so only the change is given: add it to whatever cold "
              "pressure was on the car")
    return out
