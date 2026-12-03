"""Hot pressures against the tyre file's ideal, and the cold change to hit it.

tyres.ini names a hot PRESSURE_IDEAL per compound and axle. The in-game app
reads it through CSP and sends it with the setup; the server sets each lap's
settled hot pressure against it and works out the cold pressure that would
put it there. These tests pin the pieces a wrong answer would come from: the
compound section, the axle, the setup's grid and limits, and the cases where
there is nothing honest to say.
"""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import lua_harness  # noqa: E402
from support import make_session, post, run_module, temp_db  # noqa: E402

from telemetrist import db, pressures  # noqa: E402
from telemetrist.bridge import Bridge  # noqa: E402

LUA_SKIP = lua_harness.require("lupa", "the tyre-file Lua test")

# A made-up car whose three compounds have different ideals, so a wrong
# section shows. (The real Civic is 29 psi on all three.)
THREE_COMPOUNDS = [
    {"index": 0, "name": "Semislicks", "front": 26.0, "rear": 26.0},
    {"index": 1, "name": "Street", "front": 29.0, "rear": 29.0},
    {"index": 2, "name": "Street90s", "front": 31.0, "rear": 30.0}]
# The 911 RSR: one compound, a front ideal a psi under the rear.
RSR = [{"index": 0, "name": "70's Slicks", "short_name": "V70",
        "front": 32.0, "rear": 33.0}]
# The RSS 4's cold-pressure spinner: 16 to 23 psi in steps of 1.
RSS_RANGES = {n: {"min": 16.0, "max": 23.0, "step": 1.0, "clicks": False}
              for n in pressures.SETUP_NAME.values()}


def _lap(n, hot, cold=(18, 18, 18, 18), compound=0, source="measured",
         **flags):
    return {"lap_number": n, "complete": 1, "compound": compound,
            "hot": dict(zip(pressures.WHEELS, hot if isinstance(hot, tuple)
                            else (hot,) * 4)),
            "cold": dict(zip(pressures.WHEELS, cold)),
            "cold_source": source, **flags}


def _stint(hot, n=6, **kw):
    """An out-lap and n-1 flying laps, every one at the same hot pressure."""
    return ([_lap(1, hot, out_lap=1, **kw)]
            + [_lap(i, hot, **kw) for i in range(2, n + 1)])


# --- which compound ------------------------------------------------------


def test_the_fitted_compound_picks_its_own_section():
    """Compound 1 is [FRONT_1]/[REAR_1], not the file's first section."""
    got, why = pressures.ideal_for_compound(THREE_COMPOUNDS, 1)
    assert got["name"] == "Street" and why is None, (got, why)
    got, _ = pressures.ideal_for_compound(THREE_COMPOUNDS, 2.0)   # setups store floats
    assert (got["front"], got["rear"]) == (31.0, 30.0), got

    out = pressures.cold_target(_stint(31.0, compound=1), THREE_COMPOUNDS, {})
    assert out["compound"] == "Street", out
    assert out["per_wheel"]["fl"]["ideal"] == 29.0, out
    assert out["per_wheel"]["fl"]["change"] == -2.0, out
    print(f"  compound 1 -> {out['compound']}, ideal 29, change -2.0")


def test_a_compound_the_file_does_not_list_is_not_matched_to_another():
    got, why = pressures.ideal_for_compound(THREE_COMPOUNDS, 5)
    assert got is None and "5" in why, why


def test_an_unknown_compound_is_only_answerable_with_one_in_the_file():
    got, _ = pressures.ideal_for_compound(RSR, None)
    assert got["front"] == 32.0, got
    got, why = pressures.ideal_for_compound(THREE_COMPOUNDS, None)
    assert got is None and "3 compounds" in why, why


# --- front and rear ------------------------------------------------------


