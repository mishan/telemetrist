"""DiRT Rally 2.0's UDP telemetry: the packet layout, reading it as Frames,
and a stage stored as a lap.

The packets are built in memory from the published layout, and read from a
recording of the game: a 7.84 km stage driven start to finish in 6:18.928 as
the game timed it, then a second run of it paused once and restarted.
"""

import json
import math
import os
import socket
import sqlite3
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from support import run_module  # noqa: E402

from telemetrist.sims import dr2, recording  # noqa: E402

LENGTH = 4120.0


def _packet(**fields) -> bytes:
    """A 264-byte packet: named fields by their dr2 index constant."""
    values = [0.0] * dr2.FLOATS
    values[dr2.TRACK_LENGTH] = LENGTH
    for name, value in fields.items():
        index = getattr(dr2, name.upper())
        if isinstance(index, tuple):
            for i, v in zip(index, value):
                values[i] = v
        else:
            values[index] = value
    return struct.pack(f"<{dr2.FLOATS}f", *values)


class _Clock:
    """Pages with a hand-moved clock, as a recording's replay has."""

    def __init__(self):
        self.t = 0.0
        self.data = b""
        self.count = 0

    def send(self, packet: bytes) -> None:
        self.data, self.count = packet, self.count + 1

    def raw(self):
        return {"udp": self.data, "count": self.count.to_bytes(8, "little")}

    def now(self):
        return self.t

    def wait(self, s):
        self.t += s

    def close(self):
        pass


def test_the_packet_is_read_at_the_published_offsets():
    """Byte offsets from cm-telemetry's dirt/rally2.rs, as float indexes."""
    assert (dr2.SIZE, dr2.SPEED * 4, dr2.THROTTLE * 4, dr2.GEAR * 4,
            dr2.RPM * 4, dr2.TRACK_LENGTH * 4, dr2.LAST_LAP_TIME * 4) == (
        264, 28, 116, 132, 148, 244, 248)
    assert [i * 4 for i in dr2.SUSP_POS] == [68, 72, 76, 80]
    assert [i * 4 for i in dr2.BRAKE_TEMP] == [204, 208, 212, 216]
    # A 64-float packet, from extradata below 3, reads its missing tail as
    # unknown rather than zero.
    short = dr2.decode({"udp": _packet()[:dr2.MIN_SIZE]})
    assert short[64:] == (None, None), short[60:]
    assert short[dr2.TRACK_LENGTH] == LENGTH


def test_the_wheels_are_put_in_front_left_first_order():
    """The packet runs rear-left, rear-right, front-left, front-right."""
    pages = _Clock()
    pages.send(_packet(lap_time=10.0, speed=20.0, time=1.0,
                       wheel_speed=(21.0, 22.0, 30.0, 20.0)))
    f = dr2.Reader(pages).read()
    # fl spinning half again faster than the car, rr rolling with it.
    assert [round(s, 2) for s in f.slip] == [0.5, 0.0, 0.05, 0.1], f.slip


def test_units_and_gears_come_out_as_the_rest_of_the_server_reads_them():
    pages = _Clock()
    pages.send(_packet(time=1.0, lap_time=5.0, speed=25.0, rpm=650.0,
                       gear=10.0, lap_distance=LENGTH / 4))
    f = dr2.Reader(pages).read()
    assert f.speed_kmh == 90.0 and f.rpm == 6500, (f.speed_kmh, f.rpm)
    assert f.gear == -1, "DiRT's reverse is 10"
    assert f.norm_pos == 0.25 and f.lap_time_ms == 5000
    # A car facing along +x has a forward vector with no z at all.
    pages.send(_packet(time=1.1, lap_time=5.1, pitch_x=1.0, pitch_z=0.0))
    assert dr2.Reader(pages).read().heading == -math.pi / 2
    # No tyre channel is a measurement, and the weather is unknown.
    assert dr2.TYRES is False and f.air_temp is None


def test_off_pause_and_live_come_from_when_packets_arrive():
    pages = _Clock()
    r = dr2.Reader(pages)
    assert r.read().status == "off", "no packet yet"
    pages.send(_packet(time=1.0, lap_time=0.0))
    assert r.read().status == "pause", "on the line before the start"
    pages.send(_packet(time=2.0, lap_time=1.0))
    assert r.read().status == "live"
    # Packets still arriving, the game's clock stopped: paused.
    pages.t += 1.0
    pages.send(_packet(time=2.0, lap_time=1.0))
    assert r.read().status == "pause"
    # Nothing at all for longer than a loading screen: off.
    pages.t += dr2.OFF_AFTER_S + 1
    assert r.read().status == "off"


def test_a_finish_counts_a_stage_with_its_time_and_the_roll_out_is_not_sampled():
    pages = _Clock()
    r = dr2.Reader(pages)
    pages.send(_packet(time=1.0, lap_time=100.0, lap=0.0,
                       lap_distance=LENGTH - 5))
    assert r.read().completed_laps == 0
    pages.t += 0.1
    pages.send(_packet(time=1.1, lap_time=100.2, lap=1.0,
                       last_lap_time=100.15, lap_distance=LENGTH + 2))
    f = r.read()
    # Live on the read that finishes, so the collector stores the stage;
    # paused after it, so the roll-out is not sampled into the next.
    assert (f.completed_laps, f.last_lap_ms, f.status) == (1, 100150,
                                                           "live"), f
    pages.t += 0.1
    pages.send(_packet(time=1.2, lap_time=100.2, lap=1.0,
                       last_lap_time=100.15, lap_distance=LENGTH + 4))
    assert r.read().status == "pause"
    # Were LAST_LAP_TIME 0, the stage clock would have to stand in -- the
    # one from the packet before, as the game puts it back to 0 on the
    # finishing packet itself.
    r2 = dr2.Reader(_Clock())
    p2 = r2._pages
    p2.send(_packet(time=1.0, lap_time=88.0, lap=0.0))
    r2.read()
    p2.send(_packet(time=1.1, lap_time=0.0, lap=1.0))
    assert r2.read().last_lap_ms == 88000


