"""What the gearing did on a lap: speed in each gear at the rev limiter,
and how long the car spent on it.

The Volvo S40 at Daytona's tri-oval hit the limiter at 243 km/h in sixth
and stayed there for about 6 seconds a lap. That was read off a raw trace
by hand. A lap summary should say it.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from support import run_module  # noqa: E402

from telemetrist import analysis  # noqa: E402

LIMIT = 8500
# km/h per rpm in each gear, measured on the Volvo with the 13/44 final.
RATIO = {4: 186.3 / LIMIT, 5: 213.2 / LIMIT, 6: 243.1 / LIMIT}
LENGTH_M = 4000.0


def _lap(phases, dt_ms=40):
    """Samples for (gear, seconds, speed_from, speed_to, gas) phases.

    rpm follows from the gear's ratio, held at the limiter when the speed
    would need more, the way the game cuts the engine there.
    """
    out, t, dist = [], 0, 0.0
    for gear, secs, v0, v1, gas in phases:
        n = int(secs * 1000 / dt_ms)
        for i in range(n):
            v = v0 + (v1 - v0) * i / max(1, n - 1)
            rpm = min(LIMIT, v / RATIO[gear])
            out.append({"t_ms": t, "norm_pos": (dist / LENGTH_M) % 1.0,
                        "speed_kmh": v, "rpm": rpm, "gear": gear,
                        "gas": gas, "brake": 0.0})
            t += dt_ms
            dist += v / 3.6 * dt_ms / 1000
    return out


def test_a_lap_on_the_limiter_says_how_long_and_in_which_gear():
    samples = _lap([(4, 4, 150, 186, 1.0), (5, 4, 186, 213, 1.0),
                    (6, 6, 213, 243.1, 1.0), (6, 6, 243.1, 243.1, 1.0),
                    (6, 3, 243, 180, 0.0)])
    g = analysis.gearing(samples, limiter_rpm=LIMIT)
    assert g["top_gear"] == 6, g
    # Six seconds held, plus the last half second of the climb, which is
    # already within 1% of the limiter.
    assert 5.5 <= g["on_limiter_s"] <= 7.0, g
    # About 405 m held at 243 km/h, plus that half second.
    assert 380 <= g["on_limiter_m"] <= 480, g
    at = {row["gear"]: row["kmh_at_limiter"] for row in g["gears"]}
    assert abs(at[6] - 243.1) < 1 and abs(at[5] - 213.2) < 1, at
    assert "limiter" in g["verdict"] and "6" in g["verdict"], g["verdict"]


def test_a_lap_summary_says_where_top_gear_sat_on_the_limiter():
    import json
    import os
    from support import lasting_dir, make_session
    from telemetrist import db
    os.environ.setdefault("TELEMETRIST_DATA", lasting_dir("gearing-"))
    os.environ.setdefault("TELEMETRIST_BRIDGE_PORT", "0")
    os.environ.setdefault("TELEMETRIST_NO_AUTOSTART", "1")
    import importlib
    s = importlib.import_module("telemetrist.server")
    sid = make_session(s._conn)
    s._conn.execute("UPDATE sessions SET track_length_m = ? WHERE id = ?",
                    (LENGTH_M, sid))
    samples = _lap([(4, 4, 150, 186, 1.0), (5, 4, 186, 213, 1.0),
                    (6, 6, 213, 243.1, 1.0), (6, 6, 243.1, 243.1, 1.0),
                    (6, 3, 243, 180, 0.0)])
    lap = db.store_lap(s._conn, sid, 1, 23000, True,
                       [tuple(x.get(c, 0.0) for c in db.SAMPLE_COLUMNS[1:])
                        for x in samples])
    g = json.loads(s.lap_summary(lap))["gearing"]
    assert g["where"].startswith("from "), g


def test_a_top_gear_that_never_reaches_the_limiter_says_how_far_short():
    """Sixth on its longest setting: 280 km/h at the limiter, and the car
    stops at 264 on drag, 500 rpm short."""
    long_sixth = 280.2 / LIMIT
    RATIO[7] = long_sixth  # a stand-in gear number for the long sixth
    try:
        samples = _lap([(5, 4, 186, 213, 1.0), (7, 10, 213, 263.7, 1.0),
                        (7, 5, 263.7, 263.7, 1.0)])
        g = analysis.gearing(samples, limiter_rpm=LIMIT)
    finally:
        del RATIO[7]
    assert g["on_limiter_s"] == 0, g
    assert g["top_speed_kmh"] == 263.7, g
    assert 450 <= g["rpm_short_of_limiter"] <= 550, g
    assert "short" in g["verdict"], g["verdict"]


def test_a_short_shift_into_top_gear_is_not_called_too_long():
    """Fifth for a second before the brakes never had time to rev out;
    that says nothing about its length."""
    samples = _lap([(4, 6, 120, 186.3, 1.0), (5, 1, 186, 190, 1.0),
                    (5, 3, 190, 120, 0.0)])
    g = analysis.gearing(samples, limiter_rpm=LIMIT)
    assert g["top_gear"] == 5 and g["verdict"] is None, g


def test_a_lap_that_never_used_full_throttle_in_top_gear_says_nothing():
    samples = _lap([(4, 5, 100, 150, 0.5), (5, 5, 150, 170, 0.6)])
    g = analysis.gearing(samples, limiter_rpm=LIMIT)
    assert g["verdict"] is None, g


def test_without_a_known_limiter_the_lap_reports_its_own_peak():
    samples = _lap([(6, 6, 213, 243.1, 1.0), (6, 6, 243.1, 243.1, 1.0)])
    g = analysis.gearing(samples, limiter_rpm=None)
    assert g["limiter_rpm"] is None and g["peak_rpm"] == LIMIT, g
    assert g["on_limiter_s"] is None, g


def test_the_session_knows_the_limiter_from_any_gear_revved_out():
    """A lap geared too long for top gear to reach the limiter still revs
    out the lower gears, so the session knows the limit from those."""
    from support import make_session, temp_db
    from telemetrist import db
    RATIO[7] = 280.2 / LIMIT
    try:
        long_geared = _lap([(4, 4, 150, 186.3, 1.0), (5, 4, 186, 213, 1.0),
                            (7, 10, 213, 263.7, 1.0),
                            (7, 5, 263.7, 263.7, 1.0)])
    finally:
        del RATIO[7]
    with temp_db() as path:
        conn = db.connect(path)
        try:
            sid = make_session(conn)
            cols = db.SAMPLE_COLUMNS[1:]
            lap = db.store_lap(conn, sid, 1, 54000, True,
                               [tuple(s.get(c, 0.0) for c in cols)
                                for s in long_geared])
            assert db.session_limiter_rpm(conn, sid) == LIMIT
            g = analysis.gearing(db.get_samples(conn, lap),
                                 db.session_limiter_rpm(conn, sid))
            assert g["rpm_short_of_limiter"] and g["on_limiter_s"] == 0, g
        finally:
            conn.close()


# The Volvo's setup screen, as the driver read it: each setting's text is
# teeth, driving/driven, so 17/19 is a ratio of 19/17. Only the settings the
# driver read are real; the rest of each list is filler of the same form.
SIXTH = ["30/30", "29/30", "28/31", "28/32", "27/32", "27/33", "27/34",
         "21/26", "20/25", "19/24", "19/23", "18/22", "18/21", "17/19"]
FINAL = ["13/53", "13/52", "13/51", "13/50", "13/49", "13/48", "13/47",
         "13/46", "13/45", "13/45", "13/44", "13/43"]


def test_a_setting_is_read_as_the_ratio_the_screen_shows():
    assert abs(analysis.ratio_from_item("17/19") - 19 / 17) < 1e-9
    assert abs(analysis.ratio_from_item("13/43") - 43 / 13) < 1e-9
    assert analysis.ratio_from_item("3.385") == 3.385
    assert analysis.ratio_from_item("Hard") is None


def test_every_sixth_gear_setting_is_priced_in_kmh_at_the_limiter():
    """Measured on 6th setting 13 with the 13/43 final: 280.4 km/h at the
    limiter. Setting 7 (21/26) was driven too, on lap 845 of the night, and
    topped out on the limiter at 252.9-253.1. The prediction has to land
    there from the setting-13 lap alone."""
    gearing = {"limiter_rpm": LIMIT, "gears": [
        {"gear": 6, "kmh_per_1000_rpm": 280.4 / LIMIT * 1000}]}
    items = {"INTERNAL_GEAR_7": (SIXTH, 0, 1), "FINAL_RATIO": (FINAL, 0, 1)}
    values = {"INTERNAL_GEAR_7": 13, "FINAL_RATIO": 11}
    opts = analysis.gear_options(gearing, items, values)
    sixth = {o["setting"]: o for o in opts["gears"]["6"]}
    assert sixth[13]["current"] and sixth[13]["shown"] == "17/19", sixth[13]
    assert abs(sixth[13]["kmh_at_limiter"] - 280.4) < 0.2, sixth[13]
    assert abs(sixth[7]["kmh_at_limiter"] - 253.0) < 0.5, sixth[7]
    # And the final drive, priced for top gear: 13/44 shortens it 2.3%.
    final = {o["setting"]: o for o in opts["final"]}
    assert final[11]["current"]
    assert abs(final[10]["top_gear_kmh_at_limiter"] - 280.4 * 43 / 44) < 0.3


def test_without_the_screens_text_there_are_no_options():
    gearing = {"limiter_rpm": LIMIT, "gears": [
        {"gear": 6, "kmh_per_1000_rpm": 33.0}]}
    assert analysis.gear_options(gearing, {}, {"INTERNAL_GEAR_7": 13}) is None


if __name__ == "__main__":
    sys.exit(1 if run_module(globals()) else 0)