def test_front_and_rear_are_held_to_their_own_ideal():
    """33 psi hot all round on the RSR is a psi over at the front only."""
    vs = pressures.versus_ideal({w: 33.0 for w in pressures.WHEELS},
                                RSR[0])
    assert {w: vs[w]["delta"] for w in vs} == \
        {"fl": 1.0, "fr": 1.0, "rl": 0.0, "rr": 0.0}, vs

    out = pressures.cold_target(_stint(33.0, cold=(22, 22, 22, 22)), RSR, {})
    pw = out["per_wheel"]
    assert (pw["fl"]["change"], pw["rr"]["change"]) == (-1.0, 0.0), pw
    assert (pw["fl"]["suggested_cold"], pw["rl"]["suggested_cold"]) == \
        (21.0, 22.0), pw
    print("  RSR at 33 hot: fronts 22 -> 21 cold, rears stay at 22")


# --- the setup's grid and limits ----------------------------------------


def test_a_suggestion_lands_on_the_spinners_steps():
    rng = {"min": 16.0, "max": 23.0, "step": 1.0}
    assert pressures.snap_to_setup(19.6, rng) == (20.0, None)
    assert pressures.snap_to_setup(19.4, rng) == (19.0, None)
    # Halves go up both times; round() would send these opposite ways.
    assert pressures.snap_to_setup(20.5, rng) == (21.0, None)
    assert pressures.snap_to_setup(21.5, rng) == (22.0, None)
    # Steps count from the minimum, not from zero.
    half = {"min": 15.5, "max": 30.0, "step": 1.0}
    assert pressures.snap_to_setup(20.2, half) == (20.5, None)


def test_a_suggestion_past_the_setups_limit_is_held_there_and_says_so():
    """The RSS 4 at Mugello: 28 hot on 18 cold wants 15, and 16 is the
    floor. The clamp means the ideal is not reached, which has to show."""
    out = pressures.cold_target(_stint(28.0), [{"index": 0, "front": 25.0,
                                                "rear": 25.0}], RSS_RANGES)
    fl = out["per_wheel"]["fl"]
    assert fl["change"] == -3.0 and fl["suggested_cold"] == 16.0, fl
    assert "minimum" in fl["note"] and "15.0" in fl["note"], fl
    high, note = pressures.snap_to_setup(25.0, RSS_RANGES["PRESSURE_LF"])
    assert high == 23.0 and "maximum" in note, note
    print(f"  {fl['note']}")


def test_with_no_range_known_the_suggestion_says_it_was_not_checked():
    value, note = pressures.snap_to_setup(19.64, None)
    assert value == 19.6 and "no setup range" in note, note


# --- when it cannot say -------------------------------------------------


def test_nothing_is_suggested_before_a_lap_has_settled():
    """The out-lap and the first flying lap are still warming up."""
    out = pressures.cold_target(_stint(30.0, n=2), THREE_COMPOUNDS, {})
    assert out["available"] is False and "settles" in out["why"], out
    assert pressures.cold_target([], THREE_COMPOUNDS, {})["available"] is False
    # Lap 3 of the stint is the first one read.
    out = pressures.cold_target(_stint(30.0, n=3), THREE_COMPOUNDS, {})
    assert out["available"] and out["laps"] == [3], out


def test_a_pit_visit_starts_the_count_again():
    laps = (_stint(30.0, n=5)
            + [_lap(6, 30.0, pitted=1), _lap(7, 30.0, out_lap=1),
               _lap(8, 30.0)])
    out = pressures.cold_target(laps, THREE_COMPOUNDS, {})
    # Laps 3-5 settled in the first stint; the second has not yet, so the
    # answer is still the first stint's, and says which laps it read.
    assert out["laps"] == [3, 4, 5], out


def test_a_stop_mid_race_restarts_the_count_without_an_out_lap_flag():
    """A stop during a race lap leaves the next lap unflagged: it started at
    the line at speed. The tyres it runs on are the ones fitted in the stop,
    so it is lap 1 of their stint all the same."""
    laps = (_stint(30.0, n=4)
            + [_lap(5, 30.0, pitted=1), _lap(6, 27.0), _lap(7, 27.0),
               _lap(8, 27.0)])
    assert pressures.stint_laps(laps) == [1, 2, 3, 4, None, 1, 2, 3]
    out = pressures.cold_target(laps, THREE_COMPOUNDS, {})
    assert out["laps"] == [8], out