def _replay(packets, gap=1 / 60) -> list[dict]:
    """Store a sequence of packets as a recording, replay it into a
    database, and return its laps."""
    from telemetrist import db
    with tempfile.TemporaryDirectory() as d:
        rec, out = Path(d) / "stage.simrec", Path(d) / "out.db"
        w = recording.Writer(rec, {"sim": "dr2", "pages": {"udp": dr2.SIZE,
                                                           "count": 8}})
        for i, packet in enumerate(packets):
            w.write(i * gap, {"udp": packet,
                              "count": (i + 1).to_bytes(8, "little")})
        w.close()
        recording.replay_into(rec, out, timeout=60)
        conn = db.connect(out)
        session = dict(conn.execute("SELECT * FROM sessions").fetchone())
        laps = [dict(r) for r in conn.execute(
            "SELECT * FROM laps ORDER BY id")]
        conn.close()
    return session, laps


def _run(seconds, start_t=0.0, finish=True, hz=60):
    """A stage driven at a steady speed: the line, the run, the finish."""
    out = [_packet(time=start_t, lap_time=0.0)] * 30      # the countdown
    n = int(seconds * hz)
    for i in range(1, n + 1):
        out.append(_packet(time=start_t + i / hz, lap_time=i / hz,
                           speed=LENGTH / seconds,
                           lap_distance=LENGTH * i / n))
    if finish:
        # As the game sends it: the clock back at 0 from the finishing
        # packet on, the time in LAST_LAP_TIME, then a packet of zeros.
        out += [_packet(time=start_t + seconds + k / hz,
                        lap_time=0.0, lap=1.0, last_lap_time=seconds,
                        lap_distance=LENGTH + k)
                for k in range(1, 30)]
        out.append(struct.pack(f"<{dr2.FLOATS}f", *[0.0] * dr2.FLOATS))
    return out


def test_a_finished_stage_is_stored_as_a_timed_lap_of_that_stage():
    session, laps = _replay(_run(20.0))
    assert (session["sim"], session["track"]) == ("dr2", "stage 4120 m")
    assert session["track_length_m"] == LENGTH
    done = [l for l in laps if l["complete"]]
    assert [(l["lap_time_ms"], l["out_lap"]) for l in done] == [(20000, 0)]


def test_a_restart_keeps_the_abandoned_run_unfinished():
    """Back to the start partway down a stage: that run is kept, unfinished,
    and the next run is the timed one -- wherever the restart came, near
    the start and near the finish included, where the jump back looks like
    nothing or like a line crossing."""
    for driven in (60, 600, 1140):      # 5%, half and 95% of the stage
        packets = (_run(20.0, finish=False)[:30 + driven]
                   + _run(20.0, start_t=50.0))
        _, laps = _replay(packets)
        assert [(l["complete"], l["lap_time_ms"] if l["complete"] else None,
                 l["complete"] or l["lap_time_ms"] < 20000)
                for l in laps] == [(0, None, True), (1, 20000, 1)], \
            (driven, laps)


def test_a_restart_that_hardly_moves_the_car_still_ends_the_run():
    """Two seconds into a stage, and in free roam, whose clock stops at ten
    seconds and which starts part way round: the clock going back says it."""
    _, laps = _replay(_run(20.0, finish=False)[:30 + 120]
                      + _run(20.0, start_t=50.0))
    assert [(l["complete"], l["lap_time_ms"] if l["complete"] else None)
            for l in laps] == [(0, None), (1, 20000)], laps

    def roam(start_t):
        return [_packet(time=start_t + i / 60, lap_time=min(i / 60, 2.0),
                        speed=20.0, lap_distance=LENGTH * 0.7 + i / 3)
                for i in range(240)]
    end = [struct.pack(f"<{dr2.FLOATS}f", *[0.0] * dr2.FLOATS)] * 30
    _, laps = _replay(roam(0.0) + roam(10.0) + end)
    assert [l["complete"] for l in laps] == [0, 0], laps


REAL = (Path(__file__).resolve().parent / "recordings"
        / "dr2_stage_7840.simrec")


class _Ticks:
    """A recording read packet by packet at its own times."""

    def __init__(self):
        self.t, self.r = 0.0, {}

    def raw(self):
        return self.r

    def now(self):
        return self.t

    def close(self):
        pass


def test_the_games_start_finish_pause_and_restart_read_as_they_happened():
    pages = _Ticks()
    reader = dr2.Reader(pages)
    changes = []
    _, ticks = recording.read(REAL)
    for t, raw in ticks:
        pages.t, pages.r = t, raw
        f = reader.read()
        state = (f.status, f.completed_laps)
        if not changes or changes[-1][1:] != state:
            changes.append((round(t), *state))
    pages.t += dr2.OFF_AFTER_S + 1
    assert reader.read().status == "off"
    assert changes == [
        (2, "pause", 0),     # on the line, the countdown
        (22, "live", 0),     # the start
        (401, "live", 1),    # the finish, read live so it is stored
        (401, "pause", 1),   # the roll-out past it
        (409, "off", 1),     # out of the stage: a packet of zeros
        (478, "pause", 1),   # back on the line for a second run
        (485, "live", 1),
        (511, "pause", 1),   # paused 25 s in, for two seconds
        (513, "live", 1),
        (518, "pause", 1),   # the pause menu
        (521, "off", 1),     # the restart, 10% down the stage
        (521, "pause", 1),   # back on the line
    ], changes


