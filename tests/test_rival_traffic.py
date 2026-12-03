"""Whether a lap was driven alone or in someone's tow.

A lap time on a fast circuit says little until you know whether another
car was close: at Daytona a car within 60 m ahead was worth ~0.2 s a lap.
These pin the per-lap traffic reading list_rivals attaches to each rival's
best laps, measured against every other car on the server and the
driver's own.
"""

import atexit
import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from support import lasting_dir, make_session, run_module  # noqa: E402

from telemetrist import analysis, db  # noqa: E402

LENGTH = 4000.0
SPEED = 200.0           # km/h, everywhere
HZ = 10


def _trace(start, seconds=LENGTH / (SPEED / 3.6) * 1.2, t0=0.0, hz=HZ):
    """(t_s, spline) of a car at constant speed from spline `start`."""
    dt = 1.0 / hz
    step = SPEED / 3.6 * dt / LENGTH
    return [(t0 + i * dt, (start + i * step) % 1.0)
            for i in range(int(seconds * hz))]


def test_a_car_close_ahead_reads_as_a_tow():
    me = _trace(0.0)
    ahead = _trace(20.0 / LENGTH)
    t = analysis.lap_traffic(me, {"R2": ahead}, LENGTH)
    assert t["verdict"] == "towed", t
    assert t["towed_share"] > 0.95, t
    assert t["pushed_share"] == 0.0, t
    assert abs(t["ahead_m"] - 20) <= 1, t
    assert t["near"] == ["R2"], t


def test_a_car_close_behind_reads_as_pushed():
    me = _trace(0.0)
    behind = _trace(-15.0 / LENGTH)
    t = analysis.lap_traffic(me, {"R2": behind}, LENGTH)
    assert t["verdict"] == "pushed", t
    assert t["pushed_share"] > 0.95 and t["towed_share"] == 0.0, t
    assert abs(t["behind_m"] - 15) <= 1, t


def test_a_car_either_side_reads_as_both():
    me = _trace(0.0)
    t = analysis.lap_traffic(
        me, {"R2": _trace(20.0 / LENGTH), "R3": _trace(-30.0 / LENGTH)},
        LENGTH)
    assert t["verdict"] == "towed and pushed", t
    assert abs(t["ahead_m"] - 20) <= 1 and abs(t["behind_m"] - 30) <= 1, t
    assert t["near"] == ["R2", "R3"], t


def test_a_car_a_kilometer_away_leaves_the_lap_solo():
    me = _trace(0.0)
    far = _trace(1000.0 / LENGTH)
    t = analysis.lap_traffic(me, {"R2": far}, LENGTH)
    assert t["verdict"] == "solo", t
    assert t["near"] == [] and t["checked"] == ["R2"], t
    assert t["ahead_m"] is None, t


def test_a_car_not_on_track_at_the_time_is_not_checked():
    me = _trace(0.0, t0=0.0)
    later = _trace(10.0 / LENGTH, t0=500.0)
    t = analysis.lap_traffic(me, {"R2": later}, LENGTH)
    assert t["verdict"] == "solo" and t["checked"] == [], t


def test_ten_hz_samples_out_of_step_still_place_the_gap():
    # The other car is sampled half a tick later than ours: at 55 m/s a
    # nearest-sample match would be off by ~3 m, interpolation is not.
    me = _trace(0.0)
    ahead = [(t + 0.05, s) for t, s in _trace(30.0 / LENGTH)]
    ahead = [(t, (s + SPEED / 3.6 * 0.05 / LENGTH) % 1.0) for t, s in ahead]
    t = analysis.lap_traffic(me, {"R2": ahead}, LENGTH)
    assert abs(t["ahead_m"] - 30) <= 0.5, t


# --- from the database ------------------------------------------------------

def _batch(conn, sid, cars, name=None):
    """One posted batch: every car's trace on one sim clock.

    cars: {car_index: start spline}. Lap counters advance at the line.
    name: every driver's name, instead of R<car_index>.
    """
    samples, drivers = [], []
    for car, start in cars.items():
        lap, prev = 0, None
        for t, s in _trace(start, seconds=LENGTH / (SPEED / 3.6) * 2.5):
            if prev is not None and s < prev:
                lap += 1
            prev = s
            samples.append({"car_index": car, "lap_count": lap, "spline": s,
                            "speed_kmh": SPEED, "gas": 1.0, "brake": 0.0,
                            "t_ms": int(t * 1000)})
        drivers.append({"car_index": car, "lap_count": lap,
                        "driver_name": name or f"R{car}",
                        "car_model": "volvo",
                        "best_lap_ms": None, "last_lap_ms": None})
    db.store_rival_batch(conn, sid, drivers, samples)