def test_only_the_newest_settled_laps_cold_pressures_are_read():
    """Laps run on other cold pressures say nothing about these ones."""
    laps = (_stint(30.0, n=4, cold=(20, 20, 20, 20))
            + [_lap(5, 28.0), _lap(6, 28.0)])
    out = pressures.cold_target(laps, THREE_COMPOUNDS, {})
    assert out["laps"] == [5, 6], out
    assert out["per_wheel"]["fl"]["settled_hot"] == 28.0, out


def test_with_no_ideal_read_it_says_why_rather_than_guessing():
    out = pressures.cold_target(_stint(30.0), [], {})
    assert out["available"] is False and "tyre-file ideal" in out["why"]
    assert pressures.versus_ideal({"fl": 30.0}, None) == {}


def test_an_unmeasured_cold_pressure_gets_the_change_but_no_target():
    """The session's last-seen setup may postdate the lap, so cold + change
    could be built on the wrong cold. The change is still a fact."""
    out = pressures.cold_target(_stint(31.0, source="session_last_seen"),
                                THREE_COMPOUNDS, RSS_RANGES)
    fl = out["per_wheel"]["fl"]
    assert fl["change"] == -5.0 and "suggested_cold" not in fl, fl
    assert "session's last-seen" in out["cold_unknown"], out
    # And nothing at all known about the cold pressure says so too.
    out = pressures.cold_target(_stint(31.0, source=None), THREE_COMPOUNDS, {})
    assert "cold_unknown" in out and \
        "suggested_cold" not in out["per_wheel"]["fl"], out


def test_a_click_index_is_not_read_as_a_cold_pressure():
    out = pressures.cold_target(_stint(30.0, cold=(None,) * 4), THREE_COMPOUNDS, {})
    fl = out["per_wheel"]["fl"]
    assert "suggested_cold" not in fl and "psi" in fl["why_no_cold"], fl


# --- the app's report reaches the database ------------------------------


class _Col:
    session_id = 1
    running = True
    status = "recording (session 1)"
    laps_recorded = 0


def test_the_setup_report_stores_the_tyre_files_ideals_per_compound():
    with temp_db() as path:
        conn = db.connect(path)
        sid = make_session(conn, car="test_three_compound_car")
        _Col.session_id = sid
        b = Bridge(path, _Col(), port=0)
        b.start()
        try:
            spinners = [{"name": "PRESSURE_LF", "min": 15, "max": 48,
                         "step": 1, "value": 26}]
            code, body = post(b.port, "/setup", {
                "car": "test_three_compound_car", "spinners": spinners,
                "tyre_ideals": [
                    *THREE_COMPOUNDS,
                    {"index": 3, "front": 0, "rear": None},   # nothing there
                    {"index": "x", "front": 30},              # not an index
                    {"index": 1, "front": 99, "rear": 99},    # duplicate
                    {"index": 4, "front": 207, "rear": 207},  # kPa
                ]})
            assert code == 200 and body["tyre_ideals"] == 3, body
            got = db.tyre_ideals(conn, "test_three_compound_car")
            assert [(g["index"], g["front"], g["rear"]) for g in got] == \
                [(0, 26.0, 26.0), (1, 29.0, 29.0), (2, 31.0, 30.0)], got

            # A report with no ideals is a failed read, not an empty file.
            code, body = post(b.port, "/setup", {
                "car": "test_three_compound_car", "spinners": spinners})
            assert code == 200 and body["tyre_ideals"] == 0, body
            assert len(db.tyre_ideals(conn, "test_three_compound_car")) == 3
            print("  3 compounds stored, 4 malformed entries dropped")
        finally:
            b.stop()
            conn.close()


# --- the in-game app reads the right sections ---------------------------