def test_a_stage_driven_in_the_game_replays_to_the_time_it_showed():
    from telemetrist import db
    with tempfile.TemporaryDirectory() as d:
        out = Path(d) / "real.db"
        recording.replay_into(REAL, out, timeout=600)
        conn = db.connect(out)
        sessions = [dict(r) for r in conn.execute("SELECT * FROM sessions")]
        laps = [dict(r) for r in conn.execute("SELECT * FROM laps")]
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM samples ORDER BY lap_id, t_ms")]
        conn.close()
    # One session per run; the second run ends in a restart 10% down the
    # stage, kept unfinished.
    assert [(s["sim"], s["track"]) for s in sessions] == \
        [("dr2", "Kopina")] * 2, sessions
    assert abs(sessions[0]["track_length_m"] - 7840.18) < 0.01
    # The game's time, and nothing from the roll-out past the finish.
    assert [(l["session_id"], l["complete"]) for l in laps] \
        == [(sessions[0]["id"], 1), (sessions[1]["id"], 0)], laps
    assert (laps[0]["lap_time_ms"], laps[0]["out_lap"]) == (378928, 0), laps
    ranges = {"norm_pos": (0, 1), "speed_kmh": (0, 200), "gas": (0, 1),
              "brake": (0, 1), "steer": (-1, 1), "acc_lat": (-3, 3),
              "rpm": (500, 10500), "gear": (-1, 6)}
    for col, (lo, hi) in ranges.items():
        values = [r[col] for r in rows]
        assert lo <= min(values) and max(values) <= hi, (col, min(values),
                                                         max(values))
    _axes_match_ac(rows)


