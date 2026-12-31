"""What a run's driving shows of its setup, in a game that reports none.

Two things come through: the gearing, as engine speed over the speed of the
wheels, the same to four figures on every run; and how far the suspension
sits in its travel, which ride height and springs set. Springs, dampers,
bars and alignment do not show on their own, so a run that matches is not
proof that nothing was changed.
"""

from __future__ import annotations

import json
import statistics

from . import db

_COL = {name: i for i, name in enumerate(db.SAMPLE_COLUMNS[1:])}
MIN_KMH = 30.0
MIN_IN_GEAR = 40
# A gear's ratio is read where it holds still: through a slipping clutch or
# spinning wheels it spreads far past this.
STEADY = 0.01
MIN_DRIVEN = 400
# Runs on one setup agree within 0.0002 in gearing. Their suspension medians
# spread 0.7 mm over five stages and a gravel park, measured on one car.
GEARING_DIFFERS = 0.005
SUSPENSION_DIFFERS_MM = 1.5


def _spread(values: list[float]) -> float:
    q = statistics.quantiles(values, n=4)
    return (q[2] - q[0]) / statistics.median(values)


def gearing(samples: list[tuple]) -> dict[int, float]:
    """Engine rpm per km/h at the driven wheels, by gear."""
    axles: tuple[dict, dict] = ({}, {})
    for s in samples:
        speed, gear = s[_COL["speed_kmh"]], s[_COL["gear"]]
        if (speed < MIN_KMH or gear < 1 or s[_COL["gas"]] < 0.5
                or s[_COL["brake"]] > 0.02):
            continue
        for by_gear, a, b in ((axles[0], "slip_fl", "slip_fr"),
                              (axles[1], "slip_rl", "slip_rr")):
            wheel = speed * (1 + (s[_COL[a]] + s[_COL[b]]) / 2)
            if wheel > MIN_KMH:
                by_gear.setdefault(gear, []).append(s[_COL["rpm"]] / wheel)
    out = {}
    for gear in sorted(set(axles[0]) & set(axles[1])):
        # The driven axle is the one that turns with the engine.
        steady = [(_spread(v), statistics.median(v))
                  for v in (axles[0][gear], axles[1][gear])
                  if len(v) >= MIN_IN_GEAR]
        if steady and min(steady)[0] < STEADY:
            out[gear] = round(min(steady)[1], 3)
    return out


def suspension(samples: list[tuple], travel: list) -> tuple | None:
    """(front, rear) median position in mm while driving."""
    moving = [t for s, t in zip(samples, travel)
              if t is not None and s[_COL["speed_kmh"]] >= MIN_KMH]
    if len(moving) < MIN_DRIVEN:
        return None
    return tuple(round(statistics.median(t[i] for t in moving), 2)
                 for i in (0, 1))


def differences(was: dict, now: dict) -> list[str]:
    """What in `now` does not match `was`, in words."""
    out = []
    gears = [g for g in now["gearing"] if g in was["gearing"]
             and abs(now["gearing"][g] / was["gearing"][g] - 1)
             > GEARING_DIFFERS]
    if gears:
        out.append("gearing (" + ", ".join(
            f"gear {g} {'shorter' if now['gearing'][g] > was['gearing'][g] else 'longer'}"
            f" by {abs(now['gearing'][g] / was['gearing'][g] - 1):.1%}"
            for g in gears) + ")")
    for i, end in enumerate(("front", "rear")):
        if was["suspension"] and now["suspension"]:
            d = now["suspension"][i] - was["suspension"][i]
            if abs(d) > SUSPENSION_DIFFERS_MM:
                out.append(f"{end} ride height or springs (sits {abs(d):.1f} "
                           f"mm off)")
    return out


def record(conn, lap_id: int, samples: list[tuple], travel: list) -> str:
    """Store what this run shows, and return how it differs from the first
    run stored under the same setup name on this car; "" where it does not,
    or there is none to compare with. Runs with no name are compared with
    the one before."""
    now = {"gearing": gearing(samples),
           "suspension": suspension(samples, travel)}
    lap = conn.execute(
        "SELECT l.setup_name, s.car, s.sim FROM laps l JOIN sessions s ON"
        " s.id = l.session_id WHERE l.id = ?", (lap_id,)).fetchone()
    car = db.car_and_driver(lap["car"])[0].lower()
    named = bool(lap["setup_name"])
    note = ""
    for r in conn.execute(
            "SELECT t.*, s.car FROM setup_traces t JOIN laps l ON"
            " l.id = t.lap_id JOIN sessions s ON s.id = l.session_id"
            " WHERE l.setup_name = ? AND s.sim = ? AND t.lap_id < ?"
            " ORDER BY t.lap_id " + ("ASC" if named else "DESC"),
            (lap["setup_name"], lap["sim"], lap_id)):
        was = _read(r)
        if (db.car_and_driver(r["car"])[0].lower() != car or not car
                or not (was["gearing"] and now["gearing"]
                        or was["suspension"] and now["suspension"])):
            continue
        found = differences(was, now)
        if found:
            note = (f"does not match "
                    + (f"'{lap['setup_name']}'" if named else "the run before")
                    + f" (run {r['lap_id']}): " + "; ".join(found))
        break
    front, rear = now["suspension"] or (None, None)
    if now["gearing"] or now["suspension"]:
        with conn:
            conn.execute(
                "INSERT OR REPLACE INTO setup_traces VALUES (?, ?, ?, ?, ?)",
                (lap_id, json.dumps(now["gearing"]), front, rear, note))
    return note


def _read(r) -> dict:
    return {"gearing": {int(k): v for k, v in json.loads(r["gearing"]).items()},
            "suspension": None if r["susp_front_mm"] is None
            else (r["susp_front_mm"], r["susp_rear_mm"])}


def note(conn, lap_id: int) -> str:
    r = conn.execute("SELECT note FROM setup_traces WHERE lap_id = ?",
                     (lap_id,)).fetchone()
    return r["note"] if r else ""


def standing_note(conn, sim: str) -> str:
    """The last run's mismatch, until the driver names what is on the car."""
    r = conn.execute(
        "SELECT l.id, l.setup_name, s.car FROM laps l JOIN sessions s ON"
        " s.id = l.session_id WHERE s.sim = ? ORDER BY l.id DESC LIMIT 1",
        (sim,)).fetchone()
    if not r or dict(car=r["car"], setup_name=r["setup_name"]) != \
            db.driving(conn):
        return ""
    return note(conn, r["id"])