def test_the_app_reads_every_compounds_section_and_stops_at_the_last():
    if LUA_SKIP:
        return lua_harness.skip("pip install lupa to run the Lua app tests")
    rec = lua_harness.Recorder()
    rec.ini_files["tyres.ini"] = {
        "FRONT": {"PRESSURE_IDEAL": 32, "NAME": "70's Slicks",
                  "SHORT_NAME": "V70"},
        "REAR": {"PRESSURE_IDEAL": 33},
        # A rear-only ideal is still a compound, and not the end of the list.
        "FRONT_1": {"NAME": "Rear only"},
        "REAR_1": {"PRESSURE_IDEAL": 31},
        # No FRONT_2 or REAR_2: the list ends here, whatever follows.
        "FRONT_3": {"PRESSURE_IDEAL": 99},
    }
    lua, api, _ = lua_harness.load(rec)
    # Through the app's own JSON, so what is checked is what gets posted.
    got = json.loads(lua.globals().JSON.stringify(api.readTyreIdeals()))
    assert [(g["index"], g.get("front"), g["rear"]) for g in got] == \
        [(0, 32, 33), (1, None, 31)], got
    assert got[0]["short_name"] == "V70", got


def test_the_app_sends_nothing_when_the_file_has_no_ideal():
    if LUA_SKIP:
        return lua_harness.skip("pip install lupa to run the Lua app tests")
    _, api, _ = lua_harness.load(lua_harness.Recorder())
    assert api.readTyreIdeals() is None


# --- the tools ------------------------------------------------------------


_TOOLS_PROBE = """
import json
from telemetrist import db, server
from telemetrist.db import SAMPLE_COLUMNS

conn = server._conn
car = "ac_legends_gt_911rsr_74"
sid = db.create_session(conn, car=car, track="fuji", track_config="",
                        tyre_compound="V70", air_temp=25.0, road_temp=30.0)
server._active_session = lambda explicit=None: sid
spin = [{"name": n, "min": 12, "max": 40, "step": 1, "value": 24}
        for n in ("PRESSURE_LF", "PRESSURE_RF", "PRESSURE_LR",
                  "PRESSURE_RR")]
spin.append({"name": "COMPOUND", "min": 0, "max": 0, "step": 1, "value": 0})
db.store_setup_snapshot(conn, sid, car, spin)
db.store_tyre_ideals(conn, car, [{"index": 0, "name": "70's Slicks",
                                  "front": 32.0, "rear": 33.0}])

def lap(n, psi, **flags):
    rows = []
    for i in range(40):
        row = dict.fromkeys(SAMPLE_COLUMNS[1:], 0.0)
        row.update(t_ms=i * 2500, norm_pos=i / 40, speed_kmh=150.0)
        for w in ("fl", "fr", "rl", "rr"):
            row["press_" + w] = psi
        rows.append(tuple(row[c] for c in SAMPLE_COLUMNS[1:]))
    return db.store_lap(conn, sid, n, 100000, True, rows, **flags)

ids = [lap(1, 30.0, out_lap=True)] + [lap(n, 34.5) for n in range(2, 6)]
summary = json.loads(server.lap_summary(ids[-1]))
wear = json.loads(server.stint_wear(sid))
snap = {"sim": "ac", "car": car, "track": "fuji", "track_config": "",
        "tyre_pressures_psi": {"fl": 34.0, "fr": 33.0, "rl": 33.5,
                               "rr": 32.0}}
print(json.dumps({"summary": summary.get("pressure_vs_ideal"),
                  "stint": wear["stints"][0].get("pressure_target"),
                  "live": server._live_pressures(snap),
                  "other_car": server._live_pressures(
                      {**snap, "car": "nsx"})}))
"""


def _run_probe(source: str) -> dict:
    with tempfile.TemporaryDirectory() as d:
        env = dict(os.environ)
        env["TELEMETRIST_DATA"] = d
        env["TELEMETRIST_BRIDGE_PORT"] = "0"  # never the real one
        env["PYTHONPATH"] = os.pathsep.join(
            [str(Path(__file__).resolve().parent.parent),
             env.get("PYTHONPATH", "")])
        proc = subprocess.run([sys.executable, "-c", source],
                              env=env, capture_output=True, text=True,
                              timeout=120)
        assert proc.returncode == 0, proc.stderr
        return json.loads(proc.stdout)