def _axes_match_ac(rows):
    """AC's signs, which analysis and the maps assume: heading is the
    direction of travel as atan2(-dx, dz) of the positions, lateral g
    opposes the way the path turns, roll goes with lateral g and pitch with
    longitudinal g. Against the path rather than the steering, as AMS2's
    check is: on gravel the driver countersteers through every slide."""
    def wrap(a):
        return (a + math.pi) % (2 * math.pi) - math.pi
    off, opposed = [], []
    for a, b in zip(rows, rows[1:]):
        dx, dz = b["pos_x"] - a["pos_x"], b["pos_z"] - a["pos_z"]
        dt = (b["t_ms"] - a["t_ms"]) / 1000
        if b["lap_id"] != a["lap_id"] or not 0 < dt <= 0.1 \
                or math.hypot(dx, dz) < 0.5:
            continue
        # The body's heading against the path: the median is the slip angle
        # of a rally car, a few degrees.
        off.append(abs(wrap(math.atan2(-dx, dz) - b["heading"])))
        rate = wrap(b["heading"] - a["heading"]) / dt
        if b["speed_kmh"] > 30 and abs(rate) > 0.3 and abs(b["acc_lat"]) > 0.3:
            opposed.append(b["acc_lat"] * rate < 0)
    off.sort()
    assert off[len(off) // 2] < 0.1, off[len(off) // 2]
    assert sum(opposed) > 0.9 * len(opposed), sum(opposed) / len(opposed)

    def cov(x, y):
        mx, my = sum(x) / len(x), sum(y) / len(y)
        return sum((a - mx) * (b - my) for a, b in zip(x, y))
    assert cov([r["roll"] for r in rows], [r["acc_lat"] for r in rows]) > 0
    assert cov([r["pitch"] for r in rows], [r["acc_lon"] for r in rows]) > 0


def test_single_reads_keep_what_earlier_ones_saw():
    """live_snapshot and the pit wall read one frame at a time. Whether the
    game is paused, and the last stage's time, need the reads before."""
    pages = _Clock()
    saved = dr2._listener, dr2._snapshot
    dr2._listener, dr2._snapshot = pages, None
    try:
        pages.send(_packet(time=1.0, lap_time=88.0, lap=0.0))
        dr2.snapshot().read()
        pages.send(_packet(time=1.1, lap_time=0.0, lap=1.0,
                           last_lap_time=88.0))
        assert dr2.snapshot().read().last_lap_ms == 88000
        pages.send(_packet(time=2.0, lap_time=5.0, lap=0.0))
        dr2.snapshot().read()
        time.sleep(dr2.PAUSED_AFTER_S + 0.1)    # the game's clock stands
        assert dr2.snapshot().read().status == "pause"
    finally:
        dr2._listener, dr2._snapshot = saved


_STANDBY_PROBE = """
import json
from telemetrist import server
from telemetrist.sims import dr2
print(json.dumps({"game": server._game_now(),
                  "bound": dr2._listener is not None}))
"""


def test_an_instance_that_is_not_recording_leaves_the_port_alone():
    """The game sends to one port, and only one program can hold it: a
    snapshot in another chat's server must not take it from the
    recorder."""
    got = _probe(_STANDBY_PROBE, TELEMETRIST_SIM="dr2",
                 TELEMETRIST_NO_AUTOSTART="1")
    assert got["game"]["status"] == "not running", got
    assert "recording" in got["game"]["why"], got
    assert got["bound"] is False, got


def test_the_listener_takes_the_games_packets_off_the_port():
    try:
        listener = dr2.Listener(port=0)
    except RuntimeError as e:      # no loopback in this sandbox
        print(f"  skipped: {e}")
        return
    try:
        port = listener._sock.getsockname()[1]
        out = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        out.sendto(_packet(speed=12.5), ("127.0.0.1", port))
        out.sendto(b"too short", ("127.0.0.1", port))
        out.close()
        deadline = time.monotonic() + 5
        while (dr2._count(listener.raw()) == 0
               and time.monotonic() < deadline):
            time.sleep(0.01)
        raw = listener.raw()
        assert dr2._count(raw) == 1, "a short packet is not a packet"
        assert dr2.decode(raw)[dr2.SPEED] == 12.5
    finally:
        listener.close()


_NO_TYRES_PROBE = """
import json
from telemetrist import db, server
from telemetrist.db import SAMPLE_COLUMNS

conn = server._conn
sid = db.create_session(conn, car="", track="stage 4120 m", track_config="",
                        tyre_compound="", air_temp=None, road_temp=None,
                        sim="dr2")
server._active_session = lambda explicit=None: sid

def lap(n, speed):
    rows = []
    for i in range(40):
        row = dict.fromkeys(SAMPLE_COLUMNS[1:], 0.0)
        row.update(t_ms=i * 2500, norm_pos=i / 40, speed_kmh=speed + i % 3,
                   gas=1.0, pos_x=i * 100.0)
        rows.append(tuple(row[c] for c in SAMPLE_COLUMNS[1:]))
    return db.store_lap(conn, sid, n, 100000 + n * 300, True, rows)

ids = [lap(n, 100.0 + n) for n in range(1, 9)]
print(json.dumps({
    "lap_summary": json.loads(server.lap_summary(ids[-1])),
    "compare_runs": json.loads(server.compare_runs(ids[:4], ids[4:])),
    "lap_trace": json.loads(server.lap_trace(
        ids[-1], channels=["speed_kmh", "press_fl", "core_rr", "ride_f"])),
}))
"""

def _probe(source: str, **env) -> dict:
    """Run `source` against a server of its own and return what it prints."""
    with tempfile.TemporaryDirectory() as d:
        env = dict(os.environ, TELEMETRIST_DATA=d,
                   TELEMETRIST_BRIDGE_PORT="0",
                   PYTHONPATH=os.pathsep.join(
                       [str(Path(__file__).resolve().parent.parent),
                        os.environ.get("PYTHONPATH", "")]), **env)
        proc = subprocess.run([sys.executable, "-c", source], env=env,
                              capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


# Where a tool puts tyre readings, at any depth of its answer.
_TYRE_KEYS = {"tyres", "pressure_target", "pressure_vs_ideal"}


def _keys(value):
    if isinstance(value, dict):
        for k, v in value.items():
            yield k
            yield from _keys(v)
    elif isinstance(value, list):
        for v in value:
            yield from _keys(v)


def test_no_tool_reports_the_zeros_stored_for_tyres_as_readings():
    """The packet has no tyre or ride-height data and its laps store zeros
    in their place; a zero there is not a cold tyre, so no answer may carry
    one."""
    got = _probe(_NO_TYRES_PROBE)
    for tool, out in got.items():
        assert "error" not in out and out, (tool, out)
        leaked = _TYRE_KEYS & set(_keys(out))
        assert not leaked, (tool, leaked)
    rows = got["lap_trace"]["rows"]
    assert rows and all(r["speed_kmh"] for r in rows), rows
    assert {(r["press_fl"], r["core_rr"], r["ride_f"]) for r in rows} \
        == {(None, None, None)}, rows
    metrics = got["compare_runs"]["metrics"]
    assert "baseline" in metrics["lap_time_ms"], metrics
    for key in ("fl_core_temp", "fl_pressure_end"):
        assert metrics[key]["verdict"] == "not measured", metrics[key]


_BRAKING_PROBE = """
import json
from telemetrist import db, line_map, server
from telemetrist.db import SAMPLE_COLUMNS

conn = server._conn
sid = db.create_session(conn, car="", track="stage 4000 m", track_config="",
                        tyre_compound="", air_temp=None, road_temp=None,
                        sim="dr2")
db.set_track_length(conn, sid, 4000.0) if hasattr(
    db, "set_track_length") else conn.execute(
    "UPDATE sessions SET track_length_m = 4000 WHERE id = ?", (sid,))
server._active_session = lambda explicit=None: sid

def lap(n, front, rear, speed=80.0):
    # Straight, hard braking from a quarter of the way to a half, then a
    # corner on the throttle with the driven front wheels spinning.
    rows = []
    for i in range(400):
        row = dict.fromkeys(SAMPLE_COLUMNS[1:], 0.0)
        stop, turn = 100 <= i < 200, 250 <= i < 300
        row.update(t_ms=i * 40, norm_pos=i / 400, speed_kmh=speed,
                   gas=0.0 if stop else 1.0, brake=1.0 if stop else 0.0,
                   acc_lat=1.0 if turn else 0.0, steer=0.3 if turn else 0.0,
                   pos_x=i * 10.0)
        for w in ("fl", "fr"):
            row["slip_" + w] = front if stop else 0.3 if turn else 0.0
        for w in ("rl", "rr"):
            row["slip_" + w] = rear if stop else 0.0
        rows.append(tuple(row[c] for c in SAMPLE_COLUMNS[1:]))
    return db.store_lap(conn, sid, n, 16000, True, rows)

ids = [lap(1, -1.0, -0.3), lap(2, -0.2, -1.9), lap(3, -0.3, -0.32),
       lap(4, -1.0, -1.0, speed=5.0)]
report = lambda i: json.loads(server.chassis_report(i, "braking"))["braking"]
print(json.dumps({
    "reports": [report(i) for i in ids],
    "summary": json.loads(server.lap_summary(ids[0], "full")),
    "trace": json.loads(server.lap_trace(ids[0], channels=["slip_fl"],
                                         from_m=1500, to_m=1600)),
    "map": len(line_map.build(conn, sid)["laps"][0]["lockups"]),
}))
"""


_STAGE_PROBE = """
import json
from telemetrist import db, server
from telemetrist.db import SAMPLE_COLUMNS

conn = server._conn
sid = db.create_session(conn, car="", track="stage 4000 m", track_config="",
                        tyre_compound="", air_temp=None, road_temp=None,
                        sim="dr2")
conn.execute("UPDATE sessions SET track_length_m = 4000 WHERE id = ?", (sid,))
server._active_session = lambda explicit=None: sid

# Twenty corners, the car standing still on the line, and stopped twice at
# 2 km and once at 3 km.
rows, t = [], 0
def tick(pos, speed, lat=0.0):
    global t
    row = dict.fromkeys(SAMPLE_COLUMNS[1:], 0.0)
    row.update(t_ms=t, norm_pos=pos, speed_kmh=speed, gas=1.0, acc_lat=lat)
    rows.append(tuple(row[c] for c in SAMPLE_COLUMNS[1:]))
    t += 40
for _ in range(50):
    tick(0.0, 0.0)
for i in range(2000):
    pos = i / 2000
    corner = i % 100
    tick(pos, 60.0 + i // 100 if 40 <= corner < 60 else 90.0,
         1.0 if 40 <= corner < 60 else 0.0)
    for at, ticks in ((1000, 50), (1004, 25), (1500, 100)):
        if i == at:
            for _ in range(ticks):
                tick(pos, 0.0)
lap = db.store_lap(conn, sid, 1, t, True, rows)
read = lambda f, *a, **k: json.loads(f(*a, **k))
print(json.dumps({
    "summary": read(server.lap_summary, lap),
    "full": read(server.lap_summary, lap, "full"),
    "compare": read(server.compare_laps, lap, lap),
    "row": read(server.list_laps)[0], "card": server._lap_card(lap),
    "trace": read(server.lap_trace, lap, from_m=3900, to_m=4000),
    "fuel": read(server.fuel_plan, 5), "wear": read(server.stint_wear)}))
"""


def test_a_stage_reads_as_a_road_not_a_lap():
    got = _probe(_STAGE_PROBE)
    s = got["summary"]
    assert [(x["seconds"], x["times"]) for x in s["stops"]] == \
        [(3.0, 2), (4.0, 1)], s["stops"]
    assert s["stops"][0]["where"] == "2.00 km into the stage", s["stops"]
    # The slowest corners, in the order driven, and all of them on request.
    speeds = [c["min_speed_kmh"] for c in s["corners"]]
    assert len(speeds) == 12 and speeds == sorted(speeds), speeds
    assert "of 20" in s["corners_listed"], s["corners_listed"]
    assert all("km into the stage" in c["where"] for c in s["corners"])
    assert len(got["full"]["corners"]) == 20
    assert len(got["compare"]["corners"]) == 12, got["compare"]
    assert got["trace"]["to_where"] == "4.00 km into the stage"
    # Wheels off the road are stored as 0: unknown, not a clean run.
    assert "ran_wide" not in s and "track_limits" not in s, s
    assert got["row"]["ran_wide"] is None and got["card"]["ran_wide"] is None
    assert got["fuel"]["unsupported"] == "fuel", got["fuel"]
    assert got["wear"]["unsupported"] == "tyres", got["wear"]


def test_a_locked_wheel_shows_and_wheelspin_is_not_understeer():
    """A stopped wheel reads -1. Taken as a tyre's slip, the most locked
    wheel was the least, and spinning front wheels were understeer."""
    got = _probe(_BRAKING_PROBE)
    front, rear, even, parked = got["reports"]
    assert front["axle_closer_to_locking"] == "front", front
    assert front["front_lockup_run_count"] == 1, front
    axles = front["under_straight_line_braking"]
    assert axles["front"]["mean_slip"] == 1.0, axles
    assert axles["rear"]["mean_slip"] == 0.3, axles
    assert front["thresholds"]["lockup_slip_is_calibrated"] is True
    assert rear["axle_closer_to_locking"] == "rear", rear
    # A wheel turning backward is locked, not nearly twice locked.
    assert rear["under_straight_line_braking"]["rear"]["max_slip"] == 1.0
    assert rear["front_lockup_run_count"] == 0, rear
    assert even["axle_closer_to_locking"] == "neither clearly", even
    assert parked["straight_line_braking_samples"] == 0, parked
    summary = got["summary"]
    assert summary["corners"], summary
    slip = {k for k in _keys(summary) if "slip" in k} - {"body_slip_peak_deg"}
    assert not slip, slip
    assert not {k for k in _keys(summary) if "ride_height" in k}
    assert {r["slip_fl"] for r in got["trace"]["rows"]} == {-1.0}, got["trace"]
    assert got["map"] == 1, got["map"]


def test_the_live_reading_takes_its_times_from_the_stored_stages():
    """Each live reading opens a new Reader, which has seen no finish."""
    from test_mcp_protocol import _server
    from telemetrist import db
    s = _server()
    packet = _packet(lap_time=10.0, lap_distance=100.0, speed=20.0, gear=3.0)
    raw = {"udp": packet, "count": (1).to_bytes(8, "little")}
    track = dr2.describe(raw)["track"]
    sid = db.create_session(s._conn, sim="dr2", car="", track=track,
                            track_config="", tyre_compound="",
                            air_temp=None, road_temp=None)
    for n, ms in enumerate((371_500, 378_928), 1):
        s._conn.execute(
            "INSERT INTO laps (session_id, lap_number, lap_time_ms, complete,"
            " completed_at)"
            " VALUES (?, ?, ?, 1, ?)", (sid, n, ms, time.time()))
    s._conn.commit()
    was = s._open_sim
    s._open_sim = lambda: dr2.Reader(dr2.Snapshot(raw))
    try:
        live = s._live(dash=True)
    finally:
        s._open_sim = was
        s._conn.execute("DELETE FROM laps WHERE session_id = ?", (sid,))
        s._conn.execute("DELETE FROM sessions WHERE id = ?", (sid,))
        s._conn.commit()
    assert (live["last_lap"], live["best_lap"]) == ("6:18.928", "6:11.500")
    assert live["gear"] == 3 and live["fuel_l"] is None
    assert live["track_length_m"] and live["tyre_core_temps_c"] is None


def _road(*legs, step=2.0):
    """Samples along (length m, radius m or None, side) legs of road."""
    x = z = heading = d = 0.0
    out = []
    for length, radius, side in legs:
        for _ in range(round(length / step)):
            out.append((d, x, z))
            # Heading 0 looks along +z, where the car's right is -x.
            x, z = x - math.sin(heading) * step, z + math.cos(heading) * step
            heading += (step / radius * (1 if side == "R" else -1)
                        if radius else 0)
            d += step
    return [{"norm_pos": a / d, "pos_x": b, "pos_z": c}
            for a, b, c in out], d


def test_calls_name_the_side_severity_and_place_of_each_bend():
    from telemetrist import stage_calls
    samples, length = _road((200, None, ""), (40, 60, "R"), (150, None, ""),
                            (45, 14, "L"), (150, None, ""), (120, 100, "R"),
                            (100, None, ""))
    calls = stage_calls.calls(samples, length)
    assert [(c["side"], c["grade"], c["hairpin"], c["long"])
            for c in calls] == [("R", 4, False, False), ("L", 1, True, False),
                                ("R", 5, False, True)], calls
    for c, at in zip(calls, (200, 390, 585)):
        assert abs(c["at_m"] - at) <= 15, (c, at)
    assert stage_calls.calls(samples, None) == []
    assert stage_calls.calls([], length) == []
    # Free roam starts part way round, and its path is no stage's road.
    roam = [{**s, "norm_pos": 0.7 + s["norm_pos"] * 0.3} for s in samples]
    assert stage_calls.calls(roam, length) == []


def test_calls_come_from_the_quickest_run_of_the_stage_in_any_session():
    from telemetrist import bridge, db
    with tempfile.TemporaryDirectory() as d:
        out = Path(d) / "real.db"
        recording.replay_into(REAL, out, timeout=600)
        conn = db.connect(out)
        # The second visit stored no run of its own.
        got = bridge._track_outline(conn, 2)
        rows = db.get_samples(conn, got["lap_id"])
        conn.close()
    assert got["stage"] == "Kopina" and len(got["calls"]) > 30
    # The driver turned in the way each tight call says.
    agree = []
    for c in got["calls"]:
        turned = [r["steer"] for r in rows
                  if c["at_m"] - 15 <= r["norm_pos"] * 7840.18
                  <= (c["at_m"] + c["end_m"]) / 2]
        agree.append((sum(turned) > 0) == (c["side"] == "R"))
    assert sum(agree) >= 0.9 * len(agree), agree


def test_a_garbage_clock_on_the_way_out_of_a_stage_is_not_a_run():
    pages = _Ticks()
    reader = dr2.Reader(pages)
    for n, clock in enumerate((10.0, 10.1, 1.8e18), 1):
        pages.t = n / 60
        pages.r = {"udp": _packet(time=float(n), lap_time=clock, speed=20.0),
                   "count": n.to_bytes(8, "little")}
        f = reader.read()
    assert (f.status, f.lap_time_ms) == ("off", 0), f


def test_a_new_reader_does_not_take_an_old_packet_for_a_live_game():
    listener = dr2.Listener(port=0)
    try:
        listener._latest = _packet(time=1.0, lap_time=10.0, speed=20.0)
        listener._count, listener._at = 1, time.monotonic()
        assert dr2.Reader(listener).read().status == "live"
        listener._at -= dr2.OFF_AFTER_S + 1
        assert dr2.Reader(listener).read().status == "off"
    finally:
        listener.close()


def test_the_car_and_setup_named_once_stay_on_every_run():
    """Over a new visit and a restart; another car starts a session."""
    from telemetrist import db
    with tempfile.TemporaryDirectory() as d:
        rec, out = Path(d) / "stage.simrec", Path(d) / "out.db"
        conn = db.connect(out)
        db.set_driving(conn, "dr2", "Fiesta R5", "soft v1")

        def go(packets):
            writer = recording.Writer(rec, {
                "sim": "dr2", "pages": {"udp": 0, "count": 8}})
            for i, p in enumerate(packets):
                writer.write(i / 60, {"udp": p,
                                      "count": (i + 1).to_bytes(8, "little")})
            writer.close()
            recording.replay_into(rec, out)
        go(_run(20.0))
        go(_run(21.0))
        # Changed after the first run of a visit, before its restart.
        real, seen = db.store_lap, []

        def store(conn_, *a, **kw):
            lap = real(conn_, *a, **kw)
            if not seen:
                db.set_driving(conn_, "dr2", "Polo GTI")
            seen.append(lap)
            return lap
        db.store_lap = store
        try:
            go(_run(20.0, finish=False)[:630] + _run(22.0, start_t=50.0))
        finally:
            db.store_lap = real
        got = [tuple(r) for r in conn.execute(
            "SELECT s.id, s.car, l.setup_name, l.complete FROM laps l"
            " JOIN sessions s ON s.id = l.session_id ORDER BY l.id")]
        conn.close()
    assert got == [(1, "Fiesta R5", "soft v1", 1),
                   (2, "Fiesta R5", "soft v1", 1),
                   (3, "Fiesta R5", "soft v1", 0),
                   (4, "Polo GTI", "", 1)], got


def test_naming_the_car_changes_only_what_it_should():
    from telemetrist import db
    with tempfile.TemporaryDirectory() as d:
        conn = db.connect(Path(d) / "x.db")

        def visit(car="", laps=0, sim="dr2"):
            sid = db.create_session(conn, sim=sim, car=car, track="stage 1 m",
                                    track_config="", tyre_compound="",
                                    air_temp=None, road_temp=None)
            for n in range(laps):
                db.store_lap(conn, sid, n + 1, 60_000, True, [])
            return sid

        def car(sid):
            return db.get_session(conn, sid)["car"]
        old, other, now = visit(laps=1), visit(sim="ac"), visit()
        assert db.set_driving(conn, "dr2", "Fiesta R5", "v1") == {
            "car": "Fiesta R5", "setup_name": "v1"}
        # The visit with no run yet takes it; a stored run does not.
        assert (car(old), car(now)) == ("", "Fiesta R5")
        assert db.set_driving(conn, "dr2", setup_name="v2")["car"] == \
            "Fiesta R5"
        assert db.session_setup(conn, now) == "v2"
        # Spelled as before; the same car keeps its setup, another does not.
        assert db.set_driving(conn, "dr2", "fiesta r5") == {
            "car": "Fiesta R5", "setup_name": "v2"}
        # Only a session no one has named, in a game that names none.
        assert db.name_past_car(conn, [old, other, now], "FIESTA R5") == [old]
        assert car(old) == "Fiesta R5"
        assert db.set_driving(conn, "dr2", "Polo GTI")["setup_name"] == ""
        conn.close()


def test_the_tools_name_the_car_and_compare_setups_over_visits():
    from test_mcp_protocol import _server
    from telemetrist import db
    s = _server()
    was, s.SIM = s.SIM, "dr2"
    visits = []
    try:
        named = json.loads(s.set_session_setup("soft", car="Fiesta R5"))
        assert named["ok"] and named["setup_name"] == "soft", named
        kept = json.loads(s.set_session_setup("stiff"))
        assert (kept["car"], kept["setup_name"]) == ("Fiesta R5", "stiff")
        assert "error" in json.loads(s.set_session_setup("x", car="  "))
        for setup in ("soft", "stiff"):
            db.set_driving(s._conn, "dr2", "Fiesta R5", setup)
            sid = db.create_session(
                s._conn, sim="dr2", car="Fiesta R5", track="stage 640 m",
                track_config="", tyre_compound="", air_temp=None,
                road_temp=None)
            db.set_session_setup(s._conn, sid, setup)
            visits.append(sid)
            db.store_lap(s._conn, sid, 1, 60_000, True, [])
        out = json.loads(s.compare_runs(
            baseline_setup="soft", candidate_setup="stiff",
            session_id=visits[-1]))
        text = json.dumps(out)
        assert "is labeled" not in text, out
        s.SIM = "ac"
        assert "error" in json.loads(
            s.set_session_setup("x", car="Fiesta R5"))
    finally:
        s.SIM = was
        s._conn.execute("DELETE FROM driving")
        for sid in visits:
            s._conn.execute("DELETE FROM laps WHERE session_id = ?", (sid,))
            s._conn.execute("DELETE FROM sessions WHERE id = ?", (sid,))
        s._conn.commit()


def test_stages_and_cars_are_known_by_their_figures():
    def of(**f):
        return dr2.decode({"udp": _packet(**f)})
    assert dr2._stage(of(track_length=6951.1597)) == "Rockton Plains"
    assert dr2._stage(of(track_length=6952.0)) == "stage 6952 m"
    # Two stages of one length: the start line tells which, then and later.
    dr2._start_z.clear()
    mid = dict(track_length=10805.225, lap_distance=5000.0, pos_z=9.0)
    assert dr2._stage(of(**mid)) == "Hammerstein or Route de Turini"
    assert dr2._stage(of(track_length=10805.225, pos_z=1276.0)) == \
        "Route de Turini"
    assert dr2._stage(of(**mid)) == "Route de Turini"
    fulvia = dict(max_rpm=680.6785, idle_rpm=99.4838, gears=4.0)
    assert dr2._car(of(**fulvia)) == "Lancia Fulvia HF"
    assert dr2._car(of(**{**fulvia, "gears": 5.0})) == ""
    assert dr2._car(of()) == ""
    # A bracket after a car is its driver, so no car has one of its own.
    assert not [c for c in dr2.CARS if "(" in c[0]]


def test_a_recognized_car_keeps_the_driver_and_the_setup_that_is_its_own():
    from telemetrist import db
    with tempfile.TemporaryDirectory() as d:
        conn = db.connect(Path(d) / "x.db")

        def now(found):
            return tuple(db.drive_recognized(conn, "dr2", found).values())
        assert now("") == ("", "")
        db.set_driving(conn, "dr2", setup_name="v1")
        assert now("Fulvia HF") == ("Fulvia HF", "v1")
        got = db.set_driving(conn, "dr2", "(Ann)")
        assert tuple(got.values()) == ("Fulvia HF (Ann)", "v1")
        assert now("Fulvia HF") == now("") == ("Fulvia HF (Ann)", "v1")
        assert now("Fabia R5 or Polo GTI") == \
            ("Fabia R5 or Polo GTI (Ann)", "")
        db.set_driving(conn, "dr2", "polo gti (Ann)", "v2")
        assert now("Fabia R5 or Polo GTI") == ("Polo GTI (Ann)", "v2")
        conn.close()


def _geared(ratios, drop=0.0, seconds=60.0, start_t=0.0):
    """A stage driven through the gears, the fronts spinning a little, the
    engine turning at `ratios` rpm per km/h of the front wheels."""
    out = _run(seconds, start_t)
    for i in range(30, 30 + int(seconds * 60)):
        p = list(struct.unpack(f"<{dr2.FLOATS}f", out[i]))
        gear = 1 + (i // 200) % len(ratios)
        front = p[dr2.SPEED] * (1.05 + 0.04 * math.sin(i))
        for at, v in zip(dr2.WHEEL_SPEED, (p[dr2.SPEED],) * 2 + (front,) * 2):
            p[at] = v
        for at, v in zip(dr2.SUSP_POS, (-19.0 - drop,) * 2 + (-20.8,) * 2):
            p[at] = v + 3 * math.sin(i / 7)
        p[dr2.THROTTLE], p[dr2.GEAR] = 1.0, gear
        p[dr2.RPM] = ratios[gear - 1] * front * 3.6 / 10
        out[i] = struct.pack(f"<{dr2.FLOATS}f", *p)
    return out


def test_a_run_that_does_not_match_its_setup_is_flagged():
    from telemetrist import db, setup_traces
    stock, longer = (103.0, 75.0, 54.0), (99.0, 75.0, 54.0)
    with tempfile.TemporaryDirectory() as d:
        rec, out = Path(d) / "stage.simrec", Path(d) / "out.db"
        conn = db.connect(out)

        def go(packets, setup):
            db.set_driving(conn, "dr2", "Fiesta R5", setup)
            writer = recording.Writer(rec, {
                "sim": "dr2", "pages": {"udp": 0, "count": 8}})
            for i, p in enumerate(packets):
                writer.write(i / 60, {"udp": p,
                                      "count": (i + 1).to_bytes(8, "little")})
            writer.close()
            recording.replay_into(rec, out)
            lap = conn.execute("SELECT MAX(id) FROM laps").fetchone()[0]
            return setup_traces.note(conn, lap)
        assert go(_geared(stock), "v1") == ""
        kept = json.loads(conn.execute(
            "SELECT gearing FROM setup_traces").fetchone()[0])
        assert all(abs(kept[str(g + 1)] / r - 1) < 0.001
                   for g, r in enumerate(stock)), kept
        assert go(_geared(stock, drop=0.5), "v1") == ""
        assert setup_traces.standing_note(conn, "dr2") == ""
        geared = go(_geared(longer), "v1")
        assert geared == ("does not match 'v1' (run 1): gearing "
                          "(gear 1 longer by 3.9%)"), geared
        assert setup_traces.standing_note(conn, "dr2") == geared
        lowered = go(_geared(stock, drop=6.0), "v1")
        assert "rear ride height or springs (sits 6.0 mm off)" in lowered \
            and "front" not in lowered and "gearing" not in lowered, lowered
        # Naming the setup answers it, and a new name starts afresh.
        db.set_driving(conn, "dr2", setup_name="v2")
        assert setup_traces.standing_note(conn, "dr2") == ""
        assert go(_geared(longer), "v2") == ""
        # Another car's gearing is no mismatch.
        db.set_driving(conn, "dr2", "Polo GTI")
        conn.close()


def test_a_setups_values_are_kept_and_compared():
    from test_mcp_protocol import _server
    s = _server()
    was, s.SIM = s.SIM, "dr2"

    def name(setup, **kw):
        return json.loads(s.set_session_setup(setup, **kw))
    try:
        for car in (None, "(Ann)"):
            assert "error" in name("v1", car=car, values={"Brake bias": 1})
            assert s.db.driving(s._conn) == {"car": "", "setup_name": ""}
        name("v1", car="Fiesta R5 (Ann)", values={"Front springs": 20.0})
        got = name("v1", values={"Brake bias": "60%"})
        assert got["values"] == {"Front springs": 20.0, "Brake bias": "60%"}
        # Another driver of the car has the same setup.
        assert name("v1", car="Fiesta R5")["values"] == got["values"]
        two = name("v2", values={"Front springs": 24.0, "Brake bias": "60%"})
        assert two["changed_from"] == {
            "setup": "v1", "values": {"Front springs": [20.0, 24.0]}}, two
        assert "error" in name("v1", session_id=1, values={"a": 1})
        s.SIM = "ac"
        assert "error" in name("v1", values={"a": 1})
    finally:
        s.SIM = was
        s._conn.execute("DELETE FROM driving")
        s._conn.execute("DELETE FROM screen_setups")
        s._conn.commit()


def test_two_servers_saving_pages_of_one_setup_keep_both():
    from support import temp_db
    from telemetrist import db
    with temp_db() as path:
        one, two = db.connect(path), db.connect(path)
        two.execute("PRAGMA busy_timeout=0")
        read, blocked = db.screen_setup, []

        def interrupted(conn, car, setup_name):
            got = read(conn, car, setup_name)
            if conn is one:
                try:
                    db.save_screen_setup(two, car, setup_name, {"b": 2})
                except sqlite3.OperationalError:
                    blocked.append(1)
            return got
        db.screen_setup = interrupted
        try:
            db.save_screen_setup(one, "Polo GTI", "v1", {"a": 1})
        finally:
            db.screen_setup = read
        if blocked:
            db.save_screen_setup(two, "Polo GTI", "v1", {"b": 2})
        got = read(one, "Polo GTI", "v1")
        one.close()
        two.close()
    assert got == {"a": 1, "b": 2}, got


def test_a_pause_is_not_time_stopped():
    from telemetrist import analysis

    def seconds(pause_ms):
        speeds = [90.0] * 50 + [0.0] * 50 + [90.0] * 50
        return [(s["seconds"], s["times"]) for s in analysis.stops([
            {"t_ms": i * 40 + (pause_ms if i >= 75 else 0),
             "norm_pos": i / 200, "speed_kmh": v}
            for i, v in enumerate(speeds)])]
    assert seconds(0) == [(2.0, 1)] == seconds(60_000), seconds(60_000)


def test_a_thinned_lap_keeps_its_stops():
    from telemetrist import analysis, retention
    from telemetrist.collector import TARGET_HZ
    speeds = [90.0] * 500 + [0.0] * 500 + [90.0] * 500
    samples = [{"t_ms": i * 1000 // TARGET_HZ, "norm_pos": i / 2000,
                "speed_kmh": v} for i, v in enumerate(speeds)]
    for stride in (1, *retention.STRIDE_LADDER):
        got = analysis.stops(samples[::stride])
        assert len(got) == 1, (stride, got)
        assert abs(got[0]["seconds"] - 20) <= 2 * stride / TARGET_HZ, \
            (stride, got)


def test_the_end_of_a_stage_is_not_its_start():
    from telemetrist import places
    got = places.place([{"pos": 1.0}, {"from": 0.5, "to": 1.0}], 10000, [],
                       stage=True)
    assert [g["where"] for g in got] == [
        "10.00 km into the stage",
        "from 5.00 km into the stage to 10.00 km into the stage"], got


def test_the_watch_replays_setup_notes_of_the_sessions_asked_for():
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
    import watch_laps
    conn = sqlite3.connect(":memory:")
    assert watch_laps.notes(conn, 1) == []
    conn.executescript(
        "CREATE TABLE laps (id, session_id);"
        "CREATE TABLE setup_traces (lap_id, note);"
        "INSERT INTO laps VALUES (1, 1), (2, 2), (3, 3);"
        "INSERT INTO setup_traces VALUES (1, 'x'), (2, 'y'), (3, '');")
    assert watch_laps.notes(conn, 2) == [(2, "y")]


def test_the_pit_wall_names_the_car():
    from test_dashboard import _bridge, _post_json
    from support import temp_db
    from telemetrist import db
    with temp_db() as path:
        br = _bridge(path)
        try:
            code, body = _post_json(br.port, "/dash/driving", {
                "car": " Fiesta R5 ", "setup_name": "soft"})
            assert code == 200, body
            assert _post_json(br.port, "/dash/driving", {"car": "x"},
                              "text/plain")[0] == 403
            conn = db.connect(path)
            assert db.driving(conn) == {"car": "Fiesta R5",
                                        "setup_name": "soft"}
            conn.close()
        finally:
            br.stop()


if __name__ == "__main__":
    sys.exit(1 if run_module(globals()) else 0)