def test_rivals_running_nose_to_tail_tow_each_other():
    with tempfile.TemporaryDirectory() as d:
        conn = db.connect(Path(d) / "t.db")
        try:
            sid = make_session(conn)
            # R6 runs 25 m behind R5; R7 is half a lap away.
            _batch(conn, sid, {5: 0.5, 6: 0.5 - 25.0 / LENGTH, 7: 0.0})
            front = db.rival_lap_traffic(conn, sid, 5, 1, LENGTH)
            back = db.rival_lap_traffic(conn, sid, 6, 1, LENGTH)
            alone = db.rival_lap_traffic(conn, sid, 7, 1, LENGTH)
        finally:
            conn.close()
    assert front["verdict"] == "pushed" and front["near"] == ["R6"], front
    assert back["verdict"] == "towed" and back["near"] == ["R5"], back
    assert abs(back["ahead_m"] - 25) <= 1, back
    assert alone["verdict"] == "solo", alone
    assert sorted(alone["checked"]) == ["R5", "R6"], alone


def test_drivers_of_one_name_are_still_separate_cars():
    with tempfile.TemporaryDirectory() as d:
        conn = db.connect(Path(d) / "t.db")
        try:
            sid = make_session(conn)
            # As in the test above, under one name: a shared trace would
            # mix R6, 25 m behind, with R7, half a lap away.
            _batch(conn, sid, {5: 0.5, 6: 0.5 - 25.0 / LENGTH, 7: 0.0},
                   name="Sam")
            front = db.rival_lap_traffic(conn, sid, 5, 1, LENGTH)
        finally:
            conn.close()
    assert front["verdict"] == "pushed", front
    assert abs(front["behind_m"] - 25) <= 1, front
    assert front["checked"] == ["Sam", "Sam"], front


# Columns after speed, gas and brake in a short stored sample.
_REST = (0.0, 6, 8000, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 26.0, 26.0, 26.0, 26.0,
         85.0, 85.0, 85.0, 85.0, 0.05, 0.05, 0)


def test_the_drivers_own_car_counts_as_traffic():
    with tempfile.TemporaryDirectory() as d:
        conn = db.connect(Path(d) / "t.db")
        try:
            sid = make_session(conn)
            # The rival runs 40 m behind the driver.
            _batch(conn, sid, {5: 0.5 - 40.0 / LENGTH})
            created, newest = conn.execute(
                "SELECT created_at, MAX(t_ms) FROM rival_samples").fetchone()
            # The driver's lap: from spline 0.5 on the same sim clock, one
            # lap long, stored with lap-relative t_ms.
            mine = [(t, s) for t, s in _trace(0.5)
                    if t * 1000 < LENGTH / (SPEED / 3.6) * 1000]
            lap_ms = int(mine[-1][0] * 1000)
            lap_id = db.store_lap(
                conn, sid, 1, lap_ms, True,
                [(int(t * 1000), s, SPEED, 1.0, 0.0, *_REST)
                 for t, s in mine])
            # It completed at the wall-clock instant of its last sample.
            conn.execute("UPDATE laps SET completed_at = ? WHERE id = ?",
                         (created - (newest - lap_ms) / 1000.0, lap_id))
            conn.commit()
            t = db.rival_lap_traffic(conn, sid, 5, 0, LENGTH)
        finally:
            conn.close()
    assert t["verdict"] == "towed" and t["near"] == ["you"], t
    assert abs(t["ahead_m"] - 40) <= 1, t


# --- the tool -----------------------------------------------------------------

_SERVER = None


def _server():
    global _SERVER
    if _SERVER is None:
        d = lasting_dir("ac-rival-traffic-")
        os.environ.setdefault("TELEMETRIST_DATA", d)
        os.environ.setdefault("AC_DOCS_DIR", d)
        os.environ.setdefault("TELEMETRIST_BRIDGE_PORT", "0")
        os.environ.setdefault("TELEMETRIST_NO_AUTOSTART", "1")
        import importlib
        _SERVER = importlib.import_module("telemetrist.server")
        atexit.register(_SERVER._bridge.stop)
    return _SERVER


def test_list_rivals_says_whether_each_best_lap_was_alone():
    try:
        srv = _server()
    except ImportError as e:
        print(f"  skipped: {e}")
        return
    sid = make_session(srv._conn)
    srv._conn.execute("UPDATE sessions SET track_length_m = ? WHERE id = ?",
                      (LENGTH, sid))
    srv._conn.commit()
    _batch(srv._conn, sid, {5: 0.5, 6: 0.5 - 25.0 / LENGTH})
    out = json.loads(srv.list_rivals(session_id=sid))
    by_car = {r["car_index"]: r for r in out["rivals"]}
    lap = by_car[6]["best_captured_laps"][0]
    assert lap["traffic"]["verdict"] == "towed", lap
    assert lap["traffic"]["near"] == ["R5"], lap
    assert by_car[5]["best_captured_laps"][0]["traffic"]["verdict"] \
        == "pushed", by_car[5]


def test_an_untimed_row_in_a_timed_batch_is_not_given_the_batch_clock():
    timed = {"created_at": 100.0, "t_ms": 5000}
    untimed = {"created_at": 100.0, "t_ms": None}
    alone = {"created_at": 101.0, "t_ms": None}
    got = analysis.rival_wall_times([timed, untimed, alone])
    assert got == [(100.0, timed), (101.0, alone)], got


if __name__ == "__main__":
    sys.exit(1 if run_module(globals()) else 0)