def test_the_tools_carry_the_ideal_and_the_target():
    got = _run_probe(_TOOLS_PROBE)

    s = got["summary"]
    assert s["ideal"] == {"front": 32.0, "rear": 33.0}, s
    assert s["delta"] == {"fl": 2.5, "fr": 2.5, "rl": 1.5, "rr": 1.5}, s

    t = got["stint"]
    assert t["available"] and t["laps"] == [3, 4, 5], t
    assert t["per_wheel"]["fl"]["suggested_cold"] == 22.0, t
    assert t["per_wheel"]["rr"]["suggested_cold"] == 23.0, t
    assert "tyre file" in t["basis"], t

    live = got["live"]
    ideal = live["tyre_pressure_ideal"]
    assert ideal["fl"] == {"psi": 34.0, "ideal": 32.0, "delta": 2.0}, ideal
    assert ideal["rr"]["delta"] == -1.0, ideal
    assert live["tyre_pressure_target"]["per_wheel"]["fl"]["change"] == -2.5
    # Another car's live numbers are not this session's.
    assert got["other_car"] == {}, got
    print("  lap +2.5/+1.5 over; cold 24 -> 22 front, 23 rear")



def test_the_live_target_follows_ideals_that_arrive_after_the_last_lap():
    """The app sends the ideals with a setup report, which can land after
    the session's laps: the pit wall must not keep the old answer until
    another lap does."""
    probe = _TOOLS_PROBE.replace(
        "db.store_tyre_ideals(", "ideals = lambda: db.store_tyre_ideals(", 1)
    probe = probe[:probe.index("summary = ")] + (
        "before = server._live_pressures(snap)\n"
        "ideals()\n"
        "print(json.dumps({'before': before,"
        " 'after': server._live_pressures(snap)}))\n")
    probe = probe.replace("ids = [", "snap = {'sim': 'ac', 'car': car,"
                          " 'track': 'fuji', 'track_config': '',"
                          " 'tyre_pressures_psi': dict.fromkeys("
                          "('fl', 'fr', 'rl', 'rr'), 34.0)}\nids = [", 1)
    got = _run_probe(probe)
    assert got["before"]["tyre_pressure_target"]["available"] is False, got
    after = got["after"]["tyre_pressure_target"]
    assert after["available"] and after["laps"] == [3, 4, 5], after



def test_a_lap_with_no_measured_setup_is_not_given_the_current_compound():
    """Laps run before any setup report say nothing about which compound
    they were on: the session's later COMPOUND may be a change of tyres.
    With three compounds in the file there is no honest comparison, but the
    car on track now is on the reported one."""
    snapshot = "db.store_setup_snapshot(conn, sid, car, spin)\n"
    probe = (_TOOLS_PROBE.replace(snapshot, "", 1)
             .replace('"max": 0, "step": 1, "value": 0}',
                      '"max": 2, "step": 1, "value": 1}', 1)
             .replace('[{"index": 0, "name": "70\'s Slicks",\n'
                      '                                  "front": 32.0,'
                      ' "rear": 33.0}]', repr(THREE_COMPOUNDS), 1))
    ids_line = probe[probe.index("ids = ["):]
    ids_line = ids_line[:ids_line.index("\n") + 1]
    probe = probe.replace(ids_line, ids_line + snapshot, 1)
    assert repr(THREE_COMPOUNDS) in probe and snapshot in probe
    got = _run_probe(probe)
    assert got["live"]["tyre_pressure_ideal"]["compound"] == "Street", got
    assert got["summary"] is None, got
    assert got["stint"]["available"] is False, got
    assert "3 compounds" in got["stint"]["why"], got


if __name__ == "__main__":
    sys.exit(1 if run_module(globals()) else 0)
